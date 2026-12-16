#!/usr/bin/env python3
"""Speed and accuracy of the sub-model that /census would call per slice.

An RLM run makes a handful of root calls and hundreds of sub-calls. The sub-calls
are the cost and the risk: they are cheap individually, and they are where a small
model quietly degrades as the slice grows. This measures both, on the real shape
of a sub-call -- a slice of a real document plus one pointwise question, answered
as strict JSON.

Ground truth is computed by code, never by a judge model. Three tasks per
document, each mechanically decidable: read a frontmatter field, count checkbox
lines in a named section, test for a substring. A model that scores badly here
would score badly inside /census for the same reason.

Two properties this file exists to protect, both learned the hard way on
2026-08-13:

* **A slice must actually be a slice.** `text[:50000]` on a corpus whose files
  are 5k long returns the whole file, and three "slice widths" collapse into one
  measurement wearing three hats. Long slices are therefore drawn from trees that
  hold long documents, and every case records the length it ACTUALLY got beside
  the width it asked for. `--dry-run` fails a width whose cases are mostly short.
* **The corpus is private.** Every call ships live workspace text to a third
  party, so the runner list is explicit, one-entry, and disabled-by-default for
  everything else, and a declared-sensitive session refuses the whole run rather
  than silently skipping a model.

Usage:
    python scripts/census-submodel-bench.py all --dry-run     # plan only, no network
    python scripts/census-submodel-bench.py accuracy
    python scripts/census-submodel-bench.py speed
    python scripts/census-submodel-bench.py all

Exit codes: 0 ok, 2 setup error (no documents, sensitive session, or - under
--dry-run ONLY - a degenerate width), 3 every enabled runner was unreachable.

"degenerate width" used to be listed unscoped, and a real run does not exit 2
for one: it tags the cell [DEGENERATE], records `degenerate: true` in the
report, and exits 0. That is deliberate. A degenerate cell must never read as a
measurement, and it does not - but throwing away a run whose other widths ARE
measurements would trade one honest report for none.

Coverage: none live since the 2026-09-21 test-suite split. The degenerate-cell
rule above is still the rule and this file is the only thing enforcing it.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.api import load_api_key
from scripts.utils.atomic import atomic_write_text
from scripts.utils.claude_models import latest
from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET, YELLOW
from scripts.utils.inference_host import generation_host
from scripts.utils import proxy_transport
from scripts.utils import remote_models
from scripts.utils.proxy_transport import PROXY_BASE_URL
from scripts.utils.user_agent import user_agent
from scripts.utils.sensitive import is_sensitive, sensitivity_is_declared
from scripts.utils.data_path import data_path, data_read
from scripts.utils.workspace import get_default_tz, get_knowledge_dir

# ============================================================
# Configuration
# ============================================================

# The proxy is reached through `scripts/utils/proxy_transport`, the shared path.
PROXY_URL = f"{PROXY_BASE_URL}/chat/completions"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"


@lru_cache(maxsize=1)
def ollama_url() -> str:
    """The local-model endpoint, same source chronicle.py uses.

    `generate:` in the machine-local `config/inference-hosts.yaml`, overridden by
    `HEADING_OS_INFERENCE_GENERATE_HOST`, degrading to the local daemon when
    neither answers. A speed number is only comparable to another one taken on
    the same host, so `score_speed` stamps `endpoint` on every timing it
    returns, via `_endpoint`. The promise used to live in this sentence alone
    and nothing delivered it: two runs against different
    `HEADING_OS_INFERENCE_GENERATE_HOST` values wrote two reports with no way
    to tell the hosts apart, which is exactly the un-attributed number this
    docstring says must not exist.

    Resolved on first use rather than at import, because it probes and
    `--dry-run` promises no network.
    """
    return f"{generation_host()}/api/chat"

DOC_COUNT = 30
SLICE_WIDTHS = (4_000, 20_000, 50_000)
# A width is degenerate when most of its cases could not be filled to it: the
# slice then equals a shorter one and measures nothing new.
MIN_FILLED_FRACTION = 0.6

# A width whose cases share too few distinct truths cannot measure a model.
# Measured 2026-08-13 on the shipped builder: at width 50000 all 30 cases had the
# SAME truth, so the constant answer {"field": null, "checkboxes": 0,
# "mentions": false} scored 90/90 - and its score ROSE with width, inverting the
# drift signal the harness exists to detect. The filled-fraction guard saw 28/30
# filled and printed "fit".
MIN_DISTINCT_TRUTH_FRACTION = 0.4
PARALLELISM = 8
SPEED_SAMPLE = 5


@dataclass
class Runner:
    """One model under test.

    `enabled` is the egress switch. Everything but the chosen sub-model ships
    disabled with its reason recorded, so the history of what was ruled out
    survives in the file instead of in someone's memory, and so turning a model
    back on is a deliberate edit rather than a side effect of running the script.
    """

    label: str
    transport: str          # "proxy" | "ollama" | "anthropic"
    model: str
    enabled: bool
    reason: str


# The candidate ids are the list `benchmarks.census-submodel-bench` of the
# remote models file (HOS-609): no model id is written here. Each position of
# that list keeps its transport, its switch and the reason it carries, below,
# in the same order (the list as seeded on 2026-12-13 kept the order of this
# table).
BENCH = "census-submodel-bench"
RUNNER_SLOTS: tuple[tuple[str, bool, str], ...] = (
    ("proxy", True,
     "chosen sub-model: 18/18 at both widths measured 2026-08-13, and "
     "non-Anthropic, so a run never eats the Claude Code subscription quota"),
    ("proxy", False,
     "reserve only; enabling it is a fresh decision about shipping private "
     "text to another provider, not an automatic fallback"),
    ("proxy", False,
     "ruled out 2026-08-13: 18/18 at 4k collapsing to 12/18 at 20k -- the "
     "context-growth drift this benchmark exists to catch"),
    ("ollama", False,
     "ruled out 2026-08-13 on both axes: 52 minutes for 200 calls, and "
     "11/18 at 4k falling to 7/18 at 20k with the JSON format itself breaking"),
)


def runners() -> tuple[Runner, ...]:
    """The runners of this bench: one per id of the bench's list, with its
    slot, then the Anthropic family runner. An id with no slot, or a slot with
    no id, is said on stderr and left out. Positions are kept: an empty or
    malformed candidate leaves its slot disabled and never moves the next id
    into it (review round 1, 1:4). A list that is not a list is refused."""
    # An absent key is an empty list; an explicit null is refused like any
    # other non-list (review round 2, 2:3).
    listed = remote_models.section("benchmarks").get(BENCH, [])
    if not isinstance(listed, list):
        print(f"{RED}{BENCH}: benchmarks.{BENCH} in {remote_models.config_path()} "
              f"is not a list{RESET}", file=sys.stderr)
        raise SystemExit(2)
    if len(listed) != len(RUNNER_SLOTS):
        print(f"{YELLOW}{BENCH}: the remote models file lists {len(listed)} candidate(s) for "
              f"{len(RUNNER_SLOTS)} slot(s); the extra ones are left out.{RESET}", file=sys.stderr)
    out = []
    for (transport, enabled, reason), mid in zip(RUNNER_SLOTS, listed, strict=False):
        if not (isinstance(mid, str) and mid):
            print(f"{YELLOW}{BENCH}: candidate {len(out) + 1} is empty; its slot is left "
                  f"disabled.{RESET}", file=sys.stderr)
            mid, enabled = "", False
        out.append(Runner(f"{transport} {mid}", transport, mid, enabled, reason))
    # Family name, never a release id: `scripts/utils/claude_models.latest`
    # resolves it at call time, so a new flagship reaches this bench with no edit.
    out.append(Runner("api haiku", "anthropic", "haiku", False,
                      "paid API path; only worth enabling when speed matters more than cost"))
    return tuple(out)


# Russian on purpose: the task prompt is a measured benchmark condition; English would break comparison.
TASK_PROMPT = (
    "Ответь СТРОГО одним JSON-объектом, без пояснений и без markdown-ограждения:\n"
    '{{"field": "YYYY-MM-DD" | null, "checkboxes": <целое>, "mentions": true|false}}\n\n'
    "field - значение поля {field_key} из заголовка документа, либо null если его нет.\n"
    "checkboxes - сколько строк вида '- [ ]' в разделе '{section}'. "
    "Если раздела нет или строк нет, 0.\n"
    'mentions - встречается ли в тексте подстрока "{marker}" (регистр не важен).\n\n'
    "ДОКУМЕНТ:\n"
)

FIELD_KEY = "last_touched"
SECTION = "Open follow-ups"
# The substring probe. Deliberately a token that does not occur in the corpus, so
# no real name has to be embedded here or passed on the command line. --marker
# overrides it.
#
# It is PLANTED into every other case (`MARKER_PLANT_EVERY`), which the 2026-08-13
# audit showed is the difference between a probe and a gift: with the token absent
# from the whole corpus the honest answer was `false` on all 90 cases at all
# widths, so any model biased toward `false` collected a third of every accuracy
# cell without reading anything. Planting it keeps the token synthetic and makes
# the answer depend on the document in front of the model.
DEFAULT_MARKER = "zzq-census-probe-token"
MARKER_PLANT_EVERY = 2


# ============================================================
# Corpus sampling
# ============================================================

@dataclass
class Case:
    path: Path
    text: str
    width: int
    actual_len: int
    truth: dict

    @property
    def filled(self) -> bool:
        """True when the document was long enough to fill the requested width."""
        return self.actual_len >= self.width


def _truth(text: str, marker: str) -> dict:
    """Ground truth for one slice, computed by code.

    Deliberately mirrors the question wording rather than the corpus schema: what
    is being measured is whether the model can read what is in front of it.
    """
    # `[^\S\n]*`, never `\s*`: `\s` matches a newline, so with `re.M` the anchor
    # sat on `^last_touched:` while the gap consumed the line break and the date
    # group matched a date that STARTED A LATER LINE. An empty or absent field
    # then recorded a truth of that date, a model answering `null` correctly lost
    # the point, and a model hallucinating the same way the regex did won it -
    # the code-computed ground truth this file exists to protect, corrupted in
    # the `field` third of every affected case. Found 2026-08-29.
    field_match = re.search(
        rf"^{re.escape(FIELD_KEY)}:[^\S\n]*'?(\d{{4}}-\d{{2}}-\d{{2}})", text, re.M)
    section_match = re.search(
        rf"^## {re.escape(SECTION)}\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S,
    )
    return {
        "field": field_match.group(1) if field_match else None,
        "checkboxes": len(re.findall(r"^- \[ \]", section_match.group(1), re.M)) if section_match else 0,
        "mentions": marker.lower() in text.lower(),
    }


def _candidate_docs(min_len: int, want: int) -> list[Path]:
    """Documents of at least `min_len` CHARACTERS, threads first.

    Threads are the shape a sub-call actually sees, so they are preferred. They
    top out around 38k characters, so the long widths fall through to knowledge
    and to the registry names `research-surveys` and `deliverables`, which do
    hold documents past 50k.

    Characters, not bytes, because `build_cases` cuts with `text[:width]` and a
    filter in the other unit is not a filter. Until 2026-08-23 this compared
    `st_size` against `min_len`: on a Cyrillic corpus, where UTF-8 spends two
    bytes per character, a 50,000-byte Russian thread carries ~25,000 characters
    and half-filled every long slice while passing the guard. The degenerate-
    width check this file exists to protect was reporting DEGENERATE for documents
    that were long enough by the only unit the script actually measures in.

    `st_size` survives as a cheap PRE-filter, which is sound in one direction
    only: UTF-8 never spends fewer than one byte per character, so a file whose
    byte count is below `min_len` cannot possibly hold `min_len` characters. The
    survivors are then decoded and counted.
    """
    picked: list[Path] = []
    seen: set[Path] = set()
    long_homes = (data_read("research-surveys")
                  + data_read("deliverables"))
    from scripts.utils.threads_lib import business_thread_dirs
    roots = [(d, "*.md") for d in business_thread_dirs()]  # every account's too
    roots += [(get_knowledge_dir(), "**/*.md")]
    roots += [(home, "**/*.md") for home in long_homes if home.is_dir()]
    for root, pattern in roots:
        if not root.exists():
            continue
        for path in sorted(root.glob(pattern)):
            if path in seen or not path.is_file():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size < min_len:
                continue
            if min_len and not _has_chars(path, min_len):
                continue
            seen.add(path)
            picked.append(path)
            if len(picked) >= want:
                return picked
    return picked


def _doc_length(path: Path) -> int:
    """Characters in the decoded document, 0 when it cannot be read.

    Characters, matching `_has_chars` and `build_cases`'s `text[:width]` cut.
    Sorting on `st_size` would reintroduce the byte-versus-character confusion
    that under-filled every long slice on a Cyrillic corpus until 2026-08-23.
    An unreadable file sorts last rather than raising: the fallback's job is to
    fill the slice, not to refuse the run.
    """
    try:
        return len(path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return 0


def _has_chars(path: Path, min_len: int) -> bool:
    """True when the decoded document holds at least `min_len` characters."""
    try:
        return len(path.read_text(encoding="utf-8", errors="ignore")) >= min_len
    except OSError:
        return False


def constant_baseline(cases: list["Case"]) -> tuple[int, int]:
    """(hits, total) a model scores by answering the modal value to everything.

    Printed beside the real score so a reader can see how much of it was earned.
    A cell that beats nothing is not a measurement.
    """
    if not cases:
        return 0, 0
    fields = [c.truth["field"] for c in cases]
    modal = {
        "field": max(set(fields), key=fields.count),
        "checkboxes": max({c.truth["checkboxes"] for c in cases},
                          key=[c.truth["checkboxes"] for c in cases].count),
        "mentions": sum(1 for c in cases if c.truth["mentions"]) * 2 >= len(cases),
    }
    hits = sum(1 for c in cases for k, v in c.truth.items() if modal[k] == v)
    return hits, len(cases) * 3


def distinct_truth_fraction(cases: list["Case"]) -> float:
    if not cases:
        return 0.0
    distinct = {tuple(sorted(c.truth.items())) for c in cases}
    return len(distinct) / len(cases)


def _plant(text: str, marker: str, index: int) -> str:
    """Plant the probe token in every Nth case, so `mentions` has two answers."""
    if index % MARKER_PLANT_EVERY:
        return text
    return f"{text}\n\n<!-- {marker} -->\n"


def _case(path: Path, sliced: str, width: int, marker: str, index: int) -> Case:
    """One case, with `actual_len` measured on the SLICE.

    Not on the planted text. `_plant` appends ~33 characters that came from this
    script rather than from the document, and counting them meant a slice one
    character short of the width reported `filled` - the exact signal `--dry-run`
    reads to fail a degenerate width. Found 2026-08-23.
    """
    text = _plant(sliced, marker, index)
    return Case(path, text, width, len(sliced), _truth(text, marker))


def build_cases(width: int, marker: str, doc_count: int = DOC_COUNT) -> list[Case]:
    cases: list[Case] = []
    for path in _candidate_docs(min_len=width, want=doc_count):
        try:
            sliced = path.read_text(encoding="utf-8", errors="ignore")[:width]
        except OSError:
            continue
        cases.append(_case(path, sliced, width, marker, len(cases)))
    if len(cases) < doc_count:
        # The longest available, BY LENGTH. This comment said "the longest
        # available" while the loop took `_candidate_docs`'s output in path
        # order, which `sorted(root.glob(...))` makes lexicographic; `min_len=0`
        # switches off both size filters, so the fallback filled with whatever
        # sorted first. A slice could then be failed as DEGENERATE while the
        # corpus held documents long enough to measure it — the degenerate-width
        # verdict this file exists to produce, produced wrongly.
        #
        # The pool is still capped at `doc_count * 4` candidates: this sorts
        # what the fallback already looked at, it does not widen the walk.
        fallback = _candidate_docs(min_len=0, want=doc_count * 4)
        fallback.sort(key=_doc_length, reverse=True)
        for path in fallback:
            if len(cases) >= doc_count:
                break
            if any(c.path == path for c in cases):
                continue
            try:
                sliced = path.read_text(encoding="utf-8", errors="ignore")[:width]
            except OSError:
                # The primary loop above already guards this; the fallback did
                # not, so a file deleted between `_candidate_docs` and the read
                # crashed the whole run.
                continue
            cases.append(_case(path, sliced, width, marker, len(cases)))
    return cases[:doc_count]


# ============================================================
# Transports
# ============================================================

def _post(url: str, payload: dict, headers: dict, timeout: int = 300) -> dict:
    # Assert the destination rather than suppressing the warning about it: this
    # payload is real workspace text. ANTHROPIC is checked FIRST and
    # short-circuits, so a cloud call never resolves the ollama host, which is a
    # pin and raises when the machine serving it is off.
    if url != ANTHROPIC_URL and url != ollama_url():
        raise ValueError(f"refusing an unregistered destination: {url!r}")
    request = urllib.request.Request(  # noqa: S310 - destination asserted above
        url, data=json.dumps(payload).encode(),
        headers={"User-Agent": user_agent(), **headers}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode())


def _require_text(value: object, where: str) -> str:
    """The string at `where`, or a ValueError naming what arrived instead."""
    if not isinstance(value, str):
        raise ValueError(f"response {where} was {type(value).__name__}, not text")
    return value


def call_model(runner: Runner, prompt: str) -> str:
    """One sub-call. Raises on transport failure so the caller can name the cause.

    Every malformed response is turned into a `ValueError` HERE rather than
    left to fault at the subscript. `TRANSPORT_FAILURES` carries `KeyError`,
    which covers a MISSING key and nothing else: `{"choices": []}` is a
    well-formed 200 with the key present, so `data["choices"][0]` raised
    `IndexError` - a sibling of `KeyError` under `LookupError`, outside the
    tuple. It escaped `score_accuracy`'s handler, killed the run with a
    traceback and exit 1 (a code the module docstring does not define), and
    threw away every measurement collected so far. The Anthropic path had the
    same hole one shape over: `block.get(...)` on a non-object block raised
    `AttributeError`, also outside the tuple. Both are now `ValueError`, which
    the tuple already catches, and the message says which half was wrong.
    """
    if runner.transport == "ollama":
        data = _post(ollama_url(), {
            "model": runner.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {"temperature": 0, "num_predict": 300},
        }, {"Content-Type": "application/json"})
        message = data.get("message")
        if not isinstance(message, dict):
            raise ValueError(
                f"ollama response carried no message object, got "
                f"{type(message).__name__}")
        return _require_text(message.get("content"), "message.content")

    if runner.transport == "proxy":
        # The shared transport owns auth, retry and error classification; its
        # failures arrive as RuntimeError, which TRANSPORT_FAILURES carries.
        return _require_text(
            proxy_transport.call_model(runner.model, prompt, temperature=0,
                                       max_tokens=400),
            "proxy answer")

    if runner.transport == "anthropic":
        key = load_api_key("ANTHROPIC_API_KEY", required=True)
        data = _post(ANTHROPIC_URL, {
            # Resolved from the family at call time, not pinned in the source.
            "model": latest(runner.model),
            "max_tokens": 400,
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }, {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        })
        blocks = data.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("anthropic response carried no content blocks")
        if any(not isinstance(block, dict) for block in blocks):
            raise ValueError(
                "anthropic response carried a non-object content block")
        return "".join(_require_text(block.get("text", ""), "content[].text")
                       for block in blocks)

    raise ValueError(f"unknown transport {runner.transport!r}")


def parse_answer(raw: str) -> dict | None:
    """Extract the JSON object, tolerating a markdown fence. None when unparseable."""
    text = raw.strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) > 1:
            text = parts[1].removeprefix("json").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _describe_failure(exc: BaseException) -> str:
    """Say WHY a call failed, not just that it did.

    The /tmp drafts printed the exception type alone, which made "the model is not
    reachable" indistinguishable from "the model returned something unexpected" --
    two failures with opposite responses.
    """
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read().decode(errors="replace")[:200]
        except Exception:  # noqa: BLE001 - diagnostic only; the real error is exc
            body = "<body unreadable>"
        return f"HTTP {exc.code} {exc.reason}: {body}"
    if isinstance(exc, urllib.error.URLError):
        return f"unreachable: {exc.reason}"
    if isinstance(exc, KeyError):
        return f"response shape unexpected, missing key {exc}"
    return f"{type(exc).__name__}: {exc}"


# ============================================================
# Measurement
# ============================================================

# Everything a model call can fail with. Named once because `score_speed`
# had three call sites and only two of them were guarded.
#
# The tuple stays closed by construction rather than by enumeration: a
# malformed response never reaches a subscript, because `call_model` checks the
# shape and raises `ValueError`. Widening this tuple with `IndexError` and
# `AttributeError` instead would have fixed the two shapes then known and left
# the next one to escape - the comment above claiming completeness is only true
# while nothing indexes a response outside `call_model`.
TRANSPORT_FAILURES = (urllib.error.URLError, urllib.error.HTTPError, KeyError,
                      TimeoutError, OSError, ValueError, RuntimeError)


def score_accuracy(runner: Runner, cases: list[Case], marker: str) -> dict | None:
    prompt_head = TASK_PROMPT.format(field_key=FIELD_KEY, section=SECTION, marker=marker)
    prompts = [prompt_head + case.text for case in cases]
    started = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=PARALLELISM) as pool:
            raws = list(pool.map(lambda p: call_model(runner, p), prompts))
    except TRANSPORT_FAILURES as exc:
        print(f"  {runner.label:<34} {RED}skipped{RESET} {GRAY}{_describe_failure(exc)}{RESET}")
        return None
    wall = time.perf_counter() - started

    hits = {"field": 0, "checkboxes": 0, "mentions": 0}
    parsed_ok = 0
    # strict: `raws` is `pool.map` over prompts built one-per-case, so a length
    # mismatch would mean a silently dropped answer scored against the wrong case.
    for case, raw in zip(cases, raws, strict=True):
        answer = parse_answer(raw)
        if answer is None:
            continue
        parsed_ok += 1
        for key in hits:
            if answer.get(key) == case.truth[key]:
                hits[key] += 1
    total = sum(hits.values())
    maximum = len(cases) * 3
    return {
        "runner": runner.label, "model": runner.model,
        "width": cases[0].width if cases else 0,
        "n": len(cases), "hits": hits, "total": total, "max": maximum,
        "parsed_ok": parsed_ok, "wall_s": round(wall, 2),
    }


def _endpoint(runner: Runner) -> str:
    """Where this runner's calls went, for the speed report to record.

    `ollama_url()` is resolved only on the ollama branch, because it probes and
    every other branch answers from a module constant.
    """
    if runner.transport == "ollama":
        return ollama_url()
    if runner.transport == "anthropic":
        return ANTHROPIC_URL
    return PROXY_URL


def score_speed(runner: Runner, cases: list[Case], marker: str) -> dict | None:
    prompt_head = TASK_PROMPT.format(field_key=FIELD_KEY, section=SECTION, marker=marker)
    prompts = [prompt_head + case.text for case in cases]
    if not prompts:
        # `prompts[0]` below used to raise IndexError on an empty corpus, with
        # nothing catching it -- where the module docstring promises exit 2 for
        # "no documents", and `--dry-run` already refuses the same condition.
        print(f"  {runner.label:<34} {RED}skipped{RESET} "
              f"{GRAY}no documents to measure{RESET}")
        return None
    started = time.perf_counter()
    try:
        call_model(runner, prompts[0])
    except TRANSPORT_FAILURES as exc:
        print(f"  {runner.label:<34} {RED}skipped{RESET} {GRAY}{_describe_failure(exc)}{RESET}")
        return None
    cold = time.perf_counter() - started

    latencies = []
    for prompt in prompts[:SPEED_SAMPLE]:
        mark = time.perf_counter()
        try:
            call_model(runner, prompt)
        except TRANSPORT_FAILURES as exc:
            print(f"  {runner.label:<34} {RED}failed during the run{RESET} {GRAY}{_describe_failure(exc)}{RESET}")
            return None
        latencies.append(time.perf_counter() - mark)

    started = time.perf_counter()
    batch = prompts[:PARALLELISM]
    # Guarded like the warmup and the serial loop. This one sat outside any
    # try, so a failure that only shows up under parallel load -- a 429, a
    # connection reset -- escaped as a traceback and threw away every result
    # collected so far.
    try:
        with ThreadPoolExecutor(max_workers=PARALLELISM) as pool:
            list(pool.map(lambda p: call_model(runner, p), batch))
    except TRANSPORT_FAILURES as exc:
        print(f"  {runner.label:<34} {RED}failed during the parallel run{RESET} "
              f"{GRAY}{_describe_failure(exc)}{RESET}")
        return None
    parallel_wall = time.perf_counter() - started
    # Divide by what was actually submitted. Dividing by PARALLELISM while
    # submitting fewer understated per-call time by up to 8x on a small --docs run.
    per_call = parallel_wall / max(1, len(batch))

    return {
        "runner": runner.label, "model": runner.model,
        # A timing with no host on it is not comparable to any other timing;
        # see `ollama_url`.
        "endpoint": _endpoint(runner),
        "cold_s": round(cold, 2),
        "median_s": round(statistics.median(latencies), 2),
        "parallel_wall_s": round(parallel_wall, 2),
        "per_call_parallel_s": round(per_call, 3),
        "projected_200_s": round(per_call * 200, 1),
    }


# ============================================================
# Dry run -- the acceptance surface for this step
# ============================================================

def dry_run(marker: str, doc_count: int) -> int:
    RUNNERS = runners()
    enabled = [r for r in RUNNERS if r.enabled]
    print(f"{BOLD}Run plan{RESET} {GRAY}(no network calls){RESET}\n")
    print(f"{BOLD}Models{RESET}")
    for runner in RUNNERS:
        flag = f"{GREEN}enabled{RESET}" if runner.enabled else f"{GRAY}disabled{RESET}"
        print(f"  {runner.label:<34} {flag}  {GRAY}{runner.reason}{RESET}")
    if len(enabled) != 1:
        print(f"\n{YELLOW}Models enabled: {len(enabled)}.{RESET} "
              f"The CEO decision of 2026-08-13 allows exactly one.")

    print(f"\n{BOLD}Slices{RESET}")
    degenerate = []
    total_calls = 0
    for width in SLICE_WIDTHS:
        cases = build_cases(width, marker, doc_count)
        if not cases:
            print(f"  {width:>6}  {RED}no documents{RESET}")
            degenerate.append(width)
            continue
        filled = sum(1 for c in cases if c.filled)
        lengths = [c.actual_len for c in cases]
        fraction = filled / len(cases)
        distinct = distinct_truth_fraction(cases)
        floor_hits, floor_max = constant_baseline(cases)
        ok = fraction >= MIN_FILLED_FRACTION and distinct >= MIN_DISTINCT_TRUTH_FRACTION
        mark = f"{GREEN}fit{RESET}" if ok else f"{RED}DEGENERATE{RESET}"
        if not ok:
            degenerate.append(width)
        print(f"  {width:>6}  {mark}  documents {len(cases):>2}, "
              f"filled to width {filled}/{len(cases)} ({fraction:.0%}), "
              f"actual length median {int(statistics.median(lengths))}, "
              f"min {min(lengths)}, max {max(lengths)}")
        total_calls += len(cases)

    print(f"\n{BOLD}Total{RESET} accuracy calls: {total_calls * len(enabled)} "
          f"({total_calls} cases x {len(enabled)} model)")
    print(f"{GRAY}Substring marker: {marker!r} "
          f"(planted in every second case, so the mentions truth is split roughly in half){RESET}")

    if degenerate:
        print(f"\n{RED}Degenerate slices: {degenerate}.{RESET} "
              f"A cell that cannot be cited as a measurement.")
        return 2
    print(f"\n{GREEN}All slices are non-empty. Ready to run.{RESET}")
    return 0


# ============================================================
# Entry point
# ============================================================

def _refuse_if_sensitive() -> None:
    """Refuse the run unless SENSITIVE_MODE has been explicitly cleared.

    The guard is `is_sensitive()`, which is fail-closed: unset, empty and
    unrecognised all resolve sensitive. That is the right default HERE - unlike
    the judge gate in `bias-mitigation.md`, which must ask
    `sensitivity_is_declared()` - because this payload is real workspace text
    leaving for a third party, and a caller may treat the unset default as the
    machine's default only when it can prove its payload carries nothing
    private. This one cannot.

    What the guard cannot establish is WHY it fired, so the message names which
    of the two it is rather than asserting a declaration nobody made
    (`.claude/rules/scope-claims.md`). There is no local model in the enabled
    set to degrade to, so a silent skip would look like a completed run that
    measured nothing.
    """
    if not is_sensitive():
        return
    if sensitivity_is_declared():
        cause = "the session is declared sensitive (SENSITIVE_MODE is set explicitly)"
    else:
        cause = ("SENSITIVE_MODE is not cleared: this is the machine default, not "
                 "an operator declaration; clear it deliberately "
                 "(SENSITIVE_MODE=off) to allow the upload")
    print(f"{RED}Run cancelled:{RESET} {cause}. Every call sends the text "
          f"of working documents to a third party, and there is no local model in the "
          f"enabled set, so there is nothing to degrade to.", file=sys.stderr)
    sys.exit(2)


def bench_dir() -> Path:
    """The benchmark's own directory, the same `census-bench` name census-bench.py writes to."""
    return data_path('census-bench')


