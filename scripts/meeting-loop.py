#!/usr/bin/env python3
"""The meeting loop (HOS-441): a brief before each external meeting, and the record after it.

`brief` (daily, 19:00 in the configured timezone) reads tomorrow's events from
the Exchange calendar cache and, for each one with at least one external
attendee, writes a brief from the records only: the event, the attendee's CRM
card, the active business threads and the newest mail lines naming the
attendee. One call to the LOCAL model through the inference queue.

`process` (hourly) reads the OBS recordings in the folder named by
MEETING_RECORDINGS_DIR, READ ONLY (never moved, renamed, written or deleted),
matches each to its calendar event, transcribes it on Lemonade
(`scripts/transcribe-media.py --engine lemonade`), and writes a transcript, a
summary, a CRM log proposal and an unsent follow-up draft. It then runs
`scripts/commitments.py extract --source meeting` once, which reads the
transcripts into the commitments register.

Nothing here sends anything, edits a CRM card, or fetches from the network:
the only calls are the local inference queue (Lemonade only, `QueueRefused`
otherwise) and the local transcription host.

Usage:
    meeting-loop.py brief [--dry-run]
    meeting-loop.py process [--dry-run]

State: `runtime:meeting-loop/state/processed.jsonl`, one line per attempt,
appended; transcripts: `runtime:meeting-loop/cache/<recording stem>.txt`,
and, only while a recording is being transcribed, its local copy (HOS-461).
Outputs: one folder per meeting under the registry name `deliverables`, the
follow-up draft in its own folder under `drafts`.

Exit codes: 0 the run finished (a recording that failed is recorded and retried
next run); 1 the recordings folder is set but missing, or the inference queue
refused; 2 a bad argument.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.commitments import (MAIL_FILES, _body, _content, current_model, empty_slot_line,  # noqa: E402
                                  mail_meta, mail_sections)
from scripts.utils.api import load_api_key  # noqa: E402
from scripts.utils.atomic import atomic_write_text  # noqa: E402
from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils.operator_identity import corporate_email_domain  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402

# ============================================================
# Configuration
# ============================================================

PROMPTS = ROOT / "scripts" / "prompts"
BRIEF_PROMPT = PROMPTS / "meeting-brief.txt"
SUMMARY_PROMPT = PROMPTS / "meeting-summary.txt"
FOLLOWUP_PROMPT = PROMPTS / "meeting-followup.txt"
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"

MAX_TOKENS = 2048
QUEUE_TIMEOUT_S = 600
RUN_DEADLINE = timedelta(hours=6)
BODY_CAP = 1000
MAIL_LINES = 20
MAIL_LINE_CAP = 300
TRANSCRIPT_CAP = 24_000
RECORDING_EXTS = (".mp4", ".mkv", ".mov")
SETTLE = timedelta(minutes=10)        # OBS may still be writing a younger file
MATCH_WINDOW = timedelta(minutes=15)
UNKNOWN_RETRY = timedelta(days=7)     # the calendar may sync late
TRANSCRIBE_TIMEOUT_S = 4 * 3600
NO_ANSWER = "(model did not answer)"
OBS_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2})-(\d{2})$")
DAY_HEADING = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")
DETAIL_HEADING = re.compile(r"^### (\d{2}:\d{2}) - (.*)$")
DURATION = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?$")


class Stop(RuntimeError):
    """The inference queue refused: the run stops with exit 1."""


# ============================================================
# Calendar cache
# ============================================================

def _duration(cell: str) -> timedelta | None:
    m = DURATION.match(cell.strip())
    if not m or not any(m.groups()):
        return None
    return timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))


def _row_cells(line: str) -> list[str] | None:
    if not line.startswith("|") or line.startswith(("|--", "| Time |")):
        return None
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _start(day: str, hhmm: str, tz) -> datetime | None:
    try:
        return datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    except ValueError:
        return None


def parse_calendar(text: str, tz) -> list[dict]:
    """Events of upcoming.md (or a per-day file, which has no Duration and no details).

    Shape written by `scripts/sync-exchange.py` (sync_calendar): a `## YYYY-MM-DD`
    heading per day (per-day files: `# Calendar - YYYY-MM-DD`), a table of
    Time | Subject | Location [| Duration], then for each event with details a
    `### HH:MM - Subject` section with `**Attendees:**`, `**Optional:**` and body lines.
    """
    events: list[dict] = []
    day = None
    detail = None
    for line in text.splitlines():
        m = DAY_HEADING.match(line) or re.match(r"^# Calendar - (\d{4}-\d{2}-\d{2})\s*$", line)
        if m:
            day, detail = m.group(1), None
            continue
        if day is None:
            continue
        m = DETAIL_HEADING.match(line)
        if m:
            hhmm, subject = m.group(1), m.group(2).strip()
            detail = next((e for e in events if e["day"] == day and e["time"] == hhmm
                           and e["subject"] == subject.replace("|", "-") and not e["has_detail"]), None)
            if detail is not None:
                detail["has_detail"] = True
                detail["subject"] = subject
            continue
        if detail is not None:
            if line.startswith("**Attendees:**"):
                detail["attendees"] += [a.strip() for a in line[len("**Attendees:**"):].split(",") if a.strip()]
            elif line.startswith("**Optional:**"):
                detail["attendees"] += [a.strip() for a in line[len("**Optional:**"):].split(",") if a.strip()]
            elif line.strip() or detail["body"]:
                detail["body"].append(line)
            continue
        cells = _row_cells(line)
        if cells is None or len(cells) < 3:
            continue
        start = _start(day, cells[0], tz)
        if start is None:
            continue
        events.append({"day": day, "time": cells[0], "start": start, "subject": cells[1],
                       "location": cells[2], "duration": _duration(cells[3]) if len(cells) > 3 else None,
                       "attendees": [], "body": [], "has_detail": False})
    return events


def _read_calendar(name: str, tz) -> list[dict]:
    try:
        path = data_path("exchange-calendar-cache") / name
        if not path.is_file():
            return []
        return parse_calendar(path.read_text(encoding="utf-8"), tz)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"meeting-loop: calendar {name} unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def own_domains() -> set[str]:
    """Corporate domain, the domain of EXCHANGE_EMAIL, and MEETING_OWN_DOMAINS (comma list)."""
    out = {corporate_email_domain()}
    out.add((load_api_key("EXCHANGE_EMAIL", required=False) or "").strip().rpartition("@")[2].casefold())
    out |= {d.strip().lstrip("@").casefold()
            for d in (load_api_key("MEETING_OWN_DOMAINS", required=False) or "").split(",")}
    out.discard("")
    return out


def external_attendees(event: dict, own: set[str]) -> list[str]:
    out = []
    for label in event["attendees"]:
        if "@" not in label:
            continue  # a display name, not an address
        if label.rpartition("@")[2].casefold() not in own and label.casefold() not in {a.casefold() for a in out}:
            out.append(label)
    return out


def event_text(event: dict | None) -> str:
    if event is None:
        return "No calendar event matched this recording."
    lines = [f"Subject: {event['subject']}", f"Start: {event['start'].isoformat(timespec='minutes')}",
             f"Location: {event['location']}"]
    if event.get("duration"):
        lines.append(f"Duration: {int(event['duration'].total_seconds() // 60)} minutes")
    body = "\n".join(event["body"]).strip()[:BODY_CAP]
    lines.append(f"Notes:\n{body}" if body else "Notes: none")
    return "\n".join(lines)


# ============================================================
# Model, prompts, files
# ============================================================

def fill(template: str, values: dict[str, str]) -> str:
    """One pass, so a value (a transcript, a mail line) cannot carry a placeholder in."""
    return re.sub(r"\{(" + "|".join(map(re.escape, values)) + r")\}", lambda m: values[m.group(1)], template)


def ask(prompt: str, deadline: str, model: str) -> str | None:
    """The model's text, or None when it did not answer. Raises Stop on a refusal."""
    from scripts.utils import inference_queue
    from scripts.utils.inference_host import InferenceHostUnavailable
    try:
        answer = inference_queue.submit_and_wait(model, _body(prompt, MAX_TOKENS, None), deadline, QUEUE_TIMEOUT_S)
    except (inference_queue.QueueRefused, InferenceHostUnavailable) as exc:
        raise Stop(f"the inference queue refused: {exc}") from exc
    if answer is None:
        return None
    text = _content(answer)
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    return text or None


