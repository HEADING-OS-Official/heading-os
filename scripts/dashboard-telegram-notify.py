#!/usr/bin/env python3
"""dashboard-telegram notify: timer entrypoint that sends today's morning dashboard to Telegram.

Thin orchestrator (no LLM, no state of its own). On each fire it:
  1. runs `scripts/generate-dashboard.py`, which writes today's
     `morning-dashboard.html` into the dated leaf under the `dashboard`
     registry name,
  2. strips hidden characters from that HTML (scripts/utils/sanitize_text.py)
     and rescans it,
  3. sends the HTML as a Telegram document to the operator's own sink through
     the notifications bot (`telegram_notify.notify_file`), captioned with
     three counts parsed from the generator's stdout.

The operator asked for this delivery, so its absence is a failure: any failure
(generator exit, timeout or spawn error, unreadable file, hidden characters
left after the rewrite, a refused send, no recipient) exits 1 and the oneshot
unit reads `failed`. Each failure with a recipient also sends ONE fixed-label
text line, `Dashboard YYYY-MM-DD not delivered: <label>`, carrying no path,
stderr or exception text; the detail goes only to the local log. This departs
from ops-radar-notify.py, which exits 0 on a failed send.

That line is sent once per day, not once per run (HOS-439), so the unit's wake
retries do not repeat it: the file `last-notice` under the runtime address
`runtime:dashboard-telegram/state` holds `ok` or `failing <YYYY-MM-DD>`. The
line goes out only when the file does not already hold `failing <today>`;
`failing <today>` is written only after the line was delivered, so an
undelivered line is tried again on the next run; a delivered dashboard writes
`ok`. A missing, corrupt or unreadable file counts as `ok`. Every successful
retry still sends the dashboard itself.

The recipient is read from the gitignored engine `.env`, never hardcoded:
    OPS_RADAR_TELEGRAM_TARGET -> ODIN_CADENCE_TELEGRAM_TARGET -> unconfigured (exit 1)

The morning package (HOS-479, bot audit 2026-12-04, rec 12 and rec 2). Routine
lines wait in the morning outbox (`scripts/utils/morning_outbox.py`) and leave
with this run: right before the send the outbox is read and its lines, one
`- <line>` each, are appended to the caption with an `Unpushed: engine N, data
M commits` line (read-only `git rev-list` over both repositories; nothing when
both are zero, `Unpushed: unknown` when either cannot be read). When that does
not fit the 1024-character caption, the file carries the counts and the
unpushed line, and the lines follow as text messages of at most 3500
characters, only after the file was sent, stopping at the first refused one.
Only the entries that went out are removed; a line longer than one message
that went out only in part keeps a count of the characters delivered, and the
next run sends only the rest. A refused file sends no package and keeps every
entry; a failed build sends the package as text. Every
non-dry run ends by recording today's run day in the outbox, then sending the
direct lines that arrived after the package was read. Failure lines never go
through the outbox.

`--dry-run` builds the dashboard into a fresh directory under this checkout's
scratch (kept, its path printed), so the live dashboard directory is never
written, runs steps 1-2, and sends nothing: it prints whether a recipient is
present (never its value), whether it is one of the operator's own targets,
the attachment refusal check, file size, sanitizer counts and the caption. It
neither reads nor writes the notice state, and runs no git: its caption shows
`Unpushed: not read in a dry run` in place of the counts.

Invoked by scripts/templates/systemd/dashboard-telegram.service (daily timer,
08:00 in the configured timezone). By hand, the safe form:
    python3 scripts/dashboard-telegram-notify.py --dry-run
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Workspace import bootstrap (per development-standards.md)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.workspace import get_workspace_root, make_run_clock  # noqa: E402
from scripts.utils.paths import load_env  # noqa: E402
from scripts.utils import morning_outbox, telegram_notify  # noqa: E402
from scripts.utils.paths import DataRootError, get_data_root  # noqa: E402
from scripts.utils.venv_guard import venv_python  # noqa: E402
from scripts.utils.data_path import DataPathError, checkout_scratch_dir, data_path, data_write_dir  # noqa: E402
from scripts.utils.runtime_dir import RuntimeDirError  # noqa: E402
from scripts.utils.sanitize_text import sanitize_report, scan_file  # noqa: E402
from scripts.utils.atomic import atomic_write_text  # noqa: E402
from scripts.utils.sensitivity import publish_refusal  # noqa: E402

GENERATOR = "scripts/generate-dashboard.py"
HTML_NAME = "morning-dashboard.html"
GENERATOR_TIMEOUT = 600

# The generator's own summary lines (scripts/generate-dashboard.py main()).
# A pattern that does not match puts "?" in the caption; it is not a failure.
RED_RE = re.compile(r"CRM: \d+ contacts \((\d+) red")
DEALS_RE = re.compile(r"Pipeline: (\d+) deals")
MEETINGS_RE = re.compile(r"Calendar: (\d+) meetings today")


class Failure(Exception):
    """A run that did not deliver; `label` is the only text that leaves the machine."""

    def __init__(self, label: str) -> None:
        super().__init__(label)
        self.label = label


def _log(msg: str) -> None:
    print(f"[dashboard-telegram-notify] {msg}", file=sys.stderr)


def _count(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(1) if match else "?"


def _caption(day: str, stdout: str) -> str:
    return (f"Dashboard {day}: {_count(RED_RE, stdout)} red contacts, "
            f"{_count(DEALS_RE, stdout)} deals, {_count(MEETINGS_RE, stdout)} meetings today")


def _generate(root: Path, out_dir: Path | None) -> str:
    """Run the generator; return its stdout. `out_dir` is passed only in dry-run."""
    cmd = [str(venv_python()), str(root / GENERATOR)]
    if out_dir is not None:
        cmd += ["--output-dir", str(out_dir)]
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                              timeout=GENERATOR_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        _log(f"generator did not finish in {GENERATOR_TIMEOUT}s: {exc}")
        raise Failure("generator timeout") from exc
    except OSError as exc:
        _log(f"generator could not start ({type(exc).__name__}: {exc})")
        raise Failure("generator could not start") from exc
    if proc.returncode != 0:
        _log(f"generator exited {proc.returncode}: {(proc.stderr or '').strip()[-500:]}")
        raise Failure(f"generator exit {proc.returncode}")
    return proc.stdout or ""


def _clean_html(html_path: Path) -> tuple[int, int]:
    """Strip hidden characters in place; return (removed, replaced). Raises Failure."""
    if not html_path.is_file():
        _log(f"dashboard HTML absent: {html_path}")
        raise Failure("file unreadable")
    try:
        text = html_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _log(f"dashboard HTML unreadable ({type(exc).__name__}: {exc})")
        raise Failure("file unreadable") from exc
    clean, removed, replaced = sanitize_report(text)
    if removed or replaced:
        try:
            atomic_write_text(html_path, clean)
        except OSError as exc:
            _log(f"dashboard HTML could not be rewritten ({type(exc).__name__}: {exc})")
            raise Failure("file unreadable") from exc
        _log(f"hidden characters: {removed} removed, {replaced} replaced")
    try:
        remaining, report = scan_file(html_path)
    except (OSError, UnicodeDecodeError) as exc:
        _log(f"dashboard HTML could not be read back for the scan ({type(exc).__name__}: {exc})")
        raise Failure("file unreadable") from exc
    if remaining:
        _log(f"{remaining} hidden characters remain after the rewrite: {report[:500]}")
        raise Failure("hidden characters remain")
    return removed, replaced


NOTICE_FILE = "last-notice"


def _notice_path() -> Path:
    return data_write_dir("runtime:dashboard-telegram/state") / NOTICE_FILE


def _read_notice() -> str:
    """`ok` or `failing <day>`; a missing, corrupt or unreadable file reads as `ok`."""
    try:
        path = _notice_path()
        if not path.is_file():
            return "ok"
        return path.read_text(encoding="utf-8").strip() or "ok"
    except (DataPathError, RuntimeDirError, OSError, UnicodeDecodeError) as exc:
        _log(f"notice state unreadable, treated as ok ({type(exc).__name__}: {exc})")
        return "ok"


def _write_notice(value: str) -> None:
    try:
        atomic_write_text(_notice_path(), value + "\n")
    except (DataPathError, RuntimeDirError, OSError) as exc:
        _log(f"notice state not written ({type(exc).__name__}: {exc})")


def _report_failure(day: str, recipient: str, label: str, dry_run: bool) -> int:
    line = f"Dashboard {day} not delivered: {label}"
    if dry_run:
        print(line)
        return 1
    _log(line)
    key = f"failing {day}"
    if _read_notice() == key:
        _log("failure already reported today; not notifying again")
        return 1
    if recipient and telegram_notify.notify(recipient, line):
        _write_notice(key)
    else:
        _log("failure line not delivered either (see telegram_notify log)")
    return 1


# ============================================================
# The morning package (HOS-479)
# ============================================================

CAPTION_LIMIT = 1024  # Telegram's limit on a document caption
CHUNK_LIMIT = 3500    # under Telegram's 4096-character text limit
GIT_TIMEOUT = 10


def _unpushed_count(root: Path) -> int | None:
    """Commits on HEAD not yet on its upstream; None when that cannot be read. Read only."""
    try:
        proc = subprocess.run(["git", "-C", str(root), "rev-list", "--count", "@{upstream}..HEAD"],
                              capture_output=True, text=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"unpushed count of {root} not read ({type(exc).__name__}: {exc})")
        return None
    if proc.returncode != 0:
        _log(f"unpushed count of {root} not read: git exited {proc.returncode}: "
             f"{(proc.stderr or '').strip()[:300]}")
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        _log(f"unpushed count of {root} not read: unexpected output {proc.stdout.strip()[:80]!r}")
        return None


def _unpushed_line() -> str:
    """`Unpushed: engine N, data M commits`, "" when both are zero, `Unpushed: unknown` on an error."""
    try:
        engine = _unpushed_count(get_workspace_root())
        data = _unpushed_count(get_data_root())
    except (DataRootError, OSError) as exc:
        _log(f"unpushed counts not read ({type(exc).__name__}: {exc})")
        return "Unpushed: unknown"
    if engine is None or data is None:
        return "Unpushed: unknown"
    if engine == 0 and data == 0:
        return ""
    return f"Unpushed: engine {engine}, data {data} commits"


def _sent_chars(entry: dict) -> int:
    sent = entry.get("sent", 0)
    return sent if isinstance(sent, int) and sent > 0 else 0


def _item(entry: dict) -> str:
    """The entry's package text, `- <line>`, minus the characters an earlier run delivered."""
    return f"- {entry.get('line', '')}"[_sent_chars(entry):]


