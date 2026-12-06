#!/usr/bin/env python3
"""Deliver a task brief from HELM into a YARD, marked as machine-to-machine.

Usage:

    python scripts/herdr-brief.py w37:p1 "$(cat brief.md)" --issue HOS-30
    python scripts/herdr-brief.py w37:p1 "$(cat brief.md)" --no-issue "<why>"
    python scripts/herdr-brief.py w37:p1 "$(cat brief.md)" --check
    python scripts/herdr-brief.py w37:p1 "$(cat brief.md)" --issue HOS-30 --no-goldfish "<why>"

The only sanctioned way HELM sends a brief to a YARD. It prepends the release
gate's `_BRIEF_MARKER` line and delegates to `herdr_agent.send_text`, which runs
`herdr agent prompt <PANE> <TEXT>` for a Herdr TUI pane (`w37:p1`) and
`hc send <TERMINAL> <TEXT>` for a herdr-core terminal (`t4`).
HELM ONLY: `require_main_clone` refuses elsewhere, except for `--help` and
`--check`, which validate the text without contacting herdr or the tracker.

Why each check exists, in brief (the measurements behind each are in the git
history of this file):

* The marker: a prompt injected by another session is recorded exactly like
  one the operator typed (MEASURED 2026-09-05), so the sender marks it and the
  release gate refuses any release a marked prompt would authorise. It does NOT
  make an unmarked prompt the operator's; a bare `herdr agent prompt` is the
  hole, and no check covers it.
* Delivery is verified, never trusted: herdr answers with the pane it was
  GIVEN, and on 2026-09-05 and 2026-09-06 a brief landed in another yard. So
  the pre-flight refuses a pane with no live `claude` process in its checkout,
  and after sending the brief's unique id is looked for in the addressed
  transcript, naming where it landed if not there.
* `--issue` / `--no-issue` is required: dispatching a brief IS the allocation
  (`.claude/rules/lific.md`), so each issue must already read `active`. This
  script checks and never sets the status, so nothing is attributed to the
  operator that he did not do.
* `Tests:` line (rule M050, Phase 5 of `.claude/rules/development-standards.md`):
  exactly one of `Tests: none (Fix-Note)`, `Tests: failure A|B, <file>` or
  `Tests: exception HOS-N, <file>`; with `none`, a text that still asks for a
  test is refused. The exception form passes only when that exact (issue, file)
  pair is listed in `config/test-exceptions.yaml`, where only the operator adds
  an entry, and, when sending, the issue is one the brief allocates. No bypass
  flag.
* `Files:` line (HOS-434): exactly one, comma-separated paths or globs from
  the repository root, none empty; else exit 8, `--check` included. Before a
  send, `overlap_refusal` compares them with the `Files:` of each other live
  yard's newest archived brief (literal prefixes, conservative) and with
  `HOT_SPOTS`, and refuses with exit 9 listing every hit, unless
  `--overlap-ok "<reason>"` (an empty reason: exit 10), which is printed and
  archived as `Overlap-OK:`. Recorded collisions: HOS-185, rule M033.
* `Master instruction:` line: warned on stderr when missing, never refused
  (a convention since 2026-10-12, not a gate).
* `/goldfish ready` review (HOS-267): a brief is refused unless a report under
  the registry name `scrutiny-sheets` carries `Brief-SHA256: <hex>` for this
  exact text, stripped. `--check` prints that line. The one escape is
  `--no-goldfish "<why>"`, printed and archived with the brief. MEASURED
  2026-10-28: a brief went out with `--check` green and no cold read, and the
  late review found 12 gaps, one an authorisation bypass.

* Task dossier (HOS-256): with `--issue`, the delivered text carries a
  `Task: HOS-N` line under the marker, so the yard's `dossier-bind.py` binds
  the issue from the first turn; once delivery is verified, the brief is saved
  under the registry name `brief-archive` with the same header and one
  `[dossier]` record of event `brief` goes to each issue.

The send itself lives in `scripts/utils/herdr_agent.py` as `send_text`, beside
the allowlisted `submit_command` the hooks use; the text checks, the HELM guard
and the delivery check stay here.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils import checkpoint_paths as CP  # noqa: E402
from scripts.utils import dossier  # noqa: E402
from scripts.utils import herdr_agent as HA  # noqa: E402
from scripts.utils.checkpoint_paths import transcript_dir  # noqa: E402
from scripts.utils.data_path import data_path  # noqa: E402
from scripts.utils.clone_guard import require_main_clone, worktree_roots  # noqa: E402
from scripts.utils.colors import CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils.proc_cwd import processes_in  # noqa: E402

# The budget for one `lific issue get`. The Herdr calls use the timeouts of
# `scripts/utils/herdr_agent.py`.
PROMPT_TIMEOUT = 10

# How long the delivered text may take to reach the receiving session's
# transcript. MEASURED 2026-09-06 on the misdelivered brief: enqueue at
# 21:30:09, the user record at 21:30:15, so six seconds from send to a record on
# disk. Twenty-five gives that four times over; a brief that has not landed by
# then has not landed.
DELIVERY_TIMEOUT = 25
DELIVERY_POLL = 1.0

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / ".claude" / "hooks" / "_dispatch.py"
EXCEPTIONS_PATH = ROOT / "config" / "test-exceptions.yaml"

BRIEF_ID_PREFIX = "X-HEADING-BRIEF-ID: "


def brief_marker() -> str:
    """The marker literal, read from the wall that acts on it.

    Loaded from `.claude/hooks/_dispatch.py` rather than spelled again here. A
    security literal written twice is one edit away from being written once:
    this repository's dominant defect shape is a fix that landed in one of N
    copies. The hook is not an importable package (`.claude` is not a Python
    path component), so it is loaded by file path, exactly as the test suite
    loads it. Import cost measured 2026-09-06: 24 ms.
    """
    spec = importlib.util.spec_from_file_location("heading_release_gate", GATE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the release gate from {GATE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._BRIEF_MARKER


def compose(marker: str, text: str, issues: list[str] | None = None) -> str:
    """The marker on its own first line, the `Task:` line (`Task: none` too), then the brief verbatim.

    Always the header: without it a `Task:` line in the brief's own body would
    be the one dossier-bind reads.
    """
    return f"{marker}\n\n{dossier.task_header(issues or [])}\n\n{text}"


def archive_brief(payload: str, issues: list[str], checkout: Path, pane: str,
                  review: str = "unknown", *, overlap_ok: str | None = None) -> None:
    """Save the delivered brief under `brief-archive` and post its `[dossier]` record. Never raises.

    After delivery is verified, so the file records a brief that arrived. A
    failure here costs the archive copy, never the brief itself.
    """
    try:
        proc = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
            ["git", "-C", str(checkout), "branch", "--show-current"],
            capture_output=True, text=True, timeout=10)
        branch = proc.stdout.strip() or "unknown"
        yard = checkout.name
        stamp = CP.local_now().strftime("%Y-%m-%d-%H%M%S")
        directory = data_path("brief-archive")
        directory.mkdir(parents=True, exist_ok=True)
        name = f"{stamp}_brief_{CP.safe_slug(yard, 48)}_{'-'.join(issues) or 'none'}.md"
        path = directory / name
        body = (f"# Brief: {yard}\n\n"
                f"Sent: {CP.utc_now().isoformat()}\n"
                f"Session: {CP.session_id()}\n"
                f"Pane: {pane}\n"
                f"Branch: {branch}\n"
                f"Goldfish: {review}\n"
                + (f"Overlap-OK: {overlap_ok}\n" if overlap_ok is not None else "")
                + f"{dossier.task_header(issues)}\n\n"
                f"## The brief as delivered\n\n{payload}")
        CP.write_text_atomic(path, body)
        print(f"{GREEN}Brief saved: {path}{RESET}")
        record = dossier.post(issues, "brief", yard, CP.session_id(),
                              [f"Yard: {yard}", f"Branch: {branch}"], dossier.rel(path))
        if issues:
            print(f"{GRAY}dossier: posted {len(record['posted'])}, "
                  f"queued {len(record['queued'])}{RESET}")
    except Exception as exc:  # noqa: BLE001 - the brief is delivered; the copy is secondary
        print(f"{YELLOW}herdr-brief: the brief was delivered but not archived "
              f"({type(exc).__name__}: {exc}){RESET}", file=sys.stderr)


def check_marker(marker: str, text: str) -> int:
    """Refuse a text that already carries the marker. 0 when it does not."""
    already = text.count(marker)
    if not already:
        return 0
    print(
        f"{RED}herdr-brief: REFUSED. The text already carries the marker "
        f"{already} time(s), so the brief this would send would carry it "
        f"{already + 1}.{RESET}\n"
        f"  A brief is marked once, here, at the moment it is sent. A text "
        f"that arrives already carrying the marker has been through this "
        f"path before or was hand-assembled, and either way what would go "
        f"out is not what its author wrote.\n"
        f"  Remove the marker line from the text and run this again.",
        file=sys.stderr)
    return 2


# ============================================================
# The Tests: line (M050, development-standards.md Phase 5)
# ============================================================

TESTS_LINE = re.compile(r"^[ \t]*Tests:(.*)$", re.MULTILINE)
TESTS_NONE = re.compile(r"none \(Fix-Note\)")
TESTS_FAILURE = re.compile(r"failure (A|B), (\S.*)")
TESTS_EXCEPTION = re.compile(r"exception (HOS-\d+), (\S.*)")

#: What a brief saying `Tests: none` must not ask for. The one place the list
#: lives; keep it small. Word boundaries, because a bare "red on" is inside
#: "centered on" and "stored on". Bare "harness" is deliberately absent: briefs
#: say "the harness" for Claude Code itself, so only the test-shaped compounds
#: are listed.
TEST_REQUEST_PHRASES = (
    re.compile(r"\btests?[- ]first\b", re.IGNORECASE),
    re.compile(r"\b(?:write|add) (?:a |the )?(?:regression )?tests?\b",
               re.IGNORECASE),
    re.compile(r"\bin tests/", re.IGNORECASE),
    re.compile(r"\bred on\b", re.IGNORECASE),
    re.compile(r"\b(?:test|scratch|mutation) harness\b", re.IGNORECASE),
)

TESTS_HELP = (
    "  Every brief carries exactly one line, at a line start, of one of:\n"
    "      Tests: none (Fix-Note)\n"
    "      Tests: failure A, <file that holds the guarantee>\n"
    "      Tests: failure B, <file that holds the guarantee>\n"
    "      Tests: exception HOS-N, <file listed for HOS-N in "
    "config/test-exceptions.yaml>\n"
    "  A test is written only for failure A (a private byte reaches the "
    "public engine) or failure B (the repositories merge, or a yard acts on "
    "something live); every other fix ships with a `Fix-Note:` line. The "
    "one other test is one the operator named, listed in "
    "config/test-exceptions.yaml, where only the operator adds an entry. Rule "
    "M050, and Phase 5 of `.claude/rules/development-standards.md`.")


def load_exceptions(path: Path) -> set[tuple[str, str]] | None:
    """The (issue, file) pairs `config/test-exceptions.yaml` lists, or None.

    None, which refuses every exception, for a missing file, a parse error or
    any shape other than a mapping whose `exceptions` value is a list of
    mappings each holding a string `issue` and a string `file`: fail closed.
    Whether the named test file exists does not matter here.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # ValueError and TypeError too: PyYAML raises a bare ValueError while
    # building an impossible date such as `decided: 2026-13-23`.
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, TypeError) as exc:
        print(f"{RED}herdr-brief: cannot read {path}: {exc}{RESET}",
              file=sys.stderr)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        return None
    pairs = set()
    for entry in data["exceptions"]:
        if not (isinstance(entry, dict) and isinstance(entry.get("issue"), str)
                and isinstance(entry.get("file"), str)):
            return None
        pairs.add((entry["issue"], entry["file"]))
    return pairs