def slug(subject: str | None) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (subject or "").lower()).strip("-")[:40].strip("-")
    return s or "unknown"


def new_folder(base: Path, name: str) -> Path:
    """A folder that did not exist before: `name`, else `name-2`, `name-3`; nothing is overwritten."""
    n = 1
    while True:
        target = base / (name if n == 1 else f"{name}-{n}")
        try:
            target.mkdir()
            return target
        except FileExistsError:
            n += 1


def cap_transcript(text: str) -> str:
    if len(text) <= TRANSCRIPT_CAP:
        return text
    half = TRANSCRIPT_CAP // 2
    return f"{text[:half]}\n(cut)\n{text[-half:]}"


def _deadline(tz) -> str:
    return (datetime.now(timezone.utc) + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")


# ============================================================
# brief
# ============================================================

def _mail_lines(addresses: list[str]) -> dict[str, list[str]]:
    """For each address, the newest MAIL_LINES lines of the mail cache naming it, cut at MAIL_LINE_CAP."""
    found: dict[str, list[tuple[str, int, str]]] = {a: [] for a in addresses}
    try:
        cache = data_path("exchange-email-cache")
    except Exception as exc:  # noqa: BLE001 - DataPathError and its kin
        print(f"meeting-loop: exchange-email-cache cannot be named: {exc}", file=sys.stderr)
        return {a: [] for a in addresses}
    order = 0
    tz = get_default_tz()
    for fname in MAIL_FILES:
        path = cache / fname
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"meeting-loop: mail {fname} unreadable: {type(exc).__name__}", file=sys.stderr)
            continue
        for lines in mail_sections(text).values():
            when = mail_meta(lines).get("Date", "")
            # HOS-566 S14.N1: the cache writes the Date text in UTC with no zone marker
            try:
                stamp = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            except ValueError:
                stamp = None  # an empty Date shows as "undated", any other unreadable text unchanged
            if stamp is not None:
                when = stamp.astimezone(tz).strftime("%Y-%m-%d %H:%M")
            for line in lines:
                order += 1
                low = line.casefold()
                for a in addresses:
                    if a.casefold() in low:
                        found[a].append((when, order, line.strip()[:MAIL_LINE_CAP]))
    out = {}
    for a, rows in found.items():
        seen, keep = set(), []
        for when, _o, line in sorted(rows, key=lambda r: (r[0], -r[1]), reverse=True):
            if line in seen:
                continue
            seen.add(line)
            keep.append(f"[{when or 'undated'}] {line}")
            if len(keep) == MAIL_LINES:
                break
        out[a] = keep
    return out