# One text message: (text, ids it completes, {id: characters delivered once it goes}).
Chunk = tuple[str, list[str], dict[str, int]]


def _chunks(entries: list[dict]) -> list[Chunk]:
    """The package as text messages, split at line boundaries.

    An entry longer than one chunk on its own is cut into pieces. Its id rides
    on the last piece, so it counts as delivered only once every piece went;
    each earlier piece carries the entry's delivered offset, so a refused later
    piece leaves a record of what already went and no piece is sent twice.
    """
    out: list[Chunk] = []
    text, ids = "", []
    for entry in entries:
        item = _item(entry)
        if text and len(text) + 1 + len(item) > CHUNK_LIMIT:
            out.append((text, ids, {}))
            text, ids = "", []
        if len(item) > CHUNK_LIMIT:
            done = _sent_chars(entry)
            pieces = [item[i:i + CHUNK_LIMIT] for i in range(0, len(item), CHUNK_LIMIT)]
            out.extend((piece, [], {entry["id"]: done + k * CHUNK_LIMIT})
                       for k, piece in enumerate(pieces[:-1], 1))
            text, ids = pieces[-1], [entry["id"]]
        else:
            text = f"{text}\n{item}" if text else item
            ids.append(entry["id"])
    if text:
        out.append((text, ids, {}))
    return out