def check_tests_line(text: str, issues: list[str] | None = None,
                     exceptions_path: Path = EXCEPTIONS_PATH) -> int:
    """Refuse a brief whose `Tests:` line is missing, malformed, or contradicted.

    0 when the brief states one of the three accepted forms and, for `none`,
    asks for no test anywhere in its text; for `exception HOS-N, <file>`, when
    that exact pair is listed in `exceptions_path` and, unless `issues` is None
    (`--check`), HOS-N is one of `issues`. 7 otherwise, nothing sent.
    """
    lines = [m.group(1).strip() for m in TESTS_LINE.finditer(text)]
    if len(lines) != 1:
        found = "no `Tests:` line" if not lines else \
            f"{len(lines)} `Tests:` lines, so it says two things"
        print(f"{RED}herdr-brief: REFUSED. The brief has {found}. Nothing "
              f"was sent.{RESET}\n{TESTS_HELP}", file=sys.stderr)
        return 7
    value = lines[0]
    if TESTS_FAILURE.fullmatch(value):
        print(f"{GREEN}Tests: {value}{RESET}")
        return 0
    exception = TESTS_EXCEPTION.fullmatch(value)
    if exception:
        pair = (exception.group(1), exception.group(2).strip())
        listed = load_exceptions(exceptions_path)
        if listed is None:
            why = f"{exceptions_path} is missing or not in the expected shape"
        elif pair not in listed:
            why = (f"the pair ({pair[0]}, {pair[1]}) is not listed in "
                   f"config/test-exceptions.yaml")
        elif issues is not None and pair[0] not in issues:
            why = (f"{pair[0]} is not an issue this brief allocates "
                   f"(--issue {' '.join(issues) or 'none'})")
        else:
            print(f"{GREEN}Tests: {value}{RESET}")
            return 0
        print(f"{RED}herdr-brief: REFUSED. `Tests: {value}`: {why}. An entry "
              f"in config/test-exceptions.yaml is added only by the operator. "
              f"Nothing was sent.{RESET}\n{TESTS_HELP}", file=sys.stderr)
        return 7
    if not TESTS_NONE.fullmatch(value):
        print(f"{RED}herdr-brief: REFUSED. `Tests: {value}` is not one of the "
              f"three accepted forms. Nothing was sent.{RESET}\n{TESTS_HELP}",
              file=sys.stderr)
        return 7
    asks = []
    for phrase in TEST_REQUEST_PHRASES:
        for match in phrase.finditer(text):
            start = text.rfind("\n", 0, match.start()) + 1
            end = text.find("\n", match.end())
            asks.append((match.group(0),
                         text[start:end if end != -1 else None].strip()))
    if not asks:
        print(f"{GREEN}Tests: {value}{RESET}")
        return 0
    print(f"{RED}herdr-brief: REFUSED. The brief says `Tests: none (Fix-Note)` "
          f"and still asks for a test. Nothing was sent.{RESET}",
          file=sys.stderr)
    for phrase, line in asks:
        print(f"  \"{phrase}\" in: {line}", file=sys.stderr)
    print(f"  Reword the brief so it asks for no test, or, when the defect is "
          f"failure A or B, say so on the `Tests:` line. There is no bypass "
          f"flag.\n{TESTS_HELP}", file=sys.stderr)
    return 7