def _threads() -> str:
    try:
        done = subprocess.run([str(VENV_PYTHON), str(ROOT / "scripts" / "thread.py"), "list", "--type", "business",
                               "--status", "active"], capture_output=True, text=True, timeout=120, cwd=ROOT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"meeting-loop: thread list failed: {type(exc).__name__}", file=sys.stderr)
        return "(thread list unavailable)"
    if done.returncode != 0:
        print(f"meeting-loop: thread list exited {done.returncode}", file=sys.stderr)
        return "(thread list unavailable)"
    return done.stdout.strip() or "(no active business threads)"


def _cards(addresses: list[str]) -> dict[str, dict | None]:
    from scripts.utils.crm import contact_index_by_email
    index = contact_index_by_email()
    return {a: index.get(a.casefold()) for a in addresses}


def _card_text(address: str, card: dict | None) -> str:
    if not card:
        return f"{address}: no CRM card"
    fields = ("name", "company", "title", "type", "status", "last_touch", "cadence", "region")
    parts = [f"{k}: {card[k]}" for k in fields if card.get(k)]
    return f"{address}: " + ("; ".join(parts) or "card with no fields")


def brief_folder_name(event: dict) -> str:
    return f"{event['start']:%Y-%m-%d-%H%M}_meeting-brief-{slug(event['subject'])}"


