#!/usr/bin/env python3
"""Weekly market and competitor pulse (HOS-442).

Reads the topics from two records, fetches recent news on each through the
existing web search (`scripts/firecrawl.py search`, run under
`scripts/proxy-run.py --route 1`), summarises the results in ONE call to the
LOCAL model through the inference queue, writes one file, and notifies the
operator once on his own sink.

Usage:
    market-pulse.py run              # fetch, summarise, write, notify
    market-pulse.py run --dry-run    # print the topic count only

Topics, parsed by heading with no model:
    current-data  "## Competitive Intelligence Snapshot": the first cell of each
                  table row (header and separator rows skipped), with bold
                  marks, link targets and any "( ... )" removed.
    strategy      "## Target Segments (Priority Order)": the bold text of each
                  numbered item.
A section ends at the next "## " line. Duplicates (casefold) are dropped.

Recency: Firecrawl search has no date filter. The month and year of the run,
written into each query, is the only recency hint.

Output: one folder `YYYY-MM-DD-HHMM_market-pulse` under the registry name
`deliverables`, holding `market-pulse.md` with the sections Summary, By topic,
Sources and Failures. One run writes one new folder and touches no older one.

Exit codes:
    0  the run finished (a refused route, failed fetches and an unanswered
       model are reported in the file and the notification, not as failures)
    1  a record could not be resolved or read (nothing fetched, no notify),
       or the output could not be written (no notify)
    2  zero topics, or slot 1 of the models file is empty (each notified once,
       nothing fetched)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.utils.data_path import DataPathError, data_path, data_write_dir  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402

# ============================================================
# Configuration
# ============================================================

PYTHON = ROOT / ".venv" / "bin" / "python"
PROMPT_FILE = ROOT / "scripts" / "prompts" / "market-pulse.txt"
CURRENT_DATA_HEADING = "## Competitive Intelligence Snapshot"
STRATEGY_HEADING = "## Target Segments (Priority Order)"
ROUTE = "1"
RESULTS_PER_TOPIC = 5
FETCH_TIMEOUT_S = 600
TEXT_PER_RESULT = 1_500
INPUT_CAP = 40_000
MAX_TOKENS = 2048
QUEUE_TIMEOUT_S = 600
RUN_DEADLINE = timedelta(hours=6)
OUTPUT_FILE = "market-pulse.md"
# English month names, independent of the process locale.
MONTHS = ("January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
REFUSED_PREFIX = "[proxy-run] REFUSED"
SEPARATOR_ROW = re.compile(r"^\|[\s:|-]+\|?$")
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
PARENTHETICAL = re.compile(r"\s*\([^)]*\)")
NUMBERED_BOLD = re.compile(r"^\s*\d+\.\s+\*\*(.+?)\*\*")


# ============================================================
# Topics
# ============================================================

def section(text: str, heading: str) -> list[str]:
    """The lines under `heading`, up to the next "## " line. Empty when absent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == heading:
            out = []
            for later in lines[i + 1:]:
                if later.startswith("## "):
                    break
                out.append(later)
            return out
    return []


def clean_cell(cell: str) -> str:
    cell = cell.replace("**", "")
    cell = LINK.sub(r"\1", cell)
    cell = PARENTHETICAL.sub("", cell)
    return cell.strip()


def table_topics(lines: list[str]) -> list[str]:
    rows = [ln.strip() for ln in lines if ln.strip().startswith("|")]
    out = []
    for n, row in enumerate(rows):
        if n == 0 or SEPARATOR_ROW.match(row):
            continue
        cells = row.split("|")
        if len(cells) > 1 and (name := clean_cell(cells[1])):
            out.append(name)
    return out


def list_topics(lines: list[str]) -> list[str]:
    return [m.group(1).strip() for ln in lines if (m := NUMBERED_BOLD.match(ln)) and m.group(1).strip()]


def topics_from(current_text: str, strategy_text: str) -> list[str]:
    found = (table_topics(section(current_text, CURRENT_DATA_HEADING))
             + list_topics(section(strategy_text, STRATEGY_HEADING)))
    seen, out = set(), []
    for t in found:
        if t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
    return out


# ============================================================
# Fetch
# ============================================================