def _send_chunks(recipient: str, chunks: list[Chunk]) -> tuple[list[str], dict[str, int]]:
    """Send in order, stopping at the first refused chunk.

    Returns the ids that went out whole, and the delivered offset of a split
    entry that went out only in part.
    """
    sent: list[str] = []
    progress: dict[str, int] = {}
    for text, ids, offsets in chunks:
        if not telegram_notify.notify(recipient, text):
            _log("morning package chunk not delivered (see telegram_notify log); "
                 "the rest stays for the next run")
            break
        sent.extend(ids)
        progress.update(offsets)
    return sent, progress


def _read_pending(dry_run: bool) -> list[dict]:
    """The outbox entries; [] when they cannot be read (logged). `peek` in dry-run."""
    try:
        return morning_outbox.peek() if dry_run else morning_outbox.pending()
    except Exception as exc:  # noqa: BLE001 - the dashboard goes out without a package
        _log(f"morning outbox not read ({type(exc).__name__}: {exc}); no package this run")
        return []


def _mark_delivered(ids: list[str], progress: dict[str, int] | None = None) -> None:
    if not ids and not progress:
        return
    try:
        morning_outbox.delivered(ids, progress)
    except Exception as exc:  # noqa: BLE001 - entries stay and may go again tomorrow
        _log(f"ERROR: {len(ids)} sent morning entries not removed and {len(progress or {})} "
             f"partial deliveries not recorded ({type(exc).__name__}: {exc}); "
             "they may be sent again at the next run")


def _send_package_text(recipient: str, entries: list[dict], dry_run: bool) -> None:
    """The package as text messages only (no dashboard file to carry it)."""
    chunks = _chunks(entries)
    if dry_run:
        for i, (text, _ids, _offsets) in enumerate(chunks, 1):
            print(f"package chunk {i}:\n{text}")
        return
    if recipient and chunks:
        _mark_delivered(*_send_chunks(recipient, chunks))