def cmd_brief(args) -> int:
    tz = get_default_tz()
    tomorrow = (datetime.now(tz).date() + timedelta(days=1)).isoformat()
    own = own_domains()
    events = [e for e in _read_calendar("upcoming.md", tz) if e["day"] == tomorrow]
    wanted = [(e, ext) for e in events
              if not re.match(r"^cancell?ed:", e["subject"], re.I) and (ext := external_attendees(e, own))]
    try:
        base = data_path("deliverables")
    except Exception as exc:  # noqa: BLE001 - DataPathError and its kin: nothing can be written
        print(f"meeting-loop: deliverables cannot be named: {exc}", file=sys.stderr)
        return 1
    todo = [(e, ext) for e, ext in wanted if not (base / brief_folder_name(e)).exists()]
    print(f"brief: {len(events)} event(s) on {tomorrow}, {len(wanted)} with an external attendee, "
          f"{len(wanted) - len(todo)} brief(s) already written, {len(todo)} to write")
    if args.dry_run or not todo:
        return 0
    model = current_model()
    if not model:
        print(empty_slot_line("meeting-loop"), file=sys.stderr)
        return 2
    template = BRIEF_PROMPT.read_text(encoding="utf-8")
    threads = _threads()
    deadline = _deadline(tz)
    for event, ext in todo:
        cards = _cards(ext)
        mail = _mail_lines(ext)
        prompt = fill(template, {
            "event": event_text(event),
            "attendees": "\n".join(f"- {a}" for a in ext),
            "cards": "\n".join(_card_text(a, cards[a]) for a in ext),
            "threads": threads,
            "mail": "\n\n".join(f"{a}:\n" + ("\n".join(mail[a]) or "(no mail lines)") for a in ext),
        })
        try:
            text = ask(prompt, deadline, model)
        except Stop as exc:
            print(f"meeting-loop: {exc}", file=sys.stderr)
            return 1
        if text is None:
            print(f"meeting-loop: brief for {event['start']:%H:%M}: the model did not answer", file=sys.stderr)
        folder = new_folder(data_write_dir("deliverables"), brief_folder_name(event))
        atomic_write_text(folder / "brief.md",
                          f"# Brief: {event['subject']}\n\n{event['start']:%Y-%m-%d %H:%M}, {event['location']}\n\n"
                          f"External attendees: {', '.join(ext)}\n\n{text or NO_ANSWER}\n")
        print(f"brief: written {folder.name}/brief.md")
    return 0


# ============================================================
# process
# ============================================================

def state_file() -> Path:
    return data_path("runtime:meeting-loop/state") / "processed.jsonl"


def read_state() -> dict[tuple, dict]:
    """The newest line per (path, size, mtime)."""
    path = state_file()
    newest: dict[tuple, dict] = {}
    if not path.is_file():
        return newest
    for num, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            newest[(row["path"], row["size"], row["mtime"])] = row
        except (ValueError, KeyError, TypeError) as exc:
            print(f"meeting-loop: {path.name} line {num} unreadable, skipped: {type(exc).__name__}", file=sys.stderr)
    return newest