def _write_report(payload: dict) -> Path:
    today = datetime.now(get_default_tz()).date().isoformat()
    out_dir = bench_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{today}_bench_census-submodel.json"
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Speed and accuracy of the /census sub-model, on real slices.",
    )
    parser.add_argument("mode", choices=("speed", "accuracy", "all"))
    parser.add_argument("--dry-run", action="store_true",
                        help="print the run plan and exit; makes no network call")
    parser.add_argument("--marker", default=DEFAULT_MARKER,
                        help="substring probe for the third task, planted into one case "
                             f"in every {MARKER_PLANT_EVERY} (default: {DEFAULT_MARKER!r})")
    parser.add_argument("--docs", type=int, default=DOC_COUNT,
                        help=f"documents per slice width (default {DOC_COUNT})")
    args = parser.parse_args()

    if args.dry_run:
        return dry_run(args.marker, args.docs)

    _refuse_if_sensitive()
    enabled = [r for r in runners() if r.enabled]
    if not enabled:
        print(f"{RED}No model is enabled.{RESET}", file=sys.stderr)
        return 2
    # Every call ships working documents, and the ids come from a data file
    # paired to slots by position: a reordered or shortened list could put any
    # id into an enabled slot. So every enabled proxy id must be on the named
    # trust list (M009.1) before the first send, and the run is refused if not.
    for r in enabled:
        if r.transport != "proxy":
            continue
        try:
            remote_models.assert_trusted(r.model, route="proxy")
        except remote_models.UntrustedModel as exc:
            print(f"{RED}Run cancelled:{RESET} {exc.reason}", file=sys.stderr)
            return 2

    report: dict = {
        "generated": datetime.now(get_default_tz()).isoformat(),
        "runners_enabled": [r.model for r in enabled],
        "docs_per_width": args.docs,
        "marker": args.marker,
        "speed": [],
        "accuracy": [],
        "note": (
            "the two runners ruled out on 2026-08-13 at 18 checks per cell are "
            "NOT re-confirmed here; they remain disabled in RUNNER_SLOTS with "
            "their reasons."
        ),
    }
    reached = 0
    empty_widths: list[int] = []

    if args.mode in ("speed", "all"):
        speed_width = SLICE_WIDTHS[0]
        cases = build_cases(speed_width, args.marker, args.docs)
        # The header used to print "slice 4k" unconditionally while the slices
        # could be far shorter on a corpus of short documents -- the same
        # degenerate-width hole the accuracy path already measures, unmeasured
        # here. Now it says what it actually sliced.
        speed_filled = sum(1 for c in cases if c.filled)
        speed_degenerate = (not cases
                            or speed_filled / len(cases) < MIN_FILLED_FRACTION)
        speed_tag = f" {RED}[DEGENERATE]{RESET}" if speed_degenerate else ""
        print(f"\n{BOLD}Speed{RESET} {GRAY}(slice {speed_width}){RESET}{speed_tag} "
              f"{GRAY}filled {speed_filled}/{len(cases)}{RESET}")
        if not cases:
            # The same condition the accuracy path below records, recorded the
            # same way. Without this, `score_speed` refused every runner on its
            # own empty-prompts guard WITHOUT making a single network call,
            # `reached` stayed 0, and the run exited 3 — "every enabled runner
            # was unreachable". Nothing was unreachable; nothing was attempted.
            # The docstring assigns "no documents" to exit 2, and `score_speed`'s
            # own comment says so, but only the accuracy path delivered it.
            # Automation reading exit 3 goes and looks at the proxy.
            print(f"  {RED}no documents for this slice; no measurement was "
                  f"taken{RESET}", file=sys.stderr)
            empty_widths.append(speed_width)
        for runner in enabled if cases else ():
            result = score_speed(runner, cases, args.marker)
            if result:
                reached += 1
                result["width"] = speed_width
                result["filled"] = speed_filled
                result["n"] = len(cases)
                result["degenerate"] = speed_degenerate
                report["speed"].append(result)
                print(f"  {runner.label:<34} median {result['median_s']:>6.2f}s | "
                      f"per call at {PARALLELISM} parallel {result['per_call_parallel_s']:>5.2f}s | "
                      f"200 calls ~{result['projected_200_s'] / 60:.1f} min")

    if args.mode in ("accuracy", "all"):
        for width in SLICE_WIDTHS:
            cases = build_cases(width, args.marker, args.docs)
            filled = sum(1 for c in cases if c.filled)
            distinct = distinct_truth_fraction(cases)
            floor_hits, floor_max = constant_baseline(cases)
            degenerate = (not cases
                          or filled / len(cases) < MIN_FILLED_FRACTION
                          or distinct < MIN_DISTINCT_TRUTH_FRACTION)
            tag = f" {RED}[DEGENERATE]{RESET}" if degenerate else ""
            print(f"\n{BOLD}Accuracy{RESET} {CYAN}slice {width}{RESET}{tag} "
                  f"{GRAY}filled {filled}/{len(cases)}, "
                  f"distinct truths {distinct:.0%}, "
                  f"constant-answer floor {floor_hits}/{floor_max}{RESET}")
            if not cases:
                # `score_accuracy` on `[]` returns a truthy dict with n=0 and
                # max=0, `reached` increments, a report is written and the run
                # exits 0 -- a completed benchmark that measured nothing, which
                # is exactly the silent success this file exists to prevent.
                # `--dry-run` already refuses this with exit 2.
                print(f"  {RED}no documents for this slice; no measurement was "
                      f"taken{RESET}", file=sys.stderr)
                empty_widths.append(width)
                continue
            for runner in enabled:
                result = score_accuracy(runner, cases, args.marker)
                if result:
                    reached += 1
                    result["degenerate"] = degenerate
                    result["filled"] = filled
                    result["distinct_truth_fraction"] = round(distinct, 3)
                    result["constant_baseline"] = [floor_hits, floor_max]
                    report["accuracy"].append(result)
                    hits = result["hits"]
                    print(f"  {runner.label:<34} field {hits['field']}/{result['n']}  "
                          f"count {hits['checkboxes']}/{result['n']}  "
                          f"search {hits['mentions']}/{result['n']}  "
                          f"= {result['total']}/{result['max']}  "
                          f"JSON {result['parsed_ok']}/{result['n']}  "
                          f"{result['wall_s']:.1f}s")

    measured = report["accuracy"] or report["speed"]
    if empty_widths:
        # The exit stays 2: a partial run is a setup error, not a result, and
        # the neighbouring comment is right that a benchmark which measured
        # nothing must not read as a success. What was wrong is throwing the
        # cells that DID run away with it. Those cost real model calls, and the
        # return sat above `_write_report`, so a partial accuracy run left no
        # artefact at all. Write what was measured, then refuse.
        if measured:
            path = _write_report(report)
            print(f"{YELLOW}Partial report saved:{RESET} {path}", file=sys.stderr)
        print(f"{RED}No documents for slice(s) {empty_widths}; this is a setup "
              f"error, not a result.{RESET}", file=sys.stderr)
        return 2

    if reached == 0:
        print(f"{RED}No enabled model answered.{RESET}", file=sys.stderr)
        return 3

    path = _write_report(report)
    print(f"\n{GREEN}Report:{RESET} {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