# ============================================================
# The Files: line and the overlap check (HOS-434)
# ============================================================

FILES_LINE = re.compile(r"^[ \t]*Files:(.*)$", re.MULTILINE)

FILES_HELP = (
    "  Every brief carries exactly one line, at a line start, naming the files "
    "its yard will change:\n"
    "      Files: scripts/x.py, tests/test_x.py, config/*.yaml\n"
    "  Comma-separated paths or globs relative to the repository root, none "
    "empty. Before a send, an entry overlapping another live yard's declared "
    "files or a shared hot spot is refused unless --overlap-ok \"<reason>\".")

#: Files every yard's merge can collide on. Matched exactly (fnmatch), never
#: by prefix; any entry whose basename is `conftest.py` is one too (rule M033).
#: `config/test-budget.json` is deliberately absent: two live yards declaring
#: it are caught yard to yard, which tells HELM to order their merges (HOS-185).
HOT_SPOTS = ("pyproject.toml", "uv.lock", "requirements*.txt",
             ".pre-commit-config.yaml", "config/engine-allowlist.yaml",
             ".claude/settings*.json")

GLOB_CHARS = "*?["


def files_entries(text: str) -> tuple[list[str] | None, str]:
    """The brief's `Files:` entries, or None and why not."""
    lines = [m.group(1) for m in FILES_LINE.finditer(text)]
    if len(lines) != 1:
        return None, ("no `Files:` line" if not lines else
                      f"{len(lines)} `Files:` lines, so it says two things")
    entries = [entry.strip() for entry in lines[0].split(",")]
    if any(not entry for entry in entries):
        return None, "an empty entry on its `Files:` line"
    return entries, ""