def append_state(row: dict) -> None:
    directory = data_write_dir("runtime:meeting-loop/state")
    with open(directory / "processed.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def is_pending(row: dict | None, mtime: float, now: datetime) -> bool:
    if row is None:
        return True
    if row["status"] == "failed":
        return True
    if row["status"] == "unknown_meeting":
        return now < datetime.fromtimestamp(mtime, tz=timezone.utc) + UNKNOWN_RETRY
    return False


def _media_seconds(path: Path) -> float | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        done = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration",
                               "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=120)
        return float(done.stdout.strip()) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(f"meeting-loop: ffprobe failed on {path.name}: {type(exc).__name__}", file=sys.stderr)
        return None


def recording_start(path: Path, mtime: float, tz) -> datetime:
    m = OBS_NAME.match(path.stem)
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}",
                                     "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        except ValueError:
            print(f"meeting-loop: {path.name} is not a real date; using the file time", file=sys.stderr)
    end = datetime.fromtimestamp(mtime, tz=tz)
    seconds = _media_seconds(path)
    return end - timedelta(seconds=seconds) if seconds else end


def match_event(start: datetime, tz) -> dict | None:
    """The calendar event a recording starting at `start` belongs to; upcoming.md first, else
    the day's own file. HELM's rule (review round 1, amending decision 3): an event whose span
    (start plus Duration) contains the recording start wins, of several the latest start; only
    when none does, an event starting within 15 minutes either side of it, the nearest start
    first and a tie to the earlier one."""
    day = start.date().isoformat()
    for events in (_read_calendar("upcoming.md", tz), _read_calendar(f"{day}.md", tz)):
        events = [e for e in events if e["day"] == day]
        inside = [e for e in events
                  if e["duration"] is not None and e["start"] <= start <= e["start"] + e["duration"]]
        if inside:
            return max(inside, key=lambda e: e["start"])
        near = [e for e in events if abs(e["start"] - start) <= MATCH_WINDOW]
        if near:
            return min(near, key=lambda e: (abs(e["start"] - start), e["start"]))
    return None


# A read through /mnt/c (the WSL 9p client) can fail transiently with ENOMEM when
# memory is fragmented, so a recording is copied in chunks with retries (HOS-461).
COPY_CHUNK = 1024 * 1024
COPY_RETRY_WAIT_S = 5
COPY_RETRY_BUDGET_S = 180


def local_copy(src: Path, dest: Path) -> None:
    """Copy `src` to `dest` (mode 0o600) through a `.part` file; `src` is never written.

    A read that fails with ENOMEM is retried from the same offset after
    COPY_RETRY_WAIT_S seconds, until COPY_RETRY_BUDGET_S seconds of waiting are
    spent; then, or at once on any other OSError, the error is raised and the
    partial file removed (HOS-461).
    """
    part = dest.with_name(dest.name + ".part")
    try:
        with open(src, "rb") as fh:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                slept = 0
                while True:
                    pos = fh.tell()
                    try:
                        chunk = fh.read(COPY_CHUNK)
                    except OSError as exc:
                        if exc.errno != errno.ENOMEM:
                            raise
                        if COPY_RETRY_WAIT_S <= 0 or slept + COPY_RETRY_WAIT_S > COPY_RETRY_BUDGET_S:
                            raise
                        time.sleep(COPY_RETRY_WAIT_S)
                        slept += COPY_RETRY_WAIT_S
                        fh.seek(pos)
                        continue
                    if not chunk:
                        break
                    out.write(chunk)
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def transcribe(path: Path, cache: Path) -> str | None:
    """The transcript text, or None when transcription failed (retried next run).

    The recording is copied to the cache first because a read through /mnt/c can
    fail transiently with ENOMEM (HOS-461).
    """
    out = cache / f"{path.stem}.transcribe.tmp"
    local = cache / f"{path.stem}.recording{path.suffix}"
    try:
        local_copy(path, local)
    except OSError as exc:
        print(f"meeting-loop: copy of {path.name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    try:
        try:
            done = subprocess.run([str(VENV_PYTHON), str(ROOT / "scripts" / "transcribe-media.py"), str(local),
                                   "--engine", "lemonade", "--format", "txt", "--timestamps", "--quiet",
                                   "--out", str(out)], capture_output=True, text=True,
                                  timeout=TRANSCRIBE_TIMEOUT_S, cwd=ROOT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"meeting-loop: transcription of {path.name} failed: {type(exc).__name__}", file=sys.stderr)
            return None
        try:
            if done.returncode != 0:
                print(f"meeting-loop: transcription of {path.name} exited {done.returncode}: "
                      f"{(done.stderr or '').strip()[-300:]}", file=sys.stderr)
                return None
            return out.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"meeting-loop: transcript of {path.name} unreadable: {type(exc).__name__}", file=sys.stderr)
            return None
    finally:
        out.unlink(missing_ok=True)  # our own temporary output, never the recording
        local.unlink(missing_ok=True)  # our own copy; the recording itself is untouched