def run_fetch(query: str) -> subprocess.CompletedProcess:
    """One search through the proxy route. The seam a verification stub replaces."""
    cmd = [str(PYTHON), str(ROOT / "scripts" / "proxy-run.py"), "--route", ROUTE, "--",
           str(PYTHON), str(ROOT / "scripts" / "firecrawl.py"), "search", query,
           "--limit", str(RESULTS_PER_TOPIC), "--format", "json", "--quiet"]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, timeout=FETCH_TIMEOUT_S, check=False)


def refused(stderr: str) -> bool:
    return any(ANSI.sub("", line).startswith(REFUSED_PREFIX) for line in (stderr or "").splitlines())


def parse_results(stdout: str) -> list[dict]:
    """Title, url and text of each result, read as render_search in firecrawl.py does."""
    data = json.loads(stdout)
    out = []
    for r in data.get("results") or []:
        meta = r.get("metadata") or {}
        out.append({"url": r.get("url") or meta.get("source_url") or "unknown",
                    "title": r.get("title") or meta.get("title") or "",
                    "text": r.get("markdown") or r.get("description") or ""})
    return out


def fetch_all(topics: list[str], month: str):
    """(results per topic, failures, stopped line or None, refused on the first topic)."""
    by_topic: dict[str, list[dict]] = {}
    failures: list[str] = []
    for k, topic in enumerate(topics, 1):
        try:
            proc = run_fetch(f"{topic} news {month}")
        except (subprocess.TimeoutExpired, OSError) as exc:
            failures.append(f"{topic}: fetch did not finish ({type(exc).__name__})")
            continue
        if proc.returncode != 0 and refused(proc.stderr):
            return by_topic, failures, f"Stopped: proxy route {ROUTE} refused at topic {k} of {len(topics)}", k == 1
        if proc.returncode != 0:
            failures.append(f"{topic}: fetch exited {proc.returncode}")
            continue
        try:
            by_topic[topic] = parse_results(proc.stdout)
        except (json.JSONDecodeError, AttributeError, TypeError) as exc:
            failures.append(f"{topic}: output was not search JSON ({type(exc).__name__})")
    return by_topic, failures, None, False


# ============================================================
# Summary
# ============================================================

def submit(model: str, body: dict, deadline: str, timeout_s: float):
    """The queue call. The seam a verification stub replaces."""
    from scripts.utils import inference_queue
    return inference_queue.submit_and_wait(model, body, deadline, timeout_s)


def model_input(by_topic: dict[str, list[dict]]) -> str:
    """The results sent to the model, capped at INPUT_CAP characters in total."""
    blocks, total = [], 0
    for results in by_topic.values():
        for r in results:
            block = f"Title: {r['title']}\nURL: {r['url']}\nText: {r['text'][:TEXT_PER_RESULT]}"
            if total + len(block) > INPUT_CAP:
                return "\n\n".join(blocks)
            blocks.append(block)
            total += len(block) + 2
    return "\n\n".join(blocks)