def check_files_line(text: str) -> int:
    """Refuse a brief whose `Files:` line is missing, duplicated or has an empty entry. 0 or 8."""
    entries, why = files_entries(text)
    if entries is None:
        print(f"{RED}herdr-brief: REFUSED. The brief has {why}. Nothing was "
              f"sent.{RESET}\n{FILES_HELP}", file=sys.stderr)
        return 8
    print(f"{GREEN}Files: {', '.join(entries)}{RESET}")
    return 0


def _literal_prefix(entry: str) -> str:
    cut = [entry.index(ch) for ch in GLOB_CHARS if ch in entry]
    return entry[:min(cut)] if cut else entry


def _entries_overlap(a: str, b: str) -> bool:
    """Conservative on purpose: one literal prefix is a string prefix of the other."""
    pa, pb = _literal_prefix(a), _literal_prefix(b)
    return pa.startswith(pb) or pb.startswith(pa)


def _hot_spot(entry: str) -> str | None:
    if Path(entry).name == "conftest.py":
        return "conftest.py"
    is_glob = any(ch in entry for ch in GLOB_CHARS)
    for spot in HOT_SPOTS:
        if fnmatch.fnmatchcase(entry, spot) or (is_glob and fnmatch.fnmatchcase(spot, entry)):
            return spot
    return None


def _git_branch(root: Path) -> str:
    proc = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ["git", "-C", str(root), "branch", "--show-current"],
        capture_output=True, text=True, timeout=10)
    return proc.stdout.strip()