def _crm_proposal(event: dict | None, start: datetime, own: set[str]) -> str:
    subject = event["subject"] if event else "unknown"
    ext = external_attendees(event, own) if event else []
    lines = [f"# CRM log proposal: {subject}", "",
             "For the operator to approve; nothing here was written to a CRM card.", ""]
    cards = _cards(ext) if ext else {}
    for a in ext:
        name = (cards.get(a) or {}).get("name") or a
        lines.append(f'- {start:%Y-%m-%d} {name}: meeting "{subject}", see summary.md')
    if not ext:
        lines.append("(no external attendee known for this meeting)")
    return "\n".join(lines) + "\n"


def symlinked_component(path: Path) -> Path | None:
    """The first symlink among `path` and its parents (made absolute, not resolved), or None."""
    path = path.absolute()
    return next((p for p in (path, *path.parents) if p.is_symlink()), None)


def safe_recording(path: Path, root: Path) -> os.stat_result | None:
    """The lstat of a plain recording file directly inside `root` (the resolved folder), or None
    with one stderr line: a symlink, a non-regular file or a path resolving outside is skipped."""
    try:
        if path.is_symlink():
            print(f"meeting-loop: {path.name} is a symlink; skipped", file=sys.stderr)
            return None
        st = path.lstat()
        inside = path.resolve().parent == root
    except OSError as exc:  # removed or unreadable since the listing: skip it, the run goes on
        print(f"meeting-loop: {path.name} cannot be read now ({type(exc).__name__}); skipped", file=sys.stderr)
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if not inside:
        print(f"meeting-loop: {path.name} resolves outside MEETING_RECORDINGS_DIR; skipped", file=sys.stderr)
        return None
    return st


def handle(path: Path, size: int, mtime: float, tz, own: set[str], deadline: str, model: str) -> dict:
    """One recording; returns its processed.jsonl line. Raises Stop."""
    start = recording_start(path, mtime, tz)
    event = match_event(start, tz)
    row = {"path": str(path), "size": size, "mtime": mtime, "status": "unknown_meeting",
           "subject": event["subject"] if event else None,
           "event_start": event["start"].isoformat() if event else None,
           "processed_at": None, "deliverable_folder": None}
    if event is None:
        row["processed_at"] = datetime.now(tz).isoformat(timespec="seconds")
        return row
    cache = data_write_dir("runtime:meeting-loop/cache")
    text = transcribe(path, cache)
    if text is None:
        row["status"] = "failed"
        row["processed_at"] = datetime.now(tz).isoformat(timespec="seconds")
        return row
    atomic_write_text(cache / f"{path.stem}.txt",
                      f"Subject: {event['subject'] or 'unknown'}\nEvent-Start: {row['event_start'] or 'unknown'}\n"
                      f"Recording: {path.name}\n\n{text}", mode=0o600)
    ev = event_text(event)
    summary = ask(fill(SUMMARY_PROMPT.read_text(encoding="utf-8"),
                       {"event": ev, "transcript": cap_transcript(text)}), deadline, model)
    followup = ask(fill(FOLLOWUP_PROMPT.read_text(encoding="utf-8"),
                        {"event": ev, "summary": summary or NO_ANSWER}), deadline, model) if summary else None
    name = f"{start:%Y-%m-%d-%H%M}_meeting-{slug(event['subject'])}"
    folder = new_folder(data_write_dir("deliverables"), name)
    atomic_write_text(folder / "transcript.md", f"# Transcript: {event['subject']}\n\nRecording: {path.name}\n"
                                                f"Event start: {row['event_start']}\n\n{text}")
    atomic_write_text(folder / "summary.md", f"# Summary: {event['subject']}\n\n{summary or NO_ANSWER}\n")
    atomic_write_text(folder / "crm-log-proposal.md", _crm_proposal(event, start, own))
    draft = new_folder(data_write_dir("drafts"), f"{name}-followup")
    atomic_write_text(draft / "followup.md", f"# Follow-up draft (not sent): {event['subject']}\n\n"
                                            f"{followup or NO_ANSWER}\n")
    row["status"] = "done" if summary and followup else "failed"
    row["deliverable_folder"] = folder.name
    row["processed_at"] = datetime.now(tz).isoformat(timespec="seconds")
    return row


