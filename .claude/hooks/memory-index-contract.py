#!/usr/bin/env python3
"""PostToolUse + SessionStart hook, and CLI: hold the memory index to its contract.

Why this exists
---------------
Claude Code tells every session to append a one-line pointer to `MEMORY.md` for
each memory it writes, and it loads only the first 200 lines or 25 KB of that
index at session start. A written rule asking sessions to keep the index a
short router did not hold: the index regrew pointer by pointer toward the
load limit (HOS-472, operator decision 2026-12-03). So the contract is held by
code instead.

What it does
------------
Every line of the index that is a top-level pointer, `- [Title](file.md)`
followed by anything, is moved verbatim out of the index and appended to
`MEMORY-catalog.md` beside it, which is not loaded at session start. A line
already present in the catalog (whole-line compare) is not appended twice.
Every other index line stays byte-for-byte, in order. The catalog is written
first and the index second, each atomically, so a crash between the two can
only duplicate a pointer, never lose one. Just before the index is replaced it
is read again, and a pass whose index changed in the meantime writes nothing to
it (HOS-570): the pointer lines wait for the next pass, and the catalog takes no
line twice. It never deletes or renames a memory file and writes no file but
the catalog and the index.

Where it acts
-------------
Only on the store `<data-root>/auto-memory`, and only when the data root is a
git repository root (`.git` exists) and the store is a directory; with no data
repository (the demo sentinel) it does nothing. The same gate as the retired
`.claude/hooks/memory-reconcile.py` (HOS-371), so a scratch data root is never
written.

Usage:
    # PostToolUse (Write|Edit|MultiEdit): acts when tool_input.file_path is the index.
    # SessionStart (startup): acts on every invocation.
    python3 .claude/hooks/memory-index-contract.py

    # CLI: one pass on DIR; the gate applies to DIR's parent the same way.
    python3 .claude/hooks/memory-index-contract.py --store DIR
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

INDEX_NAME = "MEMORY.md"
CATALOG_NAME = "MEMORY-catalog.md"
CATALOG_HEADER = ("<!-- Catalog of memory pointers moved out of MEMORY.md by "
                  ".claude/hooks/memory-index-contract.py; not loaded at session start. -->")

# A top-level pointer: no indent, a dash, a bracketed title, and a link to a
# bare `*.md` file name (no directory). Anything may follow on the line.
# Matched on each line's DECODED TEXT, so `\s` keeps its Unicode meaning (a
# U+00A0 inside a link target is whitespace, and that line stays), while the
# file is read and written as BYTES, so every kept and moved line stays
# byte-identical, its own line ending included (review findings, 2026-12-04:
# a text read translated CRLF to LF; a bytes pattern then moved a U+00A0 line).
POINTER_RE = re.compile(r"^- \[[^\]\n]+\]\([^/()\s]+\.md\)")


def _is_pointer(line: bytes) -> bool:
    """Whether one raw line is a pointer, judged on its UTF-8 text.

    `surrogateescape` keeps an undecodable byte as a non-matching character
    rather than raising, and the decision never feeds back into the bytes.
    """
    return bool(POINTER_RE.match(line.decode("utf-8", errors="surrogateescape")))

# `checkpoint_paths`, found by walking for `scripts/utils/` the way
# `memory-reconcile.py` does, so a copy of this hook finds the clone it sits in.
_CP = None
for _candidate in [Path(__file__).resolve().parent, *Path(__file__).resolve().parents]:
    if (_candidate / "scripts" / "utils" / "checkpoint_paths.py").is_file():
        sys.path.insert(0, str(_candidate))
        try:
            from scripts.utils import checkpoint_paths as _CP  # noqa: E402
        except Exception as _exc:  # noqa: BLE001 - reported, never fatal
            print(f"[memory-index-contract] checkpoint_paths unavailable ({_exc}); "
                  f"no pass runs without its lock", file=sys.stderr)
        break


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError as exc:
            print(f"[memory-index-contract] could not remove {tmp.name}: {exc}",
                  file=sys.stderr)
        raise


def enforce(store: Path) -> int | None:
    """One pass over `store`; returns how many pointer lines left the index.

    None when the index changed between this pass's read and its write: the
    pass then leaves the index as the other writer made it.
    """
    index = store / INDEX_NAME
    if not index.is_file():
        return 0
    raw = index.read_bytes()
    # Split on LF only, keeping it, so a CRLF line keeps its CR as its own byte.
    lines = raw.split(b"\n")
    lines = [ln + b"\n" for ln in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    moved = [ln for ln in lines if _is_pointer(ln)]
    if not moved:
        return 0
    kept = [ln for ln in lines if not _is_pointer(ln)]

    catalog = store / CATALOG_NAME
    cat = (catalog.read_bytes() if catalog.is_file()
           else CATALOG_HEADER.encode("utf-8") + b"\n")
    present = {ln.rstrip(b"\r") for ln in cat.split(b"\n")}
    additions = []
    for ln in moved:
        bare = ln.rstrip(b"\n").rstrip(b"\r")
        if bare in present:
            continue
        present.add(bare)
        # Verbatim, ending included; only a last line with no ending gets one.
        additions.append(ln if ln.endswith(b"\n") else ln + b"\n")
    if additions:
        if cat and not cat.endswith(b"\n"):
            cat += b"\n"
        _write_atomic(catalog, cat + b"".join(additions))
    # Read again just before the replace (HOS-570). The harness's own Write and
    # Edit take no lock this hook can share, so a line another session wrote
    # after the read above would be replaced by this pass's older copy. This
    # narrows the gap to the lines between this check and the replace; it does
    # not close it.
    try:
        unchanged = index.read_bytes() == raw
    except OSError as exc:
        _skip(f"MEMORY.md could not be read again before the write ({exc})")
        return None
    if not unchanged:
        _skip("MEMORY.md changed while the pass was running, so its newer content is not overwritten")
        return None
    _write_atomic(index, b"".join(kept))
    return len(moved)


def _lock_path(store: Path) -> Path:
    try:
        key = str(store.resolve())
    except OSError:  # pragma: no cover - resolve() is non-strict
        key = str(store)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    from scripts.utils.data_path import data_write_dir
    return data_write_dir("runtime:scratch/tmp") / f"memory-index-contract-{digest}.lock"


def _skip(why: str) -> None:
    print(f"[memory-index-contract] pass skipped: {why}; the pointer lines stay in "
          f"MEMORY.md for the next pass", file=sys.stderr)


def _locked_enforce(store: Path) -> int | None:
    """One pass under the lock, or None when the lock is not held.

    Never unlocked (review finding, 2026-12-04): two overlapping passes can each
    read the index, and the older one would then write its stale snapshot over
    a pointer the newer one just moved, losing it. A skipped pass loses
    nothing, because every pointer it would have moved is still in the index.
    """
    if _CP is None:
        _skip("checkpoint_paths could not be imported, so there is no lock")
        return None
    try:
        lock = _lock_path(store)
    except (ImportError, RuntimeError) as exc:  # DataPathError is a RuntimeError
        _skip(f"no lock location ({exc})")
        return None
    with _CP.file_lock(lock, label="memory-index-contract") as held:
        if not held:
            _skip("the lock is held by another pass or could not be taken")
            return None
        return enforce(store)


def _gate(store: Path) -> bool:
    """True when `store` sits in a data repository root and is a directory."""
    root = store.parent
    if not ((root / ".git").exists() and store.is_dir()):
        print(f"[memory-index-contract] {root} is not a data repository with an "
              f"auto-memory store; not acting", file=sys.stderr)
        return False
    return True


def _live_store() -> Path | None:
    from scripts.utils.paths import data_root_is_demo
    from scripts.utils.workspace import get_data_root
    if data_root_is_demo():
        return None
    # data-path-equivalence: do-not-convert. Read by
    # `scripts/dev/data-path-equivalence.py` (`DO_NOT_CONVERT`).
    # STILL A LITERAL, on purpose, as in `memory-reconcile.py`:
    # `data_path("auto-memory")` cannot answer on a data root with no registry
    # file, which a pull-only service-host clone is.
    return get_data_root() / "auto-memory"


def _same_file(a: str, b: Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == b.resolve()
    except (OSError, RuntimeError) as exc:
        print(f"[memory-index-contract] could not resolve {a}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Move memory pointer lines out of MEMORY.md.")
    ap.add_argument("--store", help="the auto-memory directory to act on (CLI mode)")
    args = ap.parse_args()

    if args.store:
        store = Path(args.store).expanduser()
        if not _gate(store):
            print(0)
            return 0
        count = _locked_enforce(store)
        print("skipped" if count is None else count)
        return 0

    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    event = data.get("hook_event_name") or "SessionStart"

    store = _live_store()
    if store is None:
        print("[memory-index-contract] no data repository; not acting", file=sys.stderr)
        return 0
    if not _gate(store):
        return 0
    if event == "PostToolUse":
        tool_input = data.get("tool_input")
        path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        if not isinstance(path, str) or not _same_file(path, store / INDEX_NAME):
            return 0

    count = _locked_enforce(store)
    if count:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": (f"{count} memory pointer(s) moved from MEMORY.md to "
                                  f"MEMORY-catalog.md; each record stays in its own file."),
        }}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - a hook never breaks the session
        print(f"[memory-index-contract] failed: {exc}", file=sys.stderr)
        sys.exit(0)