def _finish_run(day: str, recipient: str, seen: set[str]) -> None:
    """Step f: record today's run, then send direct lines that arrived after the package was read."""
    try:
        morning_outbox.mark_run(day)
    except Exception as exc:  # noqa: BLE001 - logged; late direct lines then still wait
        _log(f"morning outbox run day not recorded ({type(exc).__name__}: {exc})")
    late = [e for e in _read_pending(False)
            if e.get("late") == "direct" and e.get("id") not in seen]
    if not late:
        return
    if not recipient:
        _log(f"{len(late)} late morning line(s) not sent: no recipient configured")
        return
    _mark_delivered(*_send_chunks(recipient, _chunks(late)))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send today's morning-dashboard HTML to the operator's own Telegram sink.")
    parser.add_argument("--dry-run", action="store_true",
                        help="build into checkout scratch and report; send nothing")
    args = parser.parse_args()

    root = get_workspace_root()
    load_env(root)  # make .env (the recipient variables) visible under systemd too
    today = make_run_clock()().date()
    day = today.strftime("%Y-%m-%d")

    recipient = (os.environ.get("OPS_RADAR_TELEGRAM_TARGET")
                 or os.environ.get("ODIN_CADENCE_TELEGRAM_TARGET")
                 or "")
    if not recipient and not args.dry_run:
        _log("no recipient configured; nothing sent")
        _finish_run(day, recipient, set())
        return 1

    # Ids of the outbox entries this run read (steps b and e); step f sends
    # only the direct entries that arrived after that read.
    seen: set[str] = set()
    rc = _run(args, root, day, recipient, seen)
    if not args.dry_run:
        _finish_run(day, recipient, seen)
    return rc


def _run(args: argparse.Namespace, root: Path, day: str, recipient: str, seen: set[str]) -> int:
    """Steps a to e and g of one run; `main` adds step f. Adds the ids it read to `seen`."""
    try:
        if args.dry_run:
            try:
                out_dir = Path(tempfile.mkdtemp(prefix="dashboard-telegram-dry-",
                                                dir=checkout_scratch_dir()))
            except (DataPathError, OSError) as exc:
                _log(f"dry-run scratch directory unavailable ({type(exc).__name__}: {exc})")
                raise Failure("generator could not start") from exc
            print(f"dry-run output directory: {out_dir}")
            stdout = _generate(root, out_dir)
        else:
            try:
                out_dir = data_path("dashboard") / day
            except DataPathError as exc:
                _log(f"dashboard directory unresolvable ({exc})")
                raise Failure("file unreadable") from exc
            stdout = _generate(root, None)
        html_path = (out_dir / HTML_NAME).resolve()
        removed, replaced = _clean_html(html_path)
    except Failure as failure:
        # Step e: the build failed, so no file carries the package; it goes as text.
        entries = _read_pending(args.dry_run)
        seen.update(e["id"] for e in entries)
        if entries:
            _send_package_text(recipient, entries, args.dry_run)
        return _report_failure(day, recipient, failure.label, args.dry_run)

    # Steps b and c: the package, read right before sending.
    entries = _read_pending(args.dry_run)
    seen.update(e["id"] for e in entries)
    # A dry run reads no git, so a yard's dry run never touches the data repository.
    unpushed = "Unpushed: not read in a dry run" if args.dry_run else _unpushed_line()
    caption = _caption(day, stdout)
    extra = [_item(e) for e in entries] + ([unpushed] if unpushed else [])
    full = f"{caption}\n\n" + "\n".join(extra) if extra else caption
    if len(full) <= CAPTION_LIMIT:
        caption, chunks, in_caption = full, [], [e["id"] for e in entries]
    else:
        caption = f"{caption}\n\n{unpushed}" if unpushed else caption
        chunks, in_caption = _chunks(entries), []

    if args.dry_run:
        own = bool(recipient) and recipient in telegram_notify.own_targets()
        refusal = publish_refusal(html_path)
        try:
            size = html_path.stat().st_size
        except OSError as exc:
            _log(f"dashboard HTML stat failed ({type(exc).__name__}: {exc})")
            return _report_failure(day, recipient, "file unreadable", True)
        print(f"recipient present: {'yes' if recipient else 'no'}")
        print(f"recipient is an own target: {'yes' if own else 'no'}")
        print(f"publish_refusal: {refusal}")
        print(f"file size: {size} bytes")
        print(f"hidden characters: {removed} removed, {replaced} replaced")
        print(f"caption: {caption}")
        for i, (text, _ids, _offsets) in enumerate(chunks, 1):
            print(f"package chunk {i}:\n{text}")
        return 0 if (recipient and own and refusal is None) else 1

    if telegram_notify.notify_file(recipient, str(html_path), caption):
        _log(f"dashboard {day} delivered")
        _write_notice("ok")
        sent, progress = _send_chunks(recipient, chunks)
        _mark_delivered(in_caption + sent, progress)
        return 0
    # Step d: no package text goes out and the outbox keeps every entry.
    _log("notify_file refused or failed (see telegram_notify log)")
    return _report_failure(day, recipient, "send refused", False)


if __name__ == "__main__":
    sys.exit(main())
