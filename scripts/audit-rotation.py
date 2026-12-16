#!/usr/bin/env python3
"""Rotation ledger: which artifacts have been audited, at which content.

Usage:
    .venv/bin/python scripts/audit-rotation.py --status
    .venv/bin/python scripts/audit-rotation.py --select 10
    .venv/bin/python scripts/audit-rotation.py --record scripts/foo.py --verdict clean
    .venv/bin/python scripts/audit-rotation.py --record scripts/foo.py --verdict fixed \\
        --note "two findings, both closed in abc1234"
    .venv/bin/python scripts/audit-rotation.py --json
    .venv/bin/python scripts/audit-rotation.py --file-issue 10 --dry-run
    .venv/bin/python scripts/audit-rotation.py --file-issue 10

What this is, and what it deliberately is not
---------------------------------------------
This SELECTS and RECORDS. It never audits anything and it never calls a model.
The audit itself is `scripts/engine-audit.py`, or a person, or an agent the
operator dispatches. Keeping the two apart is the point: a ledger that could
start work would start work, and the operator asked for a rotation, not a
standing campaign.

`--file-issue N` hands the slice to the operator rather than to a worker. It
selects the same N artifacts `--select N` would and files them as ONE Lific
issue in `HOS`, at `backlog`, whose description opens `Source: MAINTENANCE`;
the weekly `audit-rotation.timer` runs it (HOS-595). An issue of that kind still
at backlog, todo or active means nothing new is filed, so weeks the operator did
not get to never pile up; every identifier it filed is kept in its runtime
store and asked first, so a renamed issue still counts, and the marker search
runs only when that list is lost. It needs lific 3.0.0 or newer. The engine
installer pins VERSION of scripts/utils/install_lific.py (3.0.4 since HOS-601)
and does not upgrade an existing older Lific by itself, so an older machine is
upgraded by hand. The operator's dated
freeze (`config/automation-hold.json`) holds it exactly as it holds `--notify`.
The issue only lists paths and content hashes: the operator triages it, and
nothing dispatches it. Lific not answering exits 3. It always names the tracker
database it uses: the data repository's own (beside `runtime:lific/state`), or
HEADING_OS_LIFIC_DB, so a scratch data root never reaches the live tracker.
Filing runs from HELM only, because HELM's checkout holds the freeze file.
`--dry-run` runs the selection and the duplicate check, both read-only, and
prints the create command instead of running it; from a yard it says the freeze
was not checked.

The problem it solves
---------------------
The 10-day campaign that ended 2026-09-02 was 144 commits long because the debt
had accumulated for months before anyone looked. Nothing was wrong with the
audit; what was wrong was that it happened once, late, all at once.

A rotation replaces the campaign. Each pass takes a small slice, audits it, and
records the verdict against the artifact's CONTENT HASH. An artifact whose hash
still matches its recorded verdict is not selected again. An artifact that
changed has a new hash, so it re-enters the queue by itself. A brand-new
artifact has no record at all, so it enters at the front. Over a few months
every artifact in the tree carries a verdict against its current content, and
the number this prints is the honest answer to "how much of the system has
actually been checked."

Why the hash and not a date
---------------------------
A date-keyed ledger says an artifact was audited in July, which stops being
useful the moment the file changes: the verdict describes bytes that are gone.
Keying on the content hash makes the record a claim about what is actually on
disk right now, and makes staleness self-detecting rather than something a
human has to remember to invalidate. It also makes the coverage number
un-gameable: touching a file cannot inflate it.

Selection order
---------------
1. Never audited at all -- these are new artifacts and unknown ground.
2. Audited, but at a hash that no longer matches -- these changed since.
3. Within each group, oldest recorded verdict first, then a stable shuffle
   seeded by the day, so a run on the same day is reproducible and a run a day
   later is not the same slice.

Scope, precisely (`.claude/rules/scope-claims.md`)
--------------------------------------------------
The inventory is derived from `git ls-files` on every run, filtered by
`AUDITABLE`. It is never stored, so a file added today is in the queue today
without anyone updating a list. The coverage percentage this prints is over that
inventory and says nothing about files outside it -- `tests/`, `docs/` and the
data overlay are not in it, and are named here rather than silently absent.

A recorded verdict means a person or an agent said so. This file cannot tell a
careful audit from a careless one; it records that one happened, against which
bytes, on which day.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils.clone_guard import CloneGuardError, is_main_clone, require_main_clone  # noqa: E402
from scripts.utils.data_path import DataPathError, data_path, data_write_dir  # noqa: E402
from scripts.utils.paths import DataRootError  # noqa: E402
from scripts.utils.repo_files import IndexUnreadable, git_index_paths  # noqa: E402
from scripts.utils.workspace import get_default_tz, get_workspace_root, load_env  # noqa: E402

ROOT = get_workspace_root()
# The ledger is operator work state, so it lives in the data repository
# (registry name `audit-rotation-ledger`, moved there 2026-10-16).

# `open` is the verdict that makes this a repair queue rather than a logbook.
# An audit that found defects and did not fix them is NOT a checked artifact, so
# `open` never counts toward coverage and the artifact stays in the report until
# the findings are closed. Without it, recording a defect would mark the file
# done, which is the whole failure this rotation exists to prevent.
VERDICTS = ("clean", "fixed", "not-applicable", "open")
CLOSED_VERDICTS = ("clean", "fixed", "not-applicable")

SEVERITIES = ("low", "medium", "high")

# What is in the rotation. Prefixes and suffixes, both required to match.
AUDITABLE: tuple[tuple[str, str], ...] = (
    ("scripts/", ".py"),
    ("scripts/", ".sh"),
    (".claude/hooks/", ".py"),
    (".claude/skills/", "SKILL.md"),
    (".claude/rules/", ".md"),
    (".claude/agents/", ".md"),
)

# Below this the inventory did not come from this repository. A coverage number
# over a handful of files would read as progress while measuring nothing.
MIN_INVENTORY = 200  # measured 2026-09-02: 558 auditable artifacts


def _today() -> str:
    """Today in the workspace timezone, per `.claude/rules/voice.md`.

    `date.today()` reads the host clock with no zone, so the same run on
    two machines can record two different days and the seeded slice stops
    being reproducible across them.
    """
    return datetime.now(get_default_tz()).date().isoformat()


class Unreadable(Exception):
    """The inputs could not be read, so no verdict is possible."""


# ============================================================
# Inventory, derived every run
# ============================================================

def is_auditable(rel: str) -> bool:
    return any(rel.startswith(prefix) and rel.endswith(suffix)
               for prefix, suffix in AUDITABLE)


def inventory(root: Path) -> dict[str, str]:
    """`relative path -> sha256 of its current bytes`, for every auditable file.

    Derived, never stored. That is what makes a new artifact enter the rotation
    without anyone maintaining a list, and it is the whole reason this function
    exists rather than a `files:` key in the ledger.
    """
    try:
        # One shared reader. Losing a path here would shrink the denominator of
        # the coverage number this file prints, which is the one number the
        # rotation exists to make honest.
        listed = git_index_paths(root)
    except IndexUnreadable as exc:
        raise Unreadable(str(exc)) from exc

    paths = [rel for rel in listed if is_auditable(rel)]
    if not paths:
        raise Unreadable("git ls-files returned no auditable path")

    out: dict[str, str] = {}
    for rel in paths:
        try:
            data = (root / rel).read_bytes()
        except OSError as exc:
            # Never swallow. A tracked file that cannot be read is a fault, and
            # dropping it would quietly shrink the denominator of the coverage
            # number this file prints.
            print(f"{RED}cannot read {rel}: {exc}{RESET}", file=sys.stderr)
            continue
        out[rel] = hashlib.sha256(data).hexdigest()
    return out


# ============================================================
# The ledger
# ============================================================

def load_ledger(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Unreadable(f"ledger unreadable: {exc}") from exc
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        raise Unreadable("ledger malformed: expected {'entries': {path: {...}}}")
    return entries


def save_ledger(path: Path, entries: dict[str, dict]) -> None:
    payload = {
        "_comment": (
            "Rotation ledger for scripts/audit-rotation.py. One entry per "
            "audited artifact, keyed by path, carrying the sha256 of the bytes "
            "that were audited. An artifact whose current hash differs from the "
            "recorded one is back in the queue."
        ),
        "entries": dict(sorted(entries.items())),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def verified(entries: dict[str, dict], current: dict[str, str]) -> set[str]:
    """Paths audited against the bytes that are there now, with nothing left open.

    Two conditions, and the second is the one that makes this a repair queue. A
    hash match alone would count an artifact whose audit found three defects and
    fixed none, which is the exact reading the operator refused on 2026-09-02:
    a finding must be fixed, not filed.
    """
    return {rel for rel, digest in current.items()
            if entries.get(rel, {}).get("sha256") == digest
            and entries.get(rel, {}).get("verdict") in CLOSED_VERDICTS}


def open_findings(entries: dict[str, dict],
                  current: dict[str, str]) -> list[tuple[str, dict]]:
    """`(path, finding)` for every unfixed finding whose artifact still exists.

    A finding recorded against bytes that have since changed is dropped, not
    carried: the file it described is gone, and reporting it would send the
    operator to read a line that no longer exists.
    """
    out: list[tuple[str, dict]] = []
    for rel, entry in sorted(entries.items()):
        if entry.get("verdict") != "open":
            continue
        if current.get(rel) != entry.get("sha256"):
            continue
        for finding in entry.get("findings", []):
            if isinstance(finding, dict):
                out.append((rel, finding))
    rank = {name: index for index, name in enumerate(reversed(SEVERITIES))}
    out.sort(key=lambda pair: (rank.get(pair[1].get("severity"), 99), pair[0]))
    return out


def total_minutes(findings: list[tuple[str, dict]]) -> int:
    """Sum of the per-finding estimates. An estimate is a number a person or an
    agent wrote down; nothing here derives one, and a missing one counts zero
    rather than being guessed into the total."""
    return sum(int(f.get("estimate_minutes") or 0) for _, f in findings)


# ============================================================
# Selection
# ============================================================

def select(entries: dict[str, dict], current: dict[str, str], count: int,
           *, seed: str) -> list[tuple[str, str]]:
    """`(path, why)` for the next `count` artifacts to audit.

    Never audited first, then changed-since-audited, oldest verdict first inside
    each group. The shuffle is seeded by the caller so one day's run is
    reproducible and the next day's is a different slice.
    """
    never: list[str] = []
    changed: list[tuple[str, str]] = []
    for rel, digest in current.items():
        entry = entries.get(rel)
        if entry is None:
            never.append(rel)
        elif entry.get("sha256") != digest:
            changed.append((entry.get("date", ""), rel))

    # noqa S311 below is the point of the call, not an exception to it. The
    # shuffle must be REPRODUCIBLE from the seed so one day's slice can be
    # re-derived and reviewed; a cryptographic generator cannot do that. Nothing
    # here protects a secret: the worst a predictable order can do is let
    # somebody guess which files get audited on Thursday.
    rng = random.Random(seed)  # noqa: S311 - reproducible slice, not a secret
    rng.shuffle(never)
    changed.sort(key=lambda pair: pair[0])

    picked = [(rel, "never audited") for rel in never[:count]]
    remaining = count - len(picked)
    if remaining > 0:
        picked += [(rel, f"changed since {when or 'an undated audit'}")
                   for when, rel in changed[:remaining]]
    return picked


# ============================================================
# Filing the week's slice as one Lific issue (HOS-595)
# ============================================================

ISSUE_PROJECT = "HOS"
ISSUE_SOURCE = "Source: MAINTENANCE"
ISSUE_TITLE_PREFIX = "Weekly audit rotation"
# The body line only this command writes. A recorded identifier whose issue
# lacks it counts as not ours when it is closed; open, it stops the run
# (`open_rotation_issue`, HOS-595 review, round 29).
ISSUE_MARKER = "Filed by the audit-rotation timer:"
OPEN_STATUSES = ("backlog", "todo", "active")
LIFIC_TIMEOUT = 60  # seconds; the value the capture skill runs lific with
# `search` returns at most this many hits whatever --limit asks for, ranked by
# relevance and not by age (MEASURED 2026-12-11, lific 3.0.0 on a scratch
# database: --limit 501, 1000 and 2000 each answered 500 hits of 525 marked
# issues, and the five oldest were among the 25 left out).
SEARCH_LIMIT = 500
# `issue list` has the same cap: --limit 1000, 1200 and 5000 each answered 500
# rows of 1200 backlog issues (MEASURED 2026-12-11, lific 3.0.0, scratch database).
LIST_LIMIT = 500
# In the runtime store of this command (registry service `audit-rotation`):
# every identifier it filed (state) and the lock held around the duplicate
# check and the create (tmp).
STATE_FILE = "last-issue.json"
LOCK_FILE = "file-issue.lock"
# How long a run waits for another run's lock, and how often it asks: one run
# takes seconds (a few lific calls, each bounded by LIFIC_TIMEOUT), so ten
# minutes held means stuck. Inside the unit's TimeoutStartSec.
LOCK_WAIT = 600
LOCK_POLL = 5


class LificFailed(Exception):
    """Lific did not run, exited non-zero, timed out or answered nonsense."""


class LificNotFound(LificFailed):
    """Lific answered that the identifier asked for does not exist."""


class LificBadRequest(LificFailed):
    """Lific refused the request itself: its error kind BadRequest, as for a
    malformed identifier (MEASURED 2026-12-11, lific 3.0.0: `issue get "HOS-1,"`
    exits 1 with `Error: BadRequest("invalid sequence number in: HOS-1,")`,
    `issue get x` with `Error: BadRequest("invalid issue identifier: x")`)."""


class LificDown(LificFailed):
    """Lific did not answer at all: it did not run, timed out, or could not use
    its database (a stderr carrying one of LIFIC_DOWN of scripts/utils/dossier.py,
    the measured SQLite texts). Not an answer about any issue, so never read as
    one: the run exits 3 and the next week tries again."""


def tracker_db() -> Path:
    """The tracker database every lific call of this command names with --db.

    `HEADING_OS_LIFIC_DB` when set; otherwise the data repository's own, the
    `lific.db` beside `runtime:lific/state`, where the installer puts it
    (`database_path` in scripts/utils/install_lific.py), and only while the
    `[database] path` of lific's own config (the file `config_path` of the same
    module names) names that same file, by `tracker_config_problem` of
    scripts/utils/dossier.py, the one rule `_foreign_tracker` of
    scripts/generate-dashboard.py reads too: a config it cannot read or parse,
    or a `~` or relative path, raises (HOS-595 review, round 25). Without --db lific reads its user
    config, which names the live tracker whatever HEADING_OS_DATA says, so a
    hand run on a scratch data root would file a real issue; and a stale
    lific.db beside the store that the server does not serve would take the
    issue silently (HOS-595 reviews). A data root that places no database,
    names one that is not there, or one the config does not name, raises.
    """
    override = os.environ.get("HEADING_OS_LIFIC_DB", "").strip()
    # expanduser raises RuntimeError for `~nobody`, is_file and resolve an
    # OSError the filesystem refuses; each is a LificFailed, so the callers'
    # handlers report it in one line (HOS-595 review, round 28).
    try:
        if override:
            db = Path(override).expanduser()
        else:
            try:
                db = data_path("runtime:lific/state").parent / "lific.db"
            except DataPathError as exc:
                raise LificFailed(f"this data repository places no tracker database: {exc}") from exc
        present = db.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise LificFailed(f"the tracker database cannot be located: {exc}") from exc
    if not present:
        raise LificFailed(f"no tracker database at {db}; refusing to let lific "
                          f"fall back to its own config")
    if not override:
        from scripts.utils.dossier import tracker_config_problem
        from scripts.utils.install_lific import config_path

        # Not through read_config, which answers None on any read or parse
        # error: that read as "names the database None" and steered the
        # operator to HEADING_OS_LIFIC_DB, which skips this check (round 24).
        # The helper raises on a config it cannot read, parse or resolve, and
        # that is refused here without the steer (K008, round 28).
        try:
            # HOS-614, item 10: Path.home() raises RuntimeError when no home is known.
            config = config_path(Path.home())
        except RuntimeError as exc:
            raise LificFailed(f"lific's config cannot be located: {exc}") from exc
        try:
            why = tracker_config_problem(config, db)
        except (OSError, ValueError, RecursionError, RuntimeError) as exc:
            raise LificFailed(f"lific's config {config} cannot be read: {exc}") from exc
        if why is not None:
            raise LificFailed(f"lific's config: {why}, this data repository's tracker; "
                              f"set HEADING_OS_LIFIC_DB to file into another one on purpose")
    try:
        return db.resolve()
    except (OSError, RuntimeError) as exc:
        raise LificFailed(f"the tracker database {db} cannot be resolved: {exc}") from exc


def run_lific(args: list[str]) -> object:
    """One `lific` subcommand with `--json`, through `run_lific` of scripts/utils/dossier.py (HOS-617).

    The shared runner runs and parses; this maps what it raises onto this
    command's exceptions and messages, which are unchanged. Every call names
    `tracker_db()` with --db.

    Contract, read 2026-12-11 from lific 3.0.0: `issue list --json` rows carry
    identifier, title, status, priority, description; `issue get --json` and
    `issue create --json` answer one such object. An identifier that does not
    exist exits 1 with `Error: NotFound("issue HOS-N not found")` on stderr
    (MEASURED 2026-12-11), raised here as LificNotFound; a request lific
    refuses as such, `Error: BadRequest(...)`, as LificBadRequest. The failure
    is classified by `_failure` of scripts/utils/dossier.py, the one rule for a
    failed lific call (HOS-595 review, round 25): `down` when stderr anywhere
    carries one of LIFIC_DOWN, so a database that cannot be used wins over any
    error kind; `missing` on lific's NotFound for the issue, read from the first
    stderr line only, so a later line cannot pose as one. Of its `refused`,
    a first line starting `Error: BadRequest(` is LificBadRequest, read here
    because dossier counts it as `refused` and must keep doing so. Every other
    failure is LificDown or plain LificFailed, and neither is an answer about
    an issue.
    """
    from scripts.utils.dossier import LificCallFailed
    from scripts.utils.dossier import run_lific as shared_run_lific

    db = ["--db", str(tracker_db())]
    shown = " ".join(args[:2])
    try:
        return shared_run_lific(args, db=db, empty="null", timeout=LIFIC_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LificDown(f"lific {shown} did not run: {exc}") from exc
    except ValueError as exc:
        # An argument subprocess refuses (an embedded NUL), or output that is
        # not UTF-8 (UnicodeDecodeError is a ValueError): not an answer about
        # any issue (HOS-595 review, round 24).
        raise LificFailed(f"lific {shown} could not be run or read: {exc}") from exc
    except LificCallFailed as exc:
        if exc.kind == "unreadable":
            raise LificFailed(f"lific {shown} returned output that is not JSON: {exc.first}") from exc
        if exc.kind == "down":
            kind = LificDown
        elif exc.kind == "missing":
            kind = LificNotFound
        elif exc.first.startswith("Error: BadRequest("):
            kind = LificBadRequest
        else:
            kind = LificFailed
        raise kind(f"lific {shown} exited {exc.returncode}: "
                   f"{exc.stderr.strip() or '(no stderr)'}") from exc


# The oldest lific whose answers this command was measured against: the search
# and list caps, the partial_match flag, the NotFound and BadRequest texts and
# the JSON fields read above and below (MEASURED 2026-12-11, lific 3.0.0).
LIFIC_MIN_VERSION = (3, 0, 0)
# The whole answer, so a pre-release (`lific 3.0.0-rc.1`) or build suffix names
# no version and is refused rather than read as the release (HOS-614, item 4).
_LIFIC_VERSION_RE = re.compile(r"^lific (\d+)\.(\d+)\.(\d+)$")


def require_lific_version() -> None:
    """Raise unless the `lific` on PATH, the one every run_lific call runs, is
    LIFIC_MIN_VERSION (3.0.0) or a later release of the same major (3.x).

    What is checked, in order: `lific --version` runs and prints exactly
    `lific X.Y.Z`, so an answer naming no version, a pre-release or a build
    suffix raises (HOS-614, item 4: `lific 3.0.0-rc.1` read as 3.0.0); a
    major LATER than LIFIC_MIN_VERSION's raises as never measured (HOS-614,
    item 4: any later major passed); a version older than LIFIC_MIN_VERSION,
    a 2.x included, raises with the advice to upgrade by hand and the
    installer's pin (HOS-595 review, round 25; HOS-617: a 2.x lost that advice
    to the major check). Asked before the duplicate check, so the installer's
    dry run refuses with it too. Answers MEASURED 2026-12-14: this machine's
    `lific --version` prints `lific 3.0.4`."""
    try:
        proc = subprocess.run(  # nosec B603 - list argv, no shell
            ["lific", "--version"], capture_output=True, text=True, timeout=LIFIC_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise LificDown(f"lific --version did not run: {exc}") from exc
    match = _LIFIC_VERSION_RE.match(proc.stdout.strip())
    if proc.returncode != 0 or not match:
        raise LificFailed(f"lific --version named no version (exit {proc.returncode}): "
                          f"{(proc.stdout or proc.stderr).strip()[:120] or '(no output)'}")
    found = tuple(int(part) for part in match.groups())
    # HOS-617: older first, so a lific 2.x is told to upgrade, as before HOS-614; only a LATER major gets the
    # "never measured" refusal.
    if found[0] > LIFIC_MIN_VERSION[0]:
        # HOS-614, item 4: a later major was never measured; its answers may differ.
        raise LificFailed(f"lific {'.'.join(map(str, found))} is a major version this command's "
                          f"duplicate check was never measured against (measured on "
                          f"{LIFIC_MIN_VERSION[0]}.x); nothing is filed")
    if found < LIFIC_MIN_VERSION:
        # The engine's own installer pins VERSION of scripts/utils/install_lific.py
        # (3.0.4 since HOS-601) and does not upgrade an existing older Lific by
        # itself, so an older machine is upgraded by hand; the refusal says so
        # and names the fix (HOS-595 review, round 28).
        from scripts.utils.install_lific import VERSION as installer_pin

        need = ".".join(map(str, LIFIC_MIN_VERSION))
        raise LificFailed(f"lific {'.'.join(map(str, found))} is older than {need}, the version "
                          f"this command's duplicate check was measured against: upgrade lific "
                          f"to {need} or newer by hand; the engine installer "
                          f"(scripts/utils/install_lific.py) pins {installer_pin}")


def held_today(today: str) -> str | None:
    """Why the operator's dated freeze holds today, or None.

    `held_in_either` of `scripts/night-repair.py`, imported by path (the
    filename is kebab-case): the one reader of the freeze, for `--notify`,
    `--file-issue` and the night pass's `--run` alike. It holds when the
    freeze of this checkout (the one `file_issue` asks `is_main_clone` about)
    OR the freeze under ROOT holds: ROOT follows WORKSPACE_ROOT, and reading
    only one of the two let a run speak for a frozen tree (HOS-595 review,
    round 24).
    """
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location(
        "night_repair_hold", Path(__file__).resolve().parent / "night-repair.py")
    night = _ilu.module_from_spec(spec)
    spec.loader.exec_module(night)
    return night.held_in_either(today)


def _get_issue(ident: str) -> dict:
    """One issue, with the three fields the open-and-ours judgement reads.

    lific 3.0.0 answers `issue get --json` with identifier, status and
    description as strings, an issue with no body carrying "" (MEASURED
    2026-12-11 on a scratch database). An answer missing one of them, or
    carrying another type, is a partial read: judged anyway it reads as "not
    open" or "not ours", the hint is dropped and a duplicate is filed (HOS-595
    review, round 18). It raises instead, so the run exits 3. The identifier is
    not compared with `ident`: lific normalises what it is asked (`hos-1` and
    `HOS-01` both answer `HOS-1`, MEASURED 2026-12-11).
    """
    issue = run_lific(["issue", "get", ident])
    if not isinstance(issue, dict):
        raise LificFailed(f"lific issue get {ident} did not return an issue")
    missing = [key for key in ("identifier", "status", "description")
               if not isinstance(issue.get(key), str)]
    if missing or not issue["identifier"] or not issue["status"]:
        raise LificFailed(f"lific issue get {ident} returned an issue without "
                          f"{', '.join(missing) or 'an identifier or status'}: "
                          f"{str(issue)[:120]}")
    return issue


# Where this host's identity is read, in order (HOS-614 review round 1, 1:1):
# systemd's machine id, then the D-Bus copy of it; the hostname is the last
# resort, because two hosts can share one.
MACHINE_ID_PATHS: tuple[Path, ...] = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))


def _host_identity() -> str:
    """The first 16 hex digits of the SHA-256 of this host's machine id.

    The content of the first MACHINE_ID_PATHS file that reads as non-empty
    text; when none does, the hostname. The source used is part of the hashed
    text (`machine-id:` or `hostname:`), so a hostname can never equal a
    machine id. An unreadable file is skipped, never an error, and said on
    stderr with the path, the error and the source asked next, as is a
    fallback to the hostname (/code-review max of 16820fe1, finding 0), so an
    identity that changed form leaves a trace.
    """
    sources = [str(p) for p in MACHINE_ID_PATHS] + ["the hostname"]
    for i, path in enumerate(MACHINE_ID_PATHS):
        try:
            content = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as exc:
            # Unreadable or not text: said here, then the next source is asked.
            print(f"audit-rotation: the machine id at {path} cannot be read ({type(exc).__name__}: {exc}); "
                  f"asking {sources[i + 1]} instead.", file=sys.stderr)
            continue
        if content:
            # Source used: the machine id at `path`.
            source = f"machine-id:{content}"
            break
    else:
        # Source used: the hostname, since no machine id could be read.
        print("audit-rotation: no machine id could be read, so this host's tracker identity is taken from "
              "its hostname, which another host can share.", file=sys.stderr)
        source = f"hostname:{socket.gethostname()}"
    return hashlib.sha256(source.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def lific_db_identity() -> str:
    """Which tracker database the lific calls of this run reach, as a name.

    Stored beside a recorded identifier, so an identifier filed in one database
    is never asked of another. The registry name when the database is the data
    repository's own (the state file sits in that repository, so the name is
    enough); with the `HEADING_OS_LIFIC_DB` override set, `env:` and the first
    16 hex digits of the SHA-256 of its real path, because the state file sits
    in a tracked store and no physical path is persisted there (M051, HOS-595
    review round 17). A record written by an older run, carrying the path
    itself, no longer matches and is ignored once: the marker search decides.

    HOS-614, item 6: the data repository is shared between hosts through git,
    and each host serves its own lific.db, so the registry name alone accepted
    a state file pulled from another host. Both forms now carry this host's
    identity (`_host_identity`: its machine id, the hostname only when no
    machine id can be read, since two hosts can share a hostname, review round
    1); a state file written before
    this change, or on another host, is ignored once and the marker search
    decides. Any failure to compute it raises LificFailed, which every caller
    handles in one line (HOS-614, item 10); file_issue takes it before the
    create, so a record written after the create reuses the value.
    """
    try:
        host = _host_identity()
        override = os.environ.get("HEADING_OS_LIFIC_DB", "").strip()
        if not override:
            return f"registry:runtime:lific/state@{host}"
        real = os.path.realpath(os.path.expanduser(override))
        return "env:" + hashlib.sha256(real.encode("utf-8", "surrogateescape")).hexdigest()[:16] + f"@{host}"
    except (OSError, ValueError, RuntimeError) as exc:
        raise LificFailed(f"the tracker database's identity cannot be computed: {exc}") from exc


def _newest_first(idents) -> list[str]:
    """Identifiers once each, highest issue number first (lific numbers an
    issue when it is created, so the highest is the newest)."""
    return sorted(set(idents), key=lambda ident: (ident.partition("-")[0],
                                                   int(ident.partition("-")[2])),
                  reverse=True)


def recorded_issues(state_dir: Path) -> tuple[list[str], bool, bool]:
    """(every identifier this command filed in this database, newest first;
    True when the state file held them all intact; True when the file it read
    was marked `pending`).

    The state file's `filed` list, written since round 25; a file written
    before it holds only `identifier`, the last issue filed, and that one is
    the list (a new issue is filed only while none is open, so every earlier
    one was closed by then). Absent, not an object, or recorded against another
    database answers ([], False): the state is lost and the marker search
    decides. An entry not shaped like an issue identifier is dropped with a
    warning and the answer is not intact (an identifier with a NUL in it made
    subprocess raise ValueError on every weekly run, round 24); so is a file
    marked `pending`, written before a create whose record never followed
    (`file_issue`), since the issue it filed may be missing from it. A file that
    cannot be read or parsed RAISES OSError or ValueError; the caller,
    open_rotation_issue, handles it at the call site (K008, round 25). The
    third value lets that caller keep the pending mark when it rewrites the
    list without having run the marker search (HOS-595 review, round 29).
    """
    path = state_dir / STATE_FILE
    if not path.exists():
        return [], False, False
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        print(f"{YELLOW}{path} is not an object; ignoring it{RESET}", file=sys.stderr)
        return [], False, False
    if data.get("db") != lific_db_identity():
        # Another database's list, pending mark included: none of it applies here.
        return [], False, False
    pending = bool(data.get("pending"))
    raw = data["filed"] if "filed" in data else [data.get("identifier")]
    if not isinstance(raw, list):
        print(f"{YELLOW}{path} holds a filed list that is not a list; ignoring it{RESET}",
              file=sys.stderr)
        return [], False, pending
    from scripts.utils.dossier import TASK_RE

    kept = [ident for ident in raw if isinstance(ident, str) and TASK_RE.fullmatch(ident)]
    dropped = [ident for ident in raw if ident not in kept]
    for ident in dropped:
        print(f"{YELLOW}{path} names {ident!r}, which is not an issue identifier; "
              f"ignoring it{RESET}", file=sys.stderr)
    return _newest_first(kept), bool(kept) and not dropped and not pending, pending


def record_issues(state_dir: Path, idents: list[str], date: str, db: str, *,
                  pending: bool = False) -> None:
    """Write every identifier filed and the database name atomically: .tmp,
    then os.replace.

    `filed` is the whole list, newest first; `identifier` repeats the newest,
    the one field a state file written before round 25 carried. `date` is when
    it was written. `db` is `lific_db_identity()`, taken by the caller before
    the create. `pending` marks a file written just before a create, which
    `recorded_issues` does not count as intact until the create's own record
    replaces it.
    """
    idents = _newest_first(idents)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / STATE_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"identifier": idents[0] if idents else None,
                               "filed": idents, "recorded": date, "db": db,
                               "pending": pending}) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


# What follows ISSUE_MARKER on the line issue_body writes.
ISSUE_MARKER_TAIL = " scripts/audit-rotation.py --file-issue "


def _has_marker_line(issue: dict) -> bool:
    """True when a line of the description starts with ISSUE_MARKER +
    ISSUE_MARKER_TAIL, the line issue_body writes."""
    lines = str(issue.get("description") or "").splitlines()
    return any(line.startswith(ISSUE_MARKER + ISSUE_MARKER_TAIL) for line in lines)


def _is_ours(issue: dict) -> bool:
    """True only for the shape issue_body writes: line 1, stripped, is
    ISSUE_SOURCE (as first_line_requests_done of scripts/lific-board.py
    compares a first line), and a line starts with ISSUE_MARKER +
    ISSUE_MARKER_TAIL. For a search hit only: a substring test counted any open
    issue QUOTING the marker (a bug report about this timer, a review finding)
    as the rotation's own, and the run then filed nothing every week (HOS-595
    review, round 22). The recorded hint asks only `_has_marker_line`: it names
    an issue this command filed or matched by this shape, so a quote cannot
    reach it, and an edited line 1 there must not file a second issue (round
    24)."""
    lines = str(issue.get("description") or "").splitlines()
    return bool(lines) and lines[0].strip() == ISSUE_SOURCE and _has_marker_line(issue)


def open_rotation_issue(state_dir: Path) -> tuple[str | None, list[str], bool, bool]:
    """(identifier of a rotation issue still at backlog, todo or active, else
    None; every identifier of ours known after this check, newest first; True
    when that list differs from the state file's and should be written; True
    when a write of that list must keep the state's pending mark).

    The last value is True when the state file read was pending and the
    marker search, which alone can find the issue a create filed without its
    record, did not run (or ran capped and was not read hit by hit). A write
    without it cleared the mark on the recorded path, and a later week, its
    list now intact, filed a second issue beside the unrecorded open one
    (HOS-595 review, round 29).

    The identifiers this command filed (`recorded_issues`) are asked first,
    newest first, so an issue the operator renamed still counts while it is
    open: it counts when it is open and its description still carries the
    marker line issue_body writes (`_has_marker_line`), whatever was edited
    above it. One that is open WITHOUT that line raises (exit 3) unless another
    recorded identifier is open with it: it is either the rotation's issue with
    its line edited, or another tracker's issue at a recorded number, and a run
    that cannot tell files nothing; until round 29 it read as "not open" and a
    second issue was filed beside it. One the tracker no longer has
    (LificNotFound) is dropped from the list with a warning. Every other
    failure raises instead (exit 3), a LificBadRequest included: every
    identifier asked is well formed (TASK_RE, or a search hit), so lific
    refusing the request says nothing about the issue (HOS-614, item 5):
    lific not answering, killed by a signal, panicking, an SQLite or Internal
    error, empty or non-JSON output. None of them says anything about the
    issue, and dropping it then would miss a renamed open issue and file a
    duplicate (HOS-595 review, rounds 11 and 17).

    While the state file held its list intact and lific found at least one
    identifier in it, that answer is final: nothing else is read. Closed
    rotation issues stay search hits forever, so a search on every run grew by
    one get per past issue and, once SEARCH_LIMIT documents carried the
    marker, refused every week (HOS-595 review, round 25). The search is for a
    LOST state only: no file, an unreadable or damaged one, another database,
    or none of its identifiers known to lific. Then ONE search for
    ISSUE_MARKER reads every issue that carries it, whatever its status and
    title (`_marked_issues`), each hit confirmed with one `issue get`: an open
    status and the description shape issue_body writes (`_is_ours`). Every hit
    of that shape, open or closed, joins the list, so the next run asks the
    state again. A search at its cap cannot prove that no hit is past it: it
    is not read hit by hit, and the open-status lists decide instead
    (`_open_listed_issue`), which raise when one of them is at its own cap
    with no match.
    """
    try:
        asked, intact, pending = recorded_issues(state_dir)
    except (OSError, ValueError, RecursionError) as exc:
        # K008: the handler at the call site. An unreadable state is a lost
        # state: the search decides, and the next write replaces the file.
        print(f"{YELLOW}{state_dir / STATE_FILE} is unreadable ({exc}); ignoring it{RESET}",
              file=sys.stderr)
        asked, intact, pending = [], False, False
    known = list(asked)
    found_any = False
    unrecognised: list[str] = []
    for ident in asked:
        try:
            issue = _get_issue(ident)
        except LificNotFound as exc:
            # Lific's own answer about this identifier: it leaves the list. A
            # BadRequest on an identifier TASK_RE accepted says nothing about the
            # issue, so it is not dropped: it raises, exit 3 (HOS-614, item 5).
            known.remove(ident)
            print(f"{YELLOW}recorded {ident} could not be read ({exc}); "
                  f"dropping it{RESET}", file=sys.stderr)
            continue
        found_any = True
        if issue.get("status") in OPEN_STATUSES:
            if _has_marker_line(issue):
                # Returned before the search: a pending mark stays.
                return ident, known, known != asked, pending
            unrecognised.append(ident)
    if unrecognised:
        raise LificFailed(
            f"recorded {', '.join(unrecognised)} is open, but no line of its description "
            f"starts with {ISSUE_MARKER!r}, the line this command writes; it cannot tell "
            f"whether that is the rotation's issue with the line edited, so it files "
            f"nothing. If it is, restore the line; if it is not, "
            f"{state_dir / STATE_FILE} names another tracker's issue: move that file "
            f"aside and the marker search decides")
    if intact and found_any:
        return None, known, known != asked, False
    # One read, not one per status. The three per-status lists this replaced
    # were three reads, and an issue moving between them could be in none
    # (HOS-595 review, rounds 19 to 21); lific 3.0.0 cannot list two statuses
    # in one call. Its search covers every status in one call (MEASURED
    # 2026-12-11 on a scratch database: the marker text found an issue
    # renamed and moved to backlog, todo, active, done and cancelled). A hit
    # carries no status, so the get is the only reading of one: there is no
    # second status to disagree with it, and an issue that moves after its get
    # was read where it was at that moment.
    idents, capped = _marked_issues()
    if capped:
        print(f"{YELLOW}lific search returned {SEARCH_LIMIT} hits, its cap; reading the "
              f"open-status lists instead{RESET}", file=sys.stderr)
        listed = _open_listed_issue()
        if listed:
            known = _newest_first([*known, listed])
        # Not read hit by hit, so an unrecorded issue may still be missing.
        return listed, known, known != asked, pending
    match = None
    for ident in idents:
        try:
            fetched = _get_issue(ident)
        except LificNotFound as exc:
            # Deleted between the search and the get (lific drops a deleted
            # issue from its search index, so only that race reaches here):
            # lific's own answer about this hit, as on the recorded path.
            print(f"{YELLOW}search hit {ident} could not be read ({exc}); "
                  f"skipping it{RESET}", file=sys.stderr)
            continue
        if _is_ours(fetched):
            known.append(ident)
            if match is None and fetched["status"] in OPEN_STATUSES:
                match = ident
    known = _newest_first(known)
    # Every marked issue of ours was read: the list is complete.
    return match, known, known != asked, False


def _open_listed_issue() -> str | None:
    """The first open rotation issue in the open-status lists, else None: the
    fallback of a search at its cap (HOS-595 review, round 25).

    One `issue list` per open status, read backlog, todo, active: the order
    work moves in, so an issue moved forward during the read is in a list read
    after it. One moved backward during the read can be in none; that race is
    why the search, one read, comes first. A row is judged as a hit is
    (`_is_ours`, and the status asked for). A row without identifier, status or
    description, or with a status other than the one asked for, raises: a
    partial read taken as "no match" would file a duplicate. A list at
    LIST_LIMIT, the cap `issue list` shares with search, with no match raises
    too, for the reason a capped search did.
    """
    full = []
    for status in OPEN_STATUSES:
        rows = run_lific(["issue", "list", "-p", ISSUE_PROJECT, "-s", status,
                          "--limit", str(LIST_LIMIT)])
        if not isinstance(rows, list):
            raise LificFailed(f"lific issue list -s {status} did not return a list")
        for row in rows:
            if (not isinstance(row, dict)
                    or not all(isinstance(row.get(key), str)
                               for key in ("identifier", "status", "description"))
                    or row["status"] != status):
                raise LificFailed(f"lific issue list -s {status} returned a row this check "
                                  f"cannot judge: {str(row)[:120]}")
            if _is_ours(row):
                return row["identifier"]
        if len(rows) >= LIST_LIMIT:
            full.append(status)
    if full:
        raise LificFailed(f"lific search and the {', '.join(full)} list each returned their cap "
                          f"of {LIST_LIMIT} with no open issue of ours; an issue past a cap "
                          f"cannot be seen, and the duplicate check refuses")
    return None


def _marked_issues() -> tuple[list[str], bool]:
    """One `lific search` for ISSUE_MARKER in ISSUE_PROJECT: (the identifiers
    of its issue hits, in lific's order and once each; True when the search
    returned SEARCH_LIMIT hits, its cap).

    Contract, MEASURED 2026-12-11 on a scratch database, lific 3.0.0: a JSON
    list of hits, each with id, identifier, project_id, result_type, snippet
    and title, and no status. result_type is "issue", "page" (identifier
    HOS-DOC-N) or "comment" (identifier of the issue the comment is on, title
    ""); only "issue" is kept, since a quoted marker in a page or a comment
    makes nothing an issue of ours. The marker matched the same hits with or
    without quotes and its colon. A hit this function cannot judge raises: a
    partial read taken as "no match" would file a duplicate (round 17).

    When no document holds every word of the marker, lific answers with
    partial matches instead, ranked by relevance, each hit carrying
    "partial_match": true; a full match carries no partial_match key, and the
    two are not mixed (MEASURED 2026-12-11, scratch database, no marked issue
    and 510 issues holding "Filed" and "by": 500 hits, every one partial; the
    same database plus one marked issue: 1 hit, no partial_match key). A
    partial answer therefore means no issue carries the marker: it returns no
    identifier and is not capped. Taken as hits, those 500 filled the cap and
    the first rotation issue could never be filed (HOS-595 review, round 22).
    A partial_match that is not a bool, or partial and full hits mixed, raises.
    """
    hits = run_lific(["search", ISSUE_MARKER, "-p", ISSUE_PROJECT,
                      "--limit", str(SEARCH_LIMIT)])
    if not isinstance(hits, list):
        raise LificFailed("lific search did not return a list")
    partial = []
    for hit in hits:
        flag = hit.get("partial_match", False) if isinstance(hit, dict) else None
        if not isinstance(flag, bool):
            raise LificFailed(f"lific search returned a hit with no readable "
                              f"partial_match: {str(hit)[:120]}")
        partial.append(flag)
    if any(partial):
        if not all(partial):
            raise LificFailed("lific search mixed partial and full matches; the "
                              "duplicate check cannot tell which hits carry the marker")
        return [], False
    idents: list[str] = []
    for hit in hits:
        if not isinstance(hit.get("result_type"), str):
            raise LificFailed(f"lific search returned a hit with no result_type: "
                              f"{str(hit)[:120]}")
        if hit["result_type"] != "issue":
            continue
        ident = hit.get("identifier")
        if not isinstance(ident, str) or not ident:
            raise LificFailed(f"lific search returned an issue hit with no identifier: "
                              f"{str(hit)[:120]}")
        if ident not in idents:
            idents.append(ident)
    return idents, len(hits) >= SEARCH_LIMIT


def issue_body(n: int, date: str, seed: str, picked: list[str],
               current: dict[str, str]) -> str:
    lines = [ISSUE_SOURCE, "",
             f"{ISSUE_MARKER}{ISSUE_MARKER_TAIL}{n}, {date}, selection seed {seed}.", ""]
    lines += [f"- `{rel}` {current[rel][:12]}" for rel in picked]
    lines += ["", "To do: audit each artifact and record it with "
              ".venv/bin/python scripts/audit-rotation.py --record PATH: --verdict clean, "
              "--verdict fixed --note \"...\", or --verdict open with one "
              "--finding \"SUMMARY|SEVERITY|MINUTES\" per finding. A finding is "
              "fixed, not filed (development-standards). List what was recorded "
              "as a comment here."]
    return "\n".join(lines)


def file_issue(entries: dict[str, dict], current: dict[str, str], n: int, *,
               seed: str | None, dry_run: bool, as_json: bool) -> int:
    # Filing writes the live tracker and must obey HELM's freeze, which only
    # HELM's checkout holds: refused outside the main clone (exit 2). A dry run
    # writes nothing and may run from a yard, but cannot see the freeze there.
    if not dry_run:
        require_main_clone(__file__)
    not_helm = "not HELM's checkout"
    try:
        # This script's own checkout, never ROOT: ROOT can follow WORKSPACE_ROOT.
        in_helm = is_main_clone(Path(__file__).resolve().parent.parent)
    except CloneGuardError as exc:
        in_helm = False
        not_helm = f"the clone guard could not decide: {exc}"

    # One clock reading for the whole run (main() loaded .env already).
    today = _today()
    seed = seed or today

    def fail(message: str) -> int:
        print(f"{RED}{message}{RESET}", file=sys.stderr)
        if as_json:
            print(json.dumps({"failed": message}, indent=2))
        return 3

    # Checked before any early exit (the freeze, nothing to audit), in dry and
    # real runs alike: the tracker database (the file exists, and lific's
    # config names it, by tracker_db) and the audit-rotation store (resolved,
    # read-only: data_write_dir below creates it only in a real run that
    # files). Neither runs lific (HOS-595 review, round 10).
    try:
        db_path = tracker_db()
    except LificFailed as exc:
        return fail(str(exc))
    try:
        state_path = data_path("runtime:audit-rotation/state")
        data_path("runtime:audit-rotation/tmp")
    except DataPathError as exc:
        return fail(f"this data repository has no audit-rotation store: {exc}")

    # A dry run, which is the installer's preflight, also runs lific itself
    # before those exits: its version (require_lific_version), then the
    # read-only duplicate check (the identifiers this command filed, or the
    # marker search when they are lost), the reads the weekly run makes.
    # So an old lific, or one that cannot serve the database, refuses the
    # install with exit 3 even on a frozen or empty week. Never in a real run:
    # a frozen week must not fail because lific is down (HOS-595 review).
    dry_existing: str | None = None
    if dry_run:
        try:
            require_lific_version()
            dry_existing, _known, _changed, _pending = open_rotation_issue(state_path)
        except LificFailed as exc:
            return fail(str(exc))

    if not in_helm and not dry_run:
        # HOS-614, item 7: a real run files into the live tracker and must read
        # HELM's freeze; when the clone guard cannot decide, it files nothing.
        return fail(f"freeze not checked ({not_helm}); a real run files nothing")
    held = held_today(today) if in_helm else None
    if not in_helm:
        print(f"{YELLOW}freeze not checked ({not_helm}); "
              f"config/automation-hold.json is read from HELM's checkout{RESET}",
              file=sys.stderr)
    if held:
        if as_json:
            print(json.dumps({"held": held}, indent=2))
        else:
            print(f"HELD: {held}")
        return 0

    picked = [rel for rel, _why in select(entries, current, n, seed=seed)]
    result: dict = {"created": None, "open": None, "paths": picked,
                    "dry_run": dry_run}
    if not in_helm:
        result["freeze"] = f"not checked ({not_helm})"

    def emit() -> None:
        if as_json:
            print(json.dumps(result, indent=2))

    if not picked:
        if not as_json:
            print("nothing to audit")
        emit()
        return 0

    create = ["issue", "create", "-p", ISSUE_PROJECT, "-s", "backlog",
              "--title", f"{ISSUE_TITLE_PREFIX} {today}: {len(picked)} artifacts",
              "--description", issue_body(n, today, seed, picked, current)]

    if dry_run:
        # Read-only, done above: the state is read where it is, the lock is not taken.
        existing = dry_existing
    else:
        import fcntl
        import time

        try:
            lock_dir = data_write_dir("runtime:audit-rotation/tmp")
            state_dir = data_write_dir("runtime:audit-rotation/state")
            lock = (lock_dir / LOCK_FILE).open("a", encoding="utf-8")
        except DataPathError as exc:
            return fail(f"this data repository has no audit-rotation store: {exc}")
        except OSError as exc:
            return fail(f"cannot open the audit-rotation lock: {exc}")
        try:
            # Bounded: a second run waits for the first to file, then finds its
            # issue open; a holder that never lets go ends this run with exit 3
            # instead of hanging the weekly unit (HOS-595 review).
            deadline = time.monotonic() + LOCK_WAIT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return fail(f"the audit-rotation lock is still held after "
                                    f"{LOCK_WAIT}s; another run is stuck, nothing filed")
                    time.sleep(LOCK_POLL)
            try:
                # HOS-614, item 7: the freeze read before a lock wait of up to
                # LOCK_WAIT seconds is read again once the lock is held, so a
                # freeze set meanwhile holds this run before the create.
                held = held_today(today)
                if held:
                    if as_json:
                        print(json.dumps({"held": held}, indent=2))
                    else:
                        print(f"HELD: {held}")
                    return 0
                db = lific_db_identity()
                require_lific_version()
                existing, known, changed, pending = open_rotation_issue(state_dir)
                if existing and changed:
                    # The list learned something (an identifier dropped, or the
                    # search found ours): write it, so the next run asks it.
                    # A pending mark the search has not resolved stays
                    # (HOS-595 review, round 29).
                    try:
                        record_issues(state_dir, known, today, db, pending=pending)
                    except OSError as exc:
                        print(f"{YELLOW}could not record {existing} in {state_dir}: "
                              f"{exc}{RESET}", file=sys.stderr)
                if not existing:
                    # Marked pending BEFORE the create: a create whose record
                    # then fails leaves a pending state, which counts as lost,
                    # so the next run searches and finds the issue instead of
                    # trusting a list that lacks it (HOS-595 review, round 25).
                    # A pending mark that cannot be written files nothing.
                    try:
                        record_issues(state_dir, known, today, db, pending=True)
                    except OSError as exc:
                        return fail(f"cannot write {state_dir / STATE_FILE} before filing: "
                                    f"{exc}; nothing filed")
                    created = run_lific(create)
                    ident = created.get("identifier") if isinstance(created, dict) else None
                    from scripts.utils.dossier import TASK_RE

                    if not isinstance(ident, str) or not TASK_RE.fullmatch(ident):
                        return fail(f"lific issue create answered no issue identifier "
                                    f"({ident!r}); check the tracker before running again")
                    result["created"] = ident
                    try:
                        record_issues(state_dir, [*known, ident], today, db)
                    except OSError as exc:
                        # Filed but not recorded: say which issue exists, so
                        # nobody files it again by hand. The state stays
                        # pending, so the marker search finds it next week.
                        message = (f"filed {ident} but could not record it in "
                                   f"{state_dir}: {exc}")
                        print(f"{RED}{message}{RESET}", file=sys.stderr)
                        if as_json:
                            result["failed"] = message
                            print(json.dumps(result, indent=2))
                        else:
                            print(f"created: {ident}")
                        return 3
            except LificFailed as exc:
                return fail(str(exc))
        finally:
            lock.close()

    if existing:
        # The open issue lists its own week; this run's selection is not it.
        # Both keys: `paths` keeps the brief's contract {created, open, paths,
        # dry_run}, `selection` names the same list as this run's, not the issue's.
        result["open"] = existing
        result["selection"] = list(picked)
        if not as_json:
            print(f"open: {existing}")
        emit()
        return 0

    if not as_json:
        for rel in picked:
            print(rel)
    if dry_run:
        result["argv"] = ["lific", *create, "--db", str(db_path), "--json"]
        if not as_json:
            print("open: none")
            print("dry run, would run:")
            print(json.dumps(result["argv"], indent=2))
    elif not as_json:
        print(f"created: {result['created']}")
    emit()
    return 0


# ============================================================
# CLI
# ============================================================

def refuse(reason: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"refused": reason}, indent=2))
    else:
        print(f"{RED}{BOLD}REFUSED{RESET} {reason}", file=sys.stderr)
    return 2


def render_status(entries: dict[str, dict], current: dict[str, str]) -> None:
    done = verified(entries, current)
    total = len(current)
    pct = 100.0 * len(done) / total
    stale = sorted(set(entries) - set(current))

    bar_width = 40
    filled = round(bar_width * len(done) / total)
    bar = "#" * filled + "-" * (bar_width - filled)

    print(f"{BOLD}audit rotation{RESET}")
    print(f"  {CYAN}[{bar}]{RESET} {pct:.1f}%")
    print(f"  {len(done)} of {total} auditable artifacts carry a verdict "
          f"against their CURRENT bytes")
    print(f"  {total - len(done)} in the queue")
    if stale:
        print(f"  {GRAY}{len(stale)} ledger entries name a path that is gone; "
              f"they are ignored, not counted{RESET}")


def parse_finding(raw: str) -> dict:
    """`"summary|severity|minutes"` -> a finding dict.

    Three fields, all required. A finding with no estimate cannot be scheduled
    and a finding with no severity cannot be ordered, so both are refused at the
    point of entry rather than defaulted into something plausible.
    """
    parts = [part.strip() for part in raw.split("|")]
    if len(parts) != 3:
        raise ValueError(f"expected 'summary|severity|minutes', got {raw!r}")
    summary, severity, minutes = parts
    if not summary:
        raise ValueError("a finding needs a summary")
    if severity not in SEVERITIES:
        raise ValueError(f"severity must be one of {SEVERITIES}, got {severity!r}")
    if not minutes.isdigit() or int(minutes) < 1:
        raise ValueError(f"minutes must be a positive whole number, got {minutes!r}")
    return {"summary": summary, "severity": severity,
            "estimate_minutes": int(minutes)}


def render_report(findings: list[tuple[str, dict]], queue: int, total: int) -> None:
    """The daily digest: what is broken, and roughly how long it takes to fix."""
    if not findings:
        print(f"{GREEN}Nothing open. {total - queue} of {total} artifacts carry a "
              f"verdict against their current bytes.{RESET}")
        return

    minutes = total_minutes(findings)
    hours, rest = divmod(minutes, 60)
    duration = f"{hours}h {rest}m" if hours else f"{rest}m"

    print(f"{BOLD}open findings{RESET}  {len(findings)} across "
          f"{len({rel for rel, _ in findings})} artifact(s), "
          f"about {CYAN}{duration}{RESET} of work")
    print(f"{GRAY}estimates are what the auditor wrote down, not a derived "
          f"figure{RESET}\n")

    current_file = None
    for rel, finding in findings:
        if rel != current_file:
            print(f"  {BOLD}{rel}{RESET}")
            current_file = rel
        colour = {"high": RED, "medium": YELLOW, "low": GRAY}[finding["severity"]]
        print(f"    {colour}{finding['severity']:6s}{RESET} "
              f"{finding['estimate_minutes']:>4d}m  {finding['summary']}")
    print(f"\n{YELLOW}Nothing here is fixed by recording it. Approve a night "
          f"batch to have the work done:{RESET}")
    print("  .venv/bin/python scripts/audit-rotation.py --report   # this list")
    print("  .venv/bin/python scripts/night-repair.py --approve     # approve a batch")
    print("  .venv/bin/python scripts/night-repair.py --run         # run it, by hand; no timer starts it")


def main() -> int:
    # Before anything resolves a data root: a HEADING_OS_DATA set only in .env
    # would otherwise read the ledger from the default root and file into the
    # .env one (HOS-595 review). load_env fills only what is absent, so a value
    # the process already has wins, and under the timer that includes whatever
    # the systemd user manager carries (the unit inherits its environment); the
    # installer's preflight runs with the manager's values for that reason.
    # ValueError covers a .env that is not UTF-8 (UnicodeDecodeError) and a
    # value with a NUL in it, which os.environ refuses (HOS-595 review, round 25).
    try:
        load_env()
    except (OSError, ValueError) as exc:
        print(f"{RED}cannot read .env: {exc}{RESET}", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", action="store_true", help="coverage of the rotation")
    ap.add_argument("--report", action="store_true",
                    help="the daily digest of open findings and their estimates")
    ap.add_argument("--notify", action="store_true",
                    help="send the digest to the operator's own sink")
    ap.add_argument("--finding", action="append", default=[],
                    metavar="SUMMARY|SEVERITY|MINUTES",
                    help="one finding; repeatable; required with --verdict open")
    ap.add_argument("--select", type=int, metavar="N",
                    help="print the next N artifacts to audit")
    ap.add_argument("--record", metavar="PATH", help="record a verdict for one artifact")
    ap.add_argument("--verdict", choices=VERDICTS, help="required with --record")
    ap.add_argument("--note", default="", help="one line about what was found")
    ap.add_argument("--seed", default=None,
                    help="selection seed; defaults to today's date")
    ap.add_argument("--file-issue", type=int, metavar="N",
                    help="file the next N artifacts as one Lific backlog issue "
                         "(Source: MAINTENANCE), unless one is still open")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --file-issue: select and check, print the create "
                         "command, create nothing")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    if args.file_issue is not None:
        clash = [flag for flag, on in (
            ("--select", args.select is not None), ("--record", bool(args.record)),
            ("--status", args.status), ("--report", args.report),
            ("--notify", args.notify), ("--verdict", args.verdict is not None),
            ("--finding", bool(args.finding)), ("--note", bool(args.note))) if on]
        if clash:
            print(f"{RED}--file-issue cannot be combined with "
                  f"{', '.join(clash)}{RESET}", file=sys.stderr)
            return 2
        if args.file_issue < 1:
            print(f"{RED}--file-issue needs a positive count{RESET}", file=sys.stderr)
            return 2
    elif args.dry_run:
        print(f"{RED}--dry-run is only for --file-issue{RESET}", file=sys.stderr)
        return 2

    if args.file_issue is not None:
        # HOS-614, item 8: --file-issue lists the artifacts of ROOT, which
        # follows WORKSPACE_ROOT; another tree's inventory would be filed under
        # this checkout's freeze. Both readings are compared, as night-repair.py's
        # _require_own_helm does, since a WORKSPACE_ROOT only .env sets moves
        # get_workspace_root() after load_env.
        try:
            own = Path(__file__).resolve().parent.parent
        except (OSError, RuntimeError) as exc:
            print(f"{RED}--file-issue: this script's own checkout cannot be resolved ({exc}); "
                  f"nothing is filed.{RESET}", file=sys.stderr)
            return 2
        for label, root in (("WORKSPACE_ROOT as the process started", ROOT),
                            ("WORKSPACE_ROOT after .env", get_workspace_root())):
            try:
                # Review round 1, 1:2: a symlink loop raises RuntimeError, the filesystem OSError.
                same = root.resolve() == own
            except (OSError, RuntimeError) as exc:
                print(f"{RED}--file-issue: {label} names {root}, which cannot be resolved ({exc}), so it "
                      f"cannot be shown to be this script's own checkout {own}. Unset WORKSPACE_ROOT, "
                      f"or run the script in that tree.{RESET}", file=sys.stderr)
                return 2
            if not same:
                print(f"{RED}--file-issue: {label} names {root}, not this script's own checkout "
                      f"{own}. Unset WORKSPACE_ROOT, or run the script in that tree.{RESET}",
                      file=sys.stderr)
                return 2
    try:
        current = inventory(ROOT)
        entries = load_ledger(data_path("audit-rotation-ledger"))
    except (Unreadable, DataPathError, DataRootError) as exc:
        # A registry that cannot place the ledger, or a HEADING_OS_DATA that
        # names no directory, refuses in one line like an unreadable ledger
        # (HOS-595 review, round 28).
        return refuse(str(exc), as_json=args.json)

    if len(current) < MIN_INVENTORY:
        return refuse(f"inventory holds {len(current)} artifacts, below the floor "
                      f"of {MIN_INVENTORY}; a coverage number over this would be "
                      f"a claim about a tree that was not read",
                      as_json=args.json)

    if args.file_issue is not None:
        return file_issue(entries, current, args.file_issue, seed=args.seed,
                          dry_run=args.dry_run, as_json=args.json)

    if args.record:
        if not args.verdict:
            print(f"{RED}--record needs --verdict{RESET}", file=sys.stderr)
            return 2
        if args.record not in current:
            print(f"{RED}{args.record} is not an auditable artifact in this tree"
                  f"{RESET}", file=sys.stderr)
            return 2
        try:
            findings = [parse_finding(raw) for raw in args.finding]
        except ValueError as exc:
            print(f"{RED}{exc}{RESET}", file=sys.stderr)
            return 2
        if args.verdict == "open" and not findings:
            print(f"{RED}--verdict open needs at least one --finding; an open "
                  f"verdict with nothing open is a file marked broken with no "
                  f"way to know what to fix{RESET}", file=sys.stderr)
            return 2
        if args.verdict != "open" and findings:
            print(f"{RED}--finding is only for --verdict open; a finding "
                  f"recorded beside a closed verdict would never be reported "
                  f"and never be fixed{RESET}", file=sys.stderr)
            return 2

        entries[args.record] = {
            "sha256": current[args.record],
            "date": _today(),
            "verdict": args.verdict,
            "note": args.note,
            "findings": findings,
        }
        save_ledger(data_path("audit-rotation-ledger"), entries)
        print(f"{GREEN}recorded{RESET} {args.record} -> {args.verdict}"
              + (f" ({len(findings)} open finding(s), "
                 f"{sum(f['estimate_minutes'] for f in findings)}m estimated)"
                 if findings else ""))
        return 0

    if args.notify:
        # The same dated freeze the night pass reads. A digest is not a repair,
        # but it is still the automation speaking on its own initiative, and the
        # operator said nothing runs. One file governs both. Only HELM's
        # checkout holds that freeze, so --notify is refused elsewhere (exit 2),
        # as --file-issue is: a yard sent the digest past a freeze it cannot see
        # (HOS-595 review, round 28).
        require_main_clone(__file__)
        _held = held_today(_today())
        if _held:
            print(f"{YELLOW}HELD{RESET} {_held}", file=sys.stderr)
            return 0

        findings = open_findings(entries, current)
        if not findings:
            print(f"{GRAY}nothing open; no notification sent{RESET}")
            return 0
        minutes = total_minutes(findings)
        hours, rest = divmod(minutes, 60)
        duration = f"{hours}h {rest}m" if hours else f"{rest}m"
        lines = [f"Rotation: {len(findings)} open finding(s), about {duration}."]
        for rel, finding in findings[:10]:
            lines.append(f"- [{finding.get('severity')}] {rel}: "
                         f"{finding.get('summary')} "
                         f"(~{finding.get('estimate_minutes')}m)")
        if len(findings) > 10:
            lines.append(f"...and {len(findings) - 10} more.")
        lines.append("Approve tonight: scripts/night-repair.py --approve")

        # The operator's OWN sink. `.claude/rules/lethal-trifecta.md` exempts a
        # message that can only reach the person who already holds the data;
        # `telegram_notify` refuses any recipient outside that allowlist, so
        # this cannot become an outbound send by editing a caller.
        from scripts.utils.telegram_notify import notify, own_targets

        targets = own_targets()
        if not targets:
            print(f"{YELLOW}no own notification sink configured; printing "
                  f"instead{RESET}")
            print("\n".join(lines))
            return 0
        sent = notify(sorted(targets)[0], "\n".join(lines))
        print(f"{GREEN if sent else RED}notification "
              f"{'sent' if sent else 'FAILED'}{RESET}")
        return 0 if sent else 1

    if args.report:
        findings = open_findings(entries, current)
        done = verified(entries, current)
        if args.json:
            print(json.dumps({
                "open": [{"path": rel, **finding} for rel, finding in findings],
                "total_minutes": total_minutes(findings),
                "verified": len(done), "total": len(current)}, indent=2))
            return 0
        render_report(findings, len(current) - len(done), len(current))
        return 0

    if args.select is not None:
        if args.select < 1:
            print(f"{RED}--select needs a positive count{RESET}", file=sys.stderr)
            return 2
        picked = select(entries, current, args.select,
                        seed=args.seed or _today())
        if args.json:
            print(json.dumps({"selected": [{"path": p, "why": w} for p, w in picked]},
                             indent=2))
            return 0
        if not picked:
            print(f"{GREEN}nothing in the queue: every artifact carries a verdict "
                  f"against its current bytes.{RESET}")
            return 0
        print(f"{BOLD}next {len(picked)} artifact(s) to audit{RESET}")
        for rel, why in picked:
            print(f"  {CYAN}{rel}{RESET}  {GRAY}({why}){RESET}")
        print(f"\n{YELLOW}Audit them, then record each one:{RESET}")
        print(f"  .venv/bin/python scripts/audit-rotation.py --record <path> "
              f"--verdict clean|fixed --note \"...\"")
        return 0

    if args.json:
        done = verified(entries, current)
        print(json.dumps({"total": len(current), "verified": len(done),
                          "queue": len(current) - len(done),
                          "percent": round(100.0 * len(done) / len(current), 1)},
                         indent=2))
        return 0

    render_status(entries, current)
    return 0


if __name__ == "__main__":
    sys.exit(main())