def summarise(by_topic: dict[str, list[dict]], tz, model: str) -> str:
    from scripts.commitments import _body, _content
    from scripts.utils.inference_host import InferenceHostUnavailable
    from scripts.utils.inference_queue import QueueRefused

    text = model_input(by_topic)
    if not text:
        return "(not summarised: no results to summarise)"
    prompt = PROMPT_FILE.read_text(encoding="utf-8").replace("{results}", text)
    deadline = (datetime.now(timezone.utc) + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")
    try:
        answer = submit(model, _body(prompt, MAX_TOKENS, None), deadline, QUEUE_TIMEOUT_S)
    except (QueueRefused, InferenceHostUnavailable) as exc:
        print(f"market-pulse: the inference queue refused: {exc}", file=sys.stderr)
        return "(not summarised: inference queue refused)"
    content = _content(answer) if answer is not None else None
    if not content or not content.strip():
        return "(not summarised: model did not answer)"
    return content.strip()


# ============================================================
# Output
# ============================================================

def render(day: str, topics: list[str], by_topic, failures, stopped, summary: str | None) -> str:
    parts = [f"# Market pulse {day}", "",
             "Recency: Firecrawl search has no date filter; the month in each query is the only recency hint.", ""]
    if stopped:
        parts += [stopped, ""]
    if summary is not None:
        parts += ["## Summary", "", summary, "", "## By topic", ""]
        for topic in topics:
            if topic not in by_topic:
                continue
            parts.append(f"### {topic}")
            parts += [f"- {r['title'] or '(no title)'}: {r['url']}" for r in by_topic[topic]] or ["- (no results)"]
            parts.append("")
        parts += ["## Sources", ""]
        parts += [f"- {r['url']}" for results in by_topic.values() for r in results] or ["- (none)"]
        parts.append("")
    parts += ["## Failures", ""]
    parts += [f"- {f}" for f in failures] or ["- (none)"]
    return "\n".join(parts) + "\n"


def write_output(stamp: str, text: str) -> Path:
    """Write the run's file into a new folder; raises OSError or DataPathError."""
    folder = data_write_dir("deliverables") / f"{stamp}_market-pulse"
    folder.mkdir(exist_ok=False)
    target = folder / OUTPUT_FILE
    tmp = folder / (OUTPUT_FILE + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target


def send_notice(text: str) -> None:
    """One notification to the operator's own sink. The seam a verification stub replaces."""
    from scripts.utils.paths import load_env
    from scripts.utils.telegram_notify import SELF_TARGET_ENV_VAR, notify
    # .env first: under systemd the unit carries no EnvironmentFile, so os.environ alone
    # is empty. The pinned sink, else the target the other notifiers bottom out in.
    load_env()
    target = os.environ.get(SELF_TARGET_ENV_VAR) or os.environ.get("ODIN_CADENCE_TELEGRAM_TARGET", "")
    if not notify(target, text):
        print("market-pulse: notify not sent", file=sys.stderr)


def queue_or_send(text: str) -> None:
    """A clean run's line waits for the next 08:00 morning package (HOS-479); else `send_notice`."""
    from scripts.utils import morning_outbox
    from scripts.utils.paths import load_env
    from scripts.utils.telegram_notify import SELF_TARGET_ENV_VAR
    load_env()
    target = os.environ.get(SELF_TARGET_ENV_VAR) or os.environ.get("ODIN_CADENCE_TELEGRAM_TARGET", "")
    if target and morning_outbox.add("market-pulse", text, late="next"):
        print("market-pulse: notice queued for the next 08:00 morning package", file=sys.stderr)
        return
    send_notice(text)


# ============================================================
# Commands
# ============================================================

def cmd_run(args) -> int:
    tz = get_default_tz()
    now = datetime.now(tz)
    day, stamp = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d-%H%M")
    try:
        current_text = data_path("current-data").read_text(encoding="utf-8")
        strategy_text = data_path("strategy").read_text(encoding="utf-8")
        topics = topics_from(current_text, strategy_text)
    except (DataPathError, OSError, UnicodeDecodeError) as exc:
        print(f"market-pulse: a topic record could not be read: {exc}", file=sys.stderr)
        return 1
    if args.dry_run:
        print(f"market-pulse: {len(topics)} topics")
        return 0 if topics else 2
    if not topics:
        print("market-pulse: zero topics found in current-data and strategy; nothing fetched", file=sys.stderr)
        send_notice(f"Market pulse {day}: zero topics found, nothing fetched")
        return 2
    # Slot 1 is checked before anything is fetched, so a run that could not summarise fetches nothing.
    from scripts.commitments import current_model, empty_slot_line
    model = current_model()
    if not model:
        line = empty_slot_line("market-pulse")
        print(line, file=sys.stderr)
        # Exit 2 is a success for the unit, so this notice is the only alarm (HOS-525).
        send_notice(f"Market pulse {day}: nothing fetched; {line}")
        return 2

    by_topic, failures, stopped, first_refused = fetch_all(topics, f"{MONTHS[now.month - 1]} {now.year}")
    if first_refused:
        send_notice(f"Market pulse {day}: proxy route {ROUTE} refused, nothing fetched")
        return 0
    every_failed = not by_topic and stopped is None
    summary = None if every_failed else summarise(by_topic, tz, model)
    try:
        path = write_output(stamp, render(day, topics, by_topic, failures, stopped, summary))
    except (OSError, DataPathError) as exc:
        print(f"market-pulse: the output could not be written: {exc}", file=sys.stderr)
        return 1
    if every_failed:
        send_notice(f"Market pulse {day}: every fetch failed, {path}")
    elif failures or stopped is not None:
        # A partial run is reported directly, as before.
        send_notice(f"Market pulse {day}: {len(topics)} topics, {path}")
    else:
        queue_or_send(f"Market pulse {day}: {len(topics)} topics, {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Weekly market and competitor pulse (HOS-442).")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="fetch, summarise, write one file, notify once")
    p_run.add_argument("--dry-run", action="store_true",
                       help="print the topic count; fetch, summarise, write and notify nothing")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