def run_extract() -> None:
    try:
        done = subprocess.run([str(VENV_PYTHON), str(ROOT / "scripts" / "commitments.py"), "extract",
                               "--source", "meeting"], cwd=ROOT, timeout=6 * 3600)
        print(f"meeting-loop: commitments extract --source meeting exited {done.returncode}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"meeting-loop: commitments extract --source meeting failed: {type(exc).__name__}", file=sys.stderr)


def cmd_process(args) -> int:
    folder = (load_api_key("MEETING_RECORDINGS_DIR", required=False) or "").strip()
    if not folder:
        print("meeting-loop: MEETING_RECORDINGS_DIR not set")
        return 0
    rec_dir = Path(folder)
    link = symlinked_component(rec_dir)
    if link is not None:
        print(f"meeting-loop: MEETING_RECORDINGS_DIR has a symlinked component ({link}); refused", file=sys.stderr)
        return 1
    if not rec_dir.is_dir():
        print(f"meeting-loop: MEETING_RECORDINGS_DIR is not an existing directory: {rec_dir}", file=sys.stderr)
        return 1
    root = rec_dir.resolve()
    tz = get_default_tz()
    now = datetime.now(timezone.utc)
    state = read_state()
    pending, young = [], 0
    for path in sorted(rec_dir.iterdir()):
        if path.suffix.lower() not in RECORDING_EXTS:
            continue
        st = safe_recording(path, root)
        if st is None:
            continue
        if now - datetime.fromtimestamp(st.st_mtime, tz=timezone.utc) < SETTLE:
            young += 1
            continue
        if is_pending(state.get((str(path), st.st_size, st.st_mtime)), st.st_mtime, now):
            pending.append((path, st.st_size, st.st_mtime))
    print(f"process: {len(pending)} recording(s) to process, {young} still too young")
    if args.dry_run:
        for path, _size, mtime in pending:
            start = recording_start(path, mtime, tz)
            event = match_event(start, tz)
            print(f"  would process a recording starting {start:%Y-%m-%d %H:%M}: "
                  f"{'matched an event' if event else 'no event matched'}")
        return 0
    model = current_model()
    if pending and not model:
        print(empty_slot_line("meeting-loop"), file=sys.stderr)
        return 2
    own = own_domains()
    deadline = _deadline(tz)
    for path, size, mtime in pending:
        st = safe_recording(path, root)  # again just before the file is opened
        if st is None or (st.st_size, st.st_mtime) != (size, mtime):
            continue  # changed since the listing: the next run sees it afresh
        try:
            row = handle(path, size, mtime, tz, own, deadline, model)
        except Stop as exc:
            print(f"meeting-loop: {exc}", file=sys.stderr)
            return 1
        append_state(row)
        print(f"process: {path.name}: {row['status']}")
    run_extract()
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (("brief", "write tomorrow's meeting briefs"), ("process", "process new meeting recordings")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--dry-run", action="store_true", help="list what it would do; call no model, write nothing")
    return ap


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a bad argument already; keep its code
        return int(exc.code or 0)
    return {"brief": cmd_brief, "process": cmd_process}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
