#!/usr/bin/env python3
"""prune-transcripts.py - delete old session transcripts that have a verified archive copy.

Deletes files: a top-level session transcript older than 90 days, and only
after its archive copy decompressed to the same sha256. It never touches the
archive. Opt-in: the operator installs it.

`scripts/archive-transcripts.py` copies each settled transcript into the
archive and promises never to delete a source. That promise stays true: the
deletion lives here, and this tool asks that script for the three things it
owns rather than copying them: which directories are sources (`_sources`),
where a transcript's archive copy lives (`_destination`), and how a size is
printed (`_human`).

What is looked at: entries matching `*.jsonl` directly inside each source
directory. Nothing below a subdirectory is opened or deleted, whatever it is
called, so subagent transcripts and tool results are out of reach.

What is deleted: an entry that is a regular file, whose own modification time
is older than `--days` days, and whose archive copy exists and, decompressed,
has the same sha256 as the entry. Every other old entry is kept and listed
with one reason. A kept entry makes the exit status 1, so a timer's failure
alert tells the operator that an old transcript has no good archive copy.

How it is deleted. A session that resumes appends to its transcript, and
nothing coordinates this tool with that writer, so a check followed by a delete
of the same name can remove bytes the archive never saw. With `--apply` the
transcript is therefore first renamed to `<name>.jsonl.pruning` in its own
directory, one atomic step after which nothing can open it by its name; the
renamed file is hashed, and deleted only when that hash equals the archive
copy's. Otherwise it is put back under its own name and kept. A run that died
in between leaves a `.pruning` file: the next run puts it back under its own
name when that name is free and reports it. A `.pruning` file is never deleted
as found; once back under its own name it is a transcript like any other and
is checked in full before anything happens to it. While one sits beside a file
of its own name, neither is touched and the run reports it.

One run per directory. Two runs at once in one directory (the timer and a run
typed by hand) could each rename, put back or report the other's `.pruning`
file, and a rename replaces a file already under that name. So before anything
in a source directory is read, a run takes an exclusive lock on the directory
itself (`flock` on its own descriptor; no file is created) and holds it until
it has finished there. A dry run takes it too, or it would report a live run's
`.pruning` file as a dead run's. A run that does not get the lock reads and
changes nothing in that directory, lists the directory once as kept, with the
reason `another cleanup run holds this directory` or, when the directory could
not be opened or locked at all, `directory could not be locked`, and goes on to
the next directory.

The limits that remain. A process that already had the transcript open before
the rename keeps writing into the renamed file, and bytes it writes after the
hash are lost with the delete. Closing that needs the writer's cooperation,
which this tool does not have. And the lock binds only runs of this tool: any
other process can still create, rename or write a `.pruning` file, and a file
it puts under that name between this tool's check and its rename is replaced.

It never writes to the archive, never sends anything and never removes a
directory.

Usage:
  python scripts/prune-transcripts.py                 # dry run: list what would go
  python scripts/prune-transcripts.py --apply         # delete
  python scripts/prune-transcripts.py --days 120      # another age, 30 at least
  python scripts/prune-transcripts.py --json          # the result as one JSON object

Exit status: 0 nothing kept; 1 at least one old transcript was kept, or a
source directory was skipped because it could not be locked (dry run included
in both); 2 refused (not the main clone, no data root, `--days` below 30) or
the transcript directories could not be resolved.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
import stat
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.clone_guard import require_main_clone  # noqa: E402
from scripts.utils.workspace import (  # noqa: E402
    DataRootError,
    require_writable_data_root,
)

DEFAULT_DAYS = 90
# A floor on --days: the archive run needs time to copy a transcript, and a
# typo such as `--days 9` must not empty the live directories.
MIN_DAYS = 30
BLOCK = 1024 * 1024
DAY_SECONDS = 86400

MISSING = "archive copy missing"
UNREADABLE = "archive copy unreadable"
DIFFERS = "archive copy differs"
SOURCE_UNREADABLE = "source unreadable"
DELETE_FAILED = "delete failed"
NOT_REGULAR = "not a regular file"
LEFTOVER = "left renamed by an interrupted run"
BUSY = "another cleanup run holds this directory"
LOCK_FAILED = "directory could not be locked"

# The name a transcript carries while it is checked for the last time. It must
# not match `*.jsonl`, or the listing would take it for a transcript.
HOLD_SUFFIX = ".pruning"

UNRESOLVED_LINE = ("prune-transcripts: the transcript directories could not be "
                   "resolved; nothing was deleted")


def _load_archiver():
    """`scripts/archive-transcripts.py`, loaded by path: its name has a hyphen."""
    spec = importlib.util.spec_from_file_location(
        "_prune_archive_transcripts",
        Path(__file__).resolve().parent / "archive-transcripts.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(handle) -> str:
    digest = hashlib.sha256()
    while True:
        block = handle.read(BLOCK)
        if not block:
            return digest.hexdigest()
        digest.update(block)


def _note(path: Path, reason: str, exc: BaseException) -> None:
    print(f"prune-transcripts: {path}: {reason} ({exc})", file=sys.stderr)


def _put_back(hold: Path, path: Path) -> bool:
    """Give a renamed transcript its own name back; False when it stays renamed.

    A hard link and then an unlink, never a rename: a rename would silently
    replace a file a resumed session created under the name in the meantime.
    """
    try:
        os.link(hold, path)
    except OSError as exc:
        _note(hold, f"not put back as {path.name}", exc)
        return False
    try:
        hold.unlink()
    except OSError as exc:
        # The transcript is back under its name; the second name is clutter
        # the next run reports.
        _note(hold, "put back, but the renamed name was not removed", exc)
    return True


def _delete_verified(path: Path, before, archive_sha: str):
    """Delete `path` only as the exact bytes that were verified.

    Returns None when it was deleted, else the reason it is kept.
    """
    hold = path.with_name(path.name + HOLD_SUFFIX)
    if os.path.lexists(hold):
        return LEFTOVER
    try:
        os.rename(path, hold)
    except OSError as exc:
        _note(path, DELETE_FAILED, exc)
        return DELETE_FAILED
    # From here nothing can open the transcript by its own name. Everything
    # below either deletes the renamed file or puts it back.
    reason = None
    try:
        held = hold.lstat()
        if not stat.S_ISREG(held.st_mode) or held.st_ino != before.st_ino:
            reason = DIFFERS
        else:
            with open(hold, "rb") as raw:
                if _sha256(raw) != archive_sha:
                    reason = DIFFERS
    except OSError as exc:
        _note(hold, SOURCE_UNREADABLE, exc)
        reason = SOURCE_UNREADABLE
    if reason is None:
        try:
            hold.unlink()
            return None
        except OSError as exc:
            _note(hold, DELETE_FAILED, exc)
            reason = DELETE_FAILED
    return reason if _put_back(hold, path) else LEFTOVER


def _recover(directory: Path, apply: bool, result: dict) -> None:
    """Put back what an interrupted run left renamed. Deletes nothing."""
    for hold in sorted(directory.glob("*.jsonl" + HOLD_SUFFIX)):
        path = hold.with_name(hold.name[:-len(HOLD_SUFFIX)])
        if os.path.lexists(path):
            # Its own name is taken, by a resumed session or by a hard link a
            # dead run left: which one is the operator's to decide.
            result["kept"].append({"path": str(hold), "reason": LEFTOVER})
            continue
        if apply and not _put_back(hold, path):
            result["kept"].append({"path": str(hold), "reason": LEFTOVER})
            continue
        print(f"prune-transcripts: {hold}: left renamed by an interrupted run; "
              f"{'put back' if apply else 'would be put back'} as {path.name}",
              file=sys.stderr)
        result["restored"].append({"path": str(path), "from": str(hold)})


def prune(*, sources, destination, days, apply, now=None) -> dict:
    """Delete each old top-level transcript whose archive copy verifies.

    `sources` is the list `_sources` returns, `(kind, directory)` pairs, or
    None. `destination` maps a transcript path to its archive path. With
    `apply` false nothing is deleted or renamed, and `deleted` and `restored`
    list what would be.
    """
    result = {"status": "ok", "applied": bool(apply), "days": days,
              "deleted": [], "kept": [], "restored": [], "bytes": 0}
    if sources is None:
        result["status"] = "unresolved"
        return result
    now = time.time() if now is None else now
    limit = days * DAY_SECONDS

    def keep(path: Path, reason: str) -> None:
        result["kept"].append({"path": str(path), "reason": reason})

    def work(directory: Path) -> None:
        _recover(directory, apply, result)
        for path in sorted(directory.glob("*.jsonl")):
            try:
                before = path.lstat()
            except OSError as exc:
                # Gone between the listing and this line: its age is unknown,
                # so it is not a candidate.
                _note(path, "skipped, cannot be examined", exc)
                continue
            if now - before.st_mtime <= limit:
                continue
            if not stat.S_ISREG(before.st_mode):
                keep(path, NOT_REGULAR)
                continue
            if os.path.lexists(path.with_name(path.name + HOLD_SUFFIX)):
                # A renamed leftover sits beside it, already listed by
                # `_recover`. Which of the two is the transcript is the
                # operator's to decide, in a dry run as with `--apply`.
                continue
            try:
                archive = destination(path)
            except OSError as exc:
                _note(path, SOURCE_UNREADABLE, exc)
                keep(path, SOURCE_UNREADABLE)
                continue
            try:
                with open(path, "rb") as raw:
                    source_sha = _sha256(raw)
            except OSError as exc:
                _note(path, SOURCE_UNREADABLE, exc)
                keep(path, SOURCE_UNREADABLE)
                continue
            try:
                with gzip.open(archive, "rb") as packed:
                    archive_sha = _sha256(packed)
            except FileNotFoundError:
                keep(path, MISSING)
                continue
            except (OSError, EOFError, zlib.error) as exc:
                # A cut-short or damaged gzip, a directory in its place, a
                # permission refusal: the copy cannot vouch for the source.
                _note(path, UNREADABLE, exc)
                keep(path, UNREADABLE)
                continue
            if archive_sha != source_sha:
                keep(path, DIFFERS)
                continue
            entry = {"path": str(path), "bytes": before.st_size,
                     "sha256": source_sha, "archive": str(archive)}
            if apply:
                # The hash above chose the candidate; it does not authorise the
                # delete, because the file can change after it.
                reason = _delete_verified(path, before, archive_sha)
                if reason is not None:
                    keep(path if reason != LEFTOVER
                         else path.with_name(path.name + HOLD_SUFFIX), reason)
                    continue
            result["deleted"].append(entry)
            result["bytes"] += entry["bytes"]

    for _kind, directory in sources:
        if not directory.is_dir():
            continue
        # One run per directory, a dry run included: see "One run per
        # directory" in the module docstring. The lock is on the directory's
        # own descriptor and goes when that descriptor is closed.
        try:
            lock = os.open(directory, os.O_RDONLY)
        except OSError as exc:
            _note(directory, LOCK_FAILED, exc)
            keep(directory, LOCK_FAILED)
            continue
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                _note(directory, BUSY, exc)
                keep(directory, BUSY)
                continue
            except OSError as exc:
                _note(directory, LOCK_FAILED, exc)
                keep(directory, LOCK_FAILED)
                continue
            work(directory)
        finally:
            os.close(lock)
    return result


def main(argv=None) -> int:
    # Deleting the operator's files is live work: the main clone only.
    require_main_clone(__file__)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true",
                        help="delete; without it this is a dry run")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, metavar="N",
                        help=f"age in days (default {DEFAULT_DAYS}, {MIN_DAYS} at least)")
    parser.add_argument("--json", action="store_true",
                        help="print the result as one JSON object")
    args = parser.parse_args(argv)
    if args.days < MIN_DAYS:
        parser.error(f"--days must be {MIN_DAYS} or more")

    try:
        data_root = require_writable_data_root()
    except DataRootError as exc:
        print(f"prune-transcripts: {exc}; nothing was deleted", file=sys.stderr)
        return 2

    archiver = _load_archiver()
    result = prune(sources=archiver._sources(data_root),
                   destination=archiver._destination,
                   days=args.days, apply=args.apply)

    if args.json:
        print(json.dumps(result, indent=2))
    if result["status"] == "unresolved":
        print(UNRESOLVED_LINE, file=sys.stderr)
        return 2
    if not args.json:
        verb = "deleted" if args.apply else "would delete"
        print(f"prune-transcripts: {verb} {len(result['deleted'])} file(s), "
              f"{archiver._human(result['bytes'])}; kept {len(result['kept'])}")
        for kept in result["kept"]:
            print(f"  kept {kept['path']}: {kept['reason']}")
        for restored in result["restored"]:
            print(f"  {'put back' if args.apply else 'would put back'} "
                  f"{restored['path']}: {LEFTOVER}")
    return 1 if result["kept"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