def _archived_files(branch: str, archive_dir: Path) -> tuple[Path | None, list[str] | None]:
    """The newest archived brief for `branch` and its `Files:` entries (None: no line)."""
    newest = None
    for path in sorted(archive_dir.glob("*_brief_*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{YELLOW}herdr-brief: cannot read {path.name}: {exc}{RESET}",
                  file=sys.stderr)
            continue
        head, sep, body = text.partition("## The brief as delivered")
        if sep and re.search(rf"^Branch: {re.escape(branch)}$", head, re.MULTILINE):
            newest = (path, body)
    if newest is None:
        return None, None
    entries, _ = files_entries(newest[1])
    return newest[0], entries


def overlap_refusal(entries: list[str], target_branch: str, archive_dir: Path,
                    live_branches: list[str]) -> list[str]:
    """Every overlap with another live yard's declared files, and every hot spot hit.

    An empty list is no refusal. A live branch with no archived brief, or whose
    newest one has no `Files:` line, is skipped with a printed note.
    """
    findings: list[str] = []
    for entry in entries:
        spot = _hot_spot(entry)
        if spot:
            findings.append(f"`{entry}` is the shared hot spot `{spot}`")
    for branch in live_branches:
        if not branch or branch == target_branch:
            continue
        path, theirs = _archived_files(branch, archive_dir)
        if path is None:
            print(f"{GRAY}overlap: {branch} has no archived brief; skipped{RESET}")
            continue
        if theirs is None:
            print(f"{GRAY}overlap: {branch}'s newest brief ({path.name}) declares "
                  f"no `Files:`; skipped{RESET}")
            continue
        for ours in entries:
            for other in theirs:
                if _entries_overlap(ours, other):
                    findings.append(f"`{ours}` overlaps `{other}` declared by live "
                                    f"yard {branch}")
    return findings


def live_yard_branches() -> list[str]:
    """The branch of every live YARD; a detached one (empty answer) is dropped."""
    return [b for b in (_git_branch(root) for root in worktree_roots(ROOT)) if b]


MASTER_LINE = re.compile(r"^[ \t]*Master instruction:[ \t]*\S", re.MULTILINE)


def warn_master_line(text: str) -> None:
    """Warn, never refuse, when the brief names no master instruction."""
    if MASTER_LINE.search(text):
        return
    print(f"{YELLOW}herdr-brief: warning. The brief has no `Master "
          f"instruction:` line. Name the archived prompt it executes "
          f"(`python scripts/prompt-archive.py latest`), or write "
          f"`Master instruction: none, <why>`. The brief is not refused."
          f"{RESET}",
          file=sys.stderr)


GOLDFISH_LINE = "Brief-SHA256: "


def brief_fingerprint(text: str) -> str:
    """The line a `/goldfish ready` report carries for this brief text.

    Stripped first, because `"$(cat brief.md)"` drops trailing newlines and the
    same file read by the reviewer still has them.
    """
    digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
    return f"{GOLDFISH_LINE}{digest}"


def goldfish_report(text: str) -> Path | None:
    """The `/goldfish ready` report that names this exact text, or None."""
    line = brief_fingerprint(text)
    directory = data_path("scrutiny-sheets")
    for report in sorted(directory.glob("*goldfish-ready*.md"), reverse=True):
        if line in report.read_text(encoding="utf-8", errors="replace").splitlines():
            return report
    return None


def target_dir(checkout: Path, projects_root: Path | None) -> Path | None:
    """Where Claude Code keeps that checkout's transcripts.

    The slug rule is owned by `checkpoint_paths.transcript_dir` and is not
    copied here: a second copy of it was caught in this file on 2026-09-06, and
    no check looks for one now. `projects_root` relocates only the ROOT, for a
    fixture tree. None when the owner declines (off POSIX).
    """
    owned = transcript_dir(checkout)
    if owned is None:
        return None
    return (projects_root / owned.name) if projects_root else owned


def checkout_for_pane(pane: str, workspaces: list) -> Path | None:
    """The checkout `pane` works in; `herdr_agent.pane_checkout` decides, per Herdr version."""
    return HA.pane_checkout(pane, workspaces)


def agent_cwd(pane: str) -> Path | None:
    """The working directory of the agent in a TUI `pane`; `herdr_agent.agent_cwd`."""
    return HA.agent_cwd(pane)


def herdr_workspaces() -> list:
    """`herdr workspace list`, parsed, empty on any failure; `herdr_agent.workspaces`."""
    return HA.workspaces()


def transcripts(project_dir: Path) -> list[Path]:
    """The session transcripts under a project directory, newest last."""
    try:
        return sorted(project_dir.glob("*.jsonl"))
    except OSError:
        return []


def transcript_sizes(projects_root: Path) -> dict[Path, int]:
    """The byte size of every transcript under `projects_root`, taken before a send.

    For `carries(..., since=)`: a bare relayed word (`scripts/herdr-relay.py`)
    carries no unique id, and the same word already sits in older records of the
    same transcripts (MEASURED 2026-11-01: `"content":"commit"` in three yards'
    transcripts), so only the bytes written after the send can prove delivery.
    """
    sizes: dict[Path, int] = {}
    try:
        directories = [p for p in projects_root.iterdir() if p.is_dir()]
    except OSError:
        return sizes
    for directory in directories:
        for path in transcripts(directory):
            try:
                sizes[path] = path.stat().st_size
            except OSError:
                continue
    return sizes


def carries(paths: list[Path], token: str,
            since: dict[Path, int] | None = None) -> bool:
    """Whether any of those transcripts contains `token`.

    With `since`, only the bytes after each file's recorded size are read; a
    file absent from it is new and read whole.
    """
    needle = token.encode("utf-8")
    for path in paths:
        try:
            with path.open("rb") as handle:
                if since is not None:
                    handle.seek(since.get(path, 0))
                # The last len(needle)-1 bytes ride into the next read, so a
                # token split across two reads is still found (HOS-296 review).
                tail = b""
                while chunk := handle.read(1 << 20):
                    window = tail + chunk
                    if needle in window:
                        return True
                    tail = window[-(len(needle) - 1):] if len(needle) > 1 else b""
        except OSError:
            continue
    return False


def landed_elsewhere(projects_root: Path, token: str, target: Path,
                     since: dict[Path, int] | None = None) -> list[str]:
    """Every project directory OTHER than the target whose transcript has it.

    This is the half that turned a silent misdelivery into a named one: on
    2026-09-06 the brief was found in another yard, one with the
    operator's live work in it, while herdr had reported success for another.
    """
    found = []
    try:
        candidates = sorted(p for p in projects_root.iterdir() if p.is_dir())
    except OSError:
        return found
    for directory in candidates:
        if directory == target:
            continue
        if carries(transcripts(directory), token, since):
            found.append(directory.name)
    return found


def verify_delivery(target: Path, token: str, projects_root: Path,
                    timeout: float = DELIVERY_TIMEOUT,
                    since: dict[Path, int] | None = None,
                    session: str | None = None) -> int:
    """Poll the ADDRESSED session's own transcript for the brief's id.

    Returns 0 when the text arrived there. Non-zero otherwise, having said where
    it went if it can find out. `since` (from `transcript_sizes`, taken before
    the send) limits every search to what was written after it. `session`
    limits the target to that one session's `<session>.jsonl`: a token that is
    not unique (a bare relayed word) could otherwise be matched by another
    session sharing the checkout.
    """
    def own() -> list[Path]:
        # Re-listed on every poll when no session is named: the receiving
        # session may create its transcript after polling starts, and a file
        # first seen here is absent from `since`, so it is read from offset 0.
        return [target / f"{session}.jsonl"] if session else transcripts(target)

    deadline = time.monotonic() + timeout
    while True:
        if carries(own(), token, since):
            print(f"{GREEN}Delivery verified in {target.name}.{RESET}")
            return 0
        if time.monotonic() >= deadline:
            break
        time.sleep(DELIVERY_POLL)

    strays = landed_elsewhere(projects_root, token, target, since)
    if session and carries([p for p in transcripts(target) if p not in own()],
                           token, since):
        strays.insert(0, f"{target.name} (another session)")
    print(f"{RED}herdr-brief: DELIVERY NOT VERIFIED after {timeout:.0f}s.{RESET}",
          file=sys.stderr)
    print(f"  The brief does not appear in the transcript of the workspace it "
          f"was addressed to ({target.name}).", file=sys.stderr)
    if strays:
        print(f"{RED}  IT LANDED IN: {', '.join(strays)}{RESET}",
              file=sys.stderr)
        print("  That session is now holding a brief written for another tree. "
              "Say so to whoever owns it; do not send again until you know why.",
              file=sys.stderr)
    else:
        print("  It was not found in any other project directory either, so it "
              "may still be in flight, or it may never have been delivered.",
              file=sys.stderr)
    print("  herdr's own reply names the pane it was GIVEN, not the pane that "
          "received the text, so a success line above establishes nothing.",
          file=sys.stderr)
    return 4


LIFIC_BIN = "lific"

#: The one status that means "a yard has this". `.claude/rules/lific.md` § the
#: five statuses. Spelled once, here, and read by both the check and its message.
ALLOCATED = "active"


def issue_status(identifier: str) -> tuple[str | None, str]:
    """The current status of one Lific issue, and why if it cannot be read.

    A READ, and that is deliberate: see the module docstring. Returns
    `(None, reason)` when the tracker cannot answer, and the caller REFUSES on
    that rather than sending. Failing toward refusal is the right direction for
    a check whose whole job is to stop a brief going out unrecorded; a tracker
    that is down is not evidence that the issue is allocated.
    """
    if shutil.which(LIFIC_BIN) is None:
        return None, f"`{LIFIC_BIN}` is not on PATH"
    try:
        result = subprocess.run(  # nosec B603 - fixed argv, no shell
            [LIFIC_BIN, "issue", "get", identifier, "--json"],
            capture_output=True, text=True, timeout=PROMPT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"`{LIFIC_BIN} issue get` did not answer: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return None, (f"`{LIFIC_BIN} issue get {identifier}` exited "
                      f"{result.returncode}: {detail[0] if detail else 'no output'}")
    try:
        status = json.loads(result.stdout).get("status")
    except ValueError as exc:
        return None, f"the tracker's answer for {identifier} is not JSON: {exc}"
    if not isinstance(status, str):
        return None, f"the tracker's answer for {identifier} carries no status"
    return status, ""


def check_allocated(identifiers: list[str]) -> int:
    """Refuse unless every named issue is already allocated to a yard.

    Prints one line per issue either way, because a check that is silent when it
    passes is a check nobody can tell ran.
    """
    blocked: list[str] = []
    for identifier in identifiers:
        status, reason = issue_status(identifier)
        if status is None:
            print(f"{RED}  {identifier}: cannot be read ({reason}){RESET}",
                  file=sys.stderr)
            blocked.append(identifier)
            continue
        if status != ALLOCATED:
            print(f"{RED}  {identifier}: {status}{RESET}", file=sys.stderr)
            blocked.append(identifier)
            continue
        print(f"{GREEN}  {identifier}: {status}{RESET}")

    if not blocked:
        return 0

    print(
        f"{RED}herdr-brief: REFUSED. Nothing was sent.{RESET}\n"
        f"  Dispatching a brief IS the allocation, so the issue it allocates "
        f"has to read `{ALLOCATED}` before the brief leaves HELM. Otherwise the "
        f"board says a task is waiting to be triaged while a yard is already "
        f"working on it, which happened twice on 2026-09-20 and both times the "
        f"operator found it rather than the machine.\n"
        f"  Move each of these, then send again. From a HELM session, through "
        f"MCP and not the CLI, so the change is attributed to the agent and not "
        f"to the operator:\n"
        f"      mcp__lific__update_issue(identifier=\"{blocked[0]}\", "
        f"status=\"{ALLOCATED}\")\n"
        f"  If this brief genuinely allocates nothing, say so instead: "
        f"`--no-issue \"<why>\"`.",
        file=sys.stderr)
    return 6


def send(pane: str, payload: str) -> int:
    """Hand the composed brief to Herdr through `herdr_agent.send_text`. No retry."""
    try:
        result = HA.send_text(pane, payload)
    except HA.HerdrUnavailable as exc:
        print(f"{RED}herdr-brief: {exc}. Nothing is confirmed sent.{RESET}",
              file=sys.stderr)
        return 3
    if result:
        print(json.dumps(result))
    print(f"{GREEN}Sent to {pane}.{RESET}")
    return 0


#: The parent that already holds the pane's input lock names the pane here, so
#: its child send does not try to take the same lock (HOS-408).
LOCK_HELD_ENV = "HEADING_OS_INPUT_LOCK_HELD"
LOCK_WAIT_S = 30


def send_locked(pane: str, payload: str) -> int:
    """`send` under the pane's shared input lock (HOS-408); 6 when another typist kept it 30 s."""
    if os.environ.get(LOCK_HELD_ENV, "") == pane:
        return send(pane, payload)
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        with HA.input_lock(pane) as held:
            if held:
                return send(pane, payload)
        if time.monotonic() >= deadline:
            print(f"{RED}herdr-brief: another typist held {pane}'s input lock for "
                  f"{LOCK_WAIT_S}s. Nothing sent.{RESET}", file=sys.stderr)
            return 6
        time.sleep(1)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="herdr-brief.py",
        description="Send a marked machine-to-machine brief to a YARD pane.",
        epilog=("The marker makes the brief unable to authorise a commit or a "
                "push in the receiving session. It does NOT make an UNMARKED "
                "prompt trustworthy: no field in a transcript record tells the "
                "operator's typing apart from another session's."),
    )
    parser.add_argument("pane", help=("Herdr TUI pane id (e.g. w37:p1) or herdr-core "
                                      "terminal (e.g. t4)"))
    parser.add_argument("text", help="the brief, verbatim")
    parser.add_argument(
        "--issue", action="append", default=[], metavar="HOS-N",
        help=("the Lific issue this brief allocates to the yard. Repeatable. "
              "Each must already read `active`; this script checks and never "
              "sets, so the status stays attributed to whoever moved it."))
    parser.add_argument(
        "--no-issue", default=None, metavar="REASON",
        help=("send a brief that allocates no issue, stating why. The reason is "
              "printed with the brief. Mutually exclusive with --issue."))
    parser.add_argument(
        "--projects-root", default=None,
        help=("where Claude Code writes session transcripts (default "
              "~/.claude/projects). Present so the delivery checks can be "
              "driven over a fixture tree; there is no flag to SKIP them."))
    parser.add_argument(
        "--check", action="store_true",
        help=("validate the brief text (the marker, the `Tests:` line) and "
              "exit without sending or asking the tracker. Runs from any "
              "checkout."))
    parser.add_argument(
        "--no-goldfish", default=None, metavar="REASON",
        help=("send a brief that no `/goldfish ready` report covers, stating "
              "why. The reason is printed and archived with the brief."))
    parser.add_argument(
        "--overlap-ok", default=None, metavar="REASON",
        help=("send a brief whose `Files:` overlap another live yard's or a "
              "shared hot spot, stating why. The reason is printed and "
              "archived with the brief."))
    args = parser.parse_args()

    marker = brief_marker()

    # The text checks come first and need nothing live, so `--check` stops
    # after them, BEFORE the HELM guard: it is a read, like `--help`.
    status = (check_marker(marker, args.text)
              or check_tests_line(args.text, None if args.check else args.issue)
              or check_files_line(args.text))
    if status != 0:
        return status
    warn_master_line(args.text)
    if args.check:
        # The fingerprint is what a `/goldfish ready` report records for this
        # text; printing it here is how the reviewer's session gets it.
        print(brief_fingerprint(args.text))
        report = goldfish_report(args.text)
        print(f"{GRAY}Goldfish ready review: "
              f"{report if report else 'none found for this exact text'}{RESET}")
        print(f"{GREEN}Brief text accepted. Nothing was sent (--check).{RESET}")
        return 0

    # After `parse_args`, so `--help` answers from anywhere. A help text is a
    # read; the guard exists to stop a SEND, and a script whose `--help` refuses
    # in a YARD is a script nobody can read the usage of while working on it.
    require_main_clone(__file__)

    # The allocation, AFTER the text checks and before anything is sent. The
    # order is deliberate: a malformed brief should be refused without the
    # tracker being asked anything at all.
    if args.issue and args.no_issue is not None:
        print(f"{RED}herdr-brief: REFUSED. --issue and --no-issue are the two "
              f"answers to one question, and this run gave both.{RESET}",
              file=sys.stderr)
        return 6
    if not args.issue and args.no_issue is None:
        print(
            f"{RED}herdr-brief: REFUSED. Say which issue this brief allocates."
            f"{RESET}\n"
            f"  Dispatching a brief is what moves an issue to `{ALLOCATED}`, so "
            f"this script will not send one without knowing which. There is no "
            f"default: defaulting to none is the miss this closes, and guessing "
            f"from the text would allocate whatever the brief happened to "
            f"mention.\n"
            f"      --issue HOS-30            (repeatable)\n"
            f"      --no-issue \"<why this allocates nothing>\"",
            file=sys.stderr)
        return 6
    if args.issue:
        print(f"{CYAN}Allocation:{RESET}")
        allocation = check_allocated(args.issue)
        if allocation != 0:
            return allocation
    else:
        print(f"{YELLOW}Allocation: none, stated as "
              f"\"{args.no_issue}\".{RESET}")

    # The cold read, before anything is sent (HOS-267). Required, like the
    # allocation, with one stated escape; there is no silent default.
    if args.no_goldfish is not None:
        if not args.no_goldfish.strip():
            print(f"{RED}herdr-brief: REFUSED. --no-goldfish needs a reason."
                  f"{RESET}", file=sys.stderr)
            return 7
        review = f"none, stated as \"{args.no_goldfish.strip()}\""
        print(f"{YELLOW}Goldfish ready review: {review}.{RESET}")
    else:
        report = goldfish_report(args.text)
        if report is None:
            print(
                f"{RED}herdr-brief: REFUSED. No `/goldfish ready` review covers "
                f"this exact brief.{RESET}\n"
                f"  Run `/goldfish ready <brief file>`, triage and apply the "
                f"findings, then put this line, for the FINAL text, in the "
                f"report under the registry name `scrutiny-sheets`:\n"
                f"      {brief_fingerprint(args.text)}\n"
                f"  An edit after the review changes the line; `--check` prints "
                f"the current one. The one escape:\n"
                f"      --no-goldfish \"<why this brief goes out unreviewed>\"",
                file=sys.stderr)
            return 7
        review = str(report)
        print(f"{CYAN}Goldfish ready review:{RESET} {review}")

    # The overlap override is validated with the other stated escapes; the
    # check itself needs the target checkout, so it runs once that is known.
    overlap_ok = None
    if args.overlap_ok is not None:
        overlap_ok = args.overlap_ok.strip()
        if not overlap_ok:
            print(f"{RED}herdr-brief: REFUSED. --overlap-ok needs a reason."
                  f"{RESET}", file=sys.stderr)
            return 10

    # None, not a default: the owner resolves the whole path, and only a
    # fixture relocates the root.
    projects_root = Path(args.projects_root) if args.projects_root else None

    checkout = checkout_for_pane(args.pane, herdr_workspaces())
    if checkout is None:
        print(f"{RED}herdr-brief: REFUSED. herdr does not report a workspace "
              f"owning {args.pane}, so there is no checkout to verify delivery "
              f"against.{RESET}", file=sys.stderr)
        return 5

    # The overlap check (HOS-434), before anything is sent.
    if overlap_ok is not None:
        print(f"{YELLOW}Overlap check: skipped, stated as \"{overlap_ok}\".{RESET}")
    else:
        entries, _ = files_entries(args.text)
        findings = overlap_refusal(entries or [], _git_branch(checkout),
                                   data_path("brief-archive"), live_yard_branches())
        if findings:
            print(f"{RED}herdr-brief: REFUSED. This brief's `Files:` collide with "
                  f"work already out. Nothing was sent.{RESET}", file=sys.stderr)
            for finding in findings:
                print(f"  {finding}", file=sys.stderr)
            print("  Order the merges and narrow the brief, or state why it is "
                  "safe: --overlap-ok \"<reason>\"", file=sys.stderr)
            return 9
        print(f"{GREEN}Overlap check: no live yard or hot spot shares these "
              f"files.{RESET}")
    target = target_dir(checkout, projects_root)
    if target is None:
        print(f"{RED}herdr-brief: REFUSED. The transcript directory for "
              f"{checkout} cannot be resolved on this platform, so delivery "
              f"cannot be verified and herdr's reply is the only evidence "
              f"there would be. That is what this script exists not to "
              f"trust.{RESET}", file=sys.stderr)
        return 5

    # The pre-flight: is an agent THERE NOW (both misdeliveries, 2026-09-05 and
    # 2026-09-06, went to a pane with none). Asked of /proc: a `claude` process
    # whose cwd IS the checkout. A transcript is the wrong proxy both ways (a
    # fresh agent has none, an exited one leaves one), so it is consulted only
    # when /proc cannot be read, which `processes_in` reports as None.
    agents = processes_in(checkout, comm="claude", nested=False)
    if agents is None:
        if not transcripts(target):
            print(
                f"{RED}herdr-brief: REFUSED. Cannot establish an agent in "
                f"{checkout}.{RESET}\n"
                f"  /proc could not be enumerated here, so the direct check is "
                f"unavailable and the weaker proxy was used: its Claude project "
                f"directory ({target}) holds no transcript. Sending anyway is "
                f"what misdelivers: MEASURED 2026-09-06, a brief addressed to a "
                f"pane with no agent was answered with a success line naming "
                f"that pane and arrived in a DIFFERENT yard that had live work "
                f"in it.\n"
                f"  Start an agent in that pane first, then send.",
                file=sys.stderr)
            return 5
    elif not agents:
        print(
            f"{RED}herdr-brief: REFUSED. No Claude agent is running in "
            f"{checkout}.{RESET}\n"
            f"  No process named `claude` has that directory as its working "
            f"directory, so the pane has nothing to receive this. A transcript "
            f"in {target} would not change that: an agent that has EXITED "
            f"leaves one behind, and that is the shape of both recorded "
            f"misdeliveries.\n"
            # No `exec` in the hint. It replaces the pane's shell, so the next
            # ordinary agent exit takes the whole workspace with it; measured
            # three times on 2026-09-06 (see yard-bootstrap.sh step 11).
            f"  Start an agent in that pane first, then send: "
            f"`herdr pane run <ws>:p1 "
            f"\"HEADING_OS_YARD=1 claude --dangerously-skip-permissions\"`.",
            file=sys.stderr)
        return 5

    brief_id = f"{BRIEF_ID_PREFIX}{uuid.uuid4()}"
    payload = f"{compose(marker, args.text, args.issue)}\n\n{brief_id}\n"
    print(f"{CYAN}About to send to {args.pane} ({checkout.name}):{RESET}")
    print(f"{GRAY}{'-' * 72}{RESET}")
    print(payload)
    print(f"{GRAY}{'-' * 72}{RESET}")

    status = send_locked(args.pane, payload)
    if status != 0:
        return status

    print(f"{YELLOW}Verifying delivery in {target.name} ...{RESET}")
    delivered = verify_delivery(target, brief_id, projects_root or target.parent)
    if delivered == 0:
        archive_brief(payload, args.issue or [], checkout, args.pane, review,
                      overlap_ok=overlap_ok)
    return delivered


if __name__ == "__main__":
    sys.exit(main())
