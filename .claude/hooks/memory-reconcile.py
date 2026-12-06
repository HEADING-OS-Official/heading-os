#!/usr/bin/env python3
"""SessionStart hook + CLI: reconcile the native harness memory store with the
canonical data-root auto-memory.

RETIRED 2026-12-03 (HOS-472): registered in no platform settings template any
more. Sessions load the shared store through autoMemoryDirectory, and this
hook's two-way copy resurrected deleted or renamed records. The file is kept for
`scripts/memory.py reconcile` CLI use; the memory index itself is now held to
its contract by `.claude/hooks/memory-index-contract.py`.

Why this exists
---------------
Claude Code's native file-memory feature loads `MEMORY.md` + individual memories
from `~/.claude/projects/<cwd-hash>/memory/` -- a store keyed to the session's
LAUNCH DIRECTORY. The same data is reached from several launch directories (the
main engine clone and each yard), each of which hashes to a DIFFERENT native
store. A memory written or seeded under one is invisible from the others, so a
fresh session could load an empty or stale store (symptom: wrong name, missing
facts).

The canonical, durable home for memory is DATA: `<data-root>/auto-memory/` (lives in
the data repo, survives, indexed by memory-index). The native per-launch store is a
runtime cache. This hook keeps the two in sync, both directions, newest-wins, at every
SessionStart -- so whatever directory a session launches from, its native store is
seeded from canonical, and any memory written during a session is persisted back to
canonical for the next launch (from any path).

No symlinks (CEO directive): the bridge is an explicit per-clone reconcile, not a
filesystem link. Deletions are NOT propagated (a file present on only one side is
copied to the other, never deleted) -- this fails safe against accidental mass-loss;
prune a retired memory on both sides by hand.

Hook mode syncs only with a data root that is a git repository root (`.git`
exists) and already holds `auto-memory/`; otherwise it prints one line and
creates nothing (HOS-371: a session on an empty scratch data root was seeded with
every native memory, and a newer file there could travel back into the live store).
NOT covered: a scratch data root that is itself a git clone or linked worktree of
a data repository and holds `auto-memory/` passes both checks and still syncs; the
gate cannot tell such a clone from the live data repository.

Two sessions launched from different directories both fire this hook, and BY DESIGN
each syncs a DIFFERENT native store against the SAME canonical one, so the canonical
side has two concurrent writers. Serialisation and per-file atomicity are therefore
part of the fail-safe promise above, not an optimisation: see `_canonical_lock` and
`_copy_atomic`.

Usage:
    # SessionStart hook (reads hook JSON on stdin; resolves native store from
    # transcript_path, canonical from get_data_root()):
    python3 .claude/hooks/memory-reconcile.py

    # CLI (explicit dirs -- used for one-off cutover seeding and tests):
    python3 .claude/hooks/memory-reconcile.py --native DIR --canonical DIR [--quiet]
"""
import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

# `checkpoint_paths`, when this clone has it. Located by walking for
# `scripts/utils/` rather than counting parents, the same way
# `checkpoint-inject.py` does, so a copy of this hook shipped inside a plugin
# bundle finds the copy bundled beside it.
#
# OPTIONAL on purpose. A hook that cannot import a helper must still reconcile
# the two stores: booting a session on a stale memory store is the loss this
# file exists to prevent, and an ImportError is not a reason to accept it. So
# `_CP` stays None, `_canonical_lock` degrades to a no-op, and one line goes to
# stderr saying the sync is unserialised. Loud degradation, never a silent one.
_CP = None
for _candidate in [Path(__file__).resolve().parent, *Path(__file__).resolve().parents]:
    if (_candidate / "scripts" / "utils" / "checkpoint_paths.py").is_file():
        sys.path.insert(0, str(_candidate))
        try:
            from scripts.utils import checkpoint_paths as _CP  # noqa: E402
        except Exception as _exc:  # noqa: BLE001 - reported, never fatal
            print(f"[memory-reconcile] checkpoint_paths unavailable ({_exc}); "
                  f"the two-way sync is not serialised", file=sys.stderr)
        break


def _lock_path(canonical: Path) -> Path:
    """Where two racing sessions meet, keyed by the store they SHARE.

    Keyed on the canonical directory and never on the native one, because the
    native store is what differs between the racers: two sessions launched
    from two checkouts sync two native stores against one canonical
    `auto-memory`. A lock keyed on the native side would hand each session its
    own lock and serialise nothing.

    The sidecar lives in the runtime store's `tmp` kind, which the data
    repository ignores, rather than beside the store it guards: either spot
    beside it (`auto-memory.lock`, or a dotfile inside `auto-memory/`) puts an
    untracked file inside a git-tracked tree. A digest of the resolved canonical
    path is the shared name, so two sessions pointed at one store agree.
    """
    try:
        key = str(canonical.resolve())
    except OSError:  # pragma: no cover - resolve() is non-strict; belt and braces
        key = str(canonical)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    # Moved out of `~/.claude/state/` on 2026-09-25 (HOS-5 § 7). It may raise
    # `DataPathError`; `_canonical_lock` degrades on that as on a missing helper.
    from scripts.utils.data_path import data_write_dir
    return data_write_dir("runtime:scratch/tmp") / f"memory-reconcile-{digest}.lock"


@contextlib.contextmanager
def _canonical_lock(canonical: Path):
    """Serialise one whole reconcile pass over the canonical store.

    `_copy_atomic` makes each WRITE indivisible, which is a DIFFERENT guarantee
    from making a read and its following write indivisible. The loop in
    `reconcile` reads both sides, compares mtimes, and only then copies; two
    sessions overlapping in that span can each decide against the other's
    half-applied state, and nothing errors when they do.

    Bounded and degrading, never blocking: `file_lock` waits a couple of seconds,
    then proceeds unlocked with a line on stderr. A SessionStart hook that waits
    forever is worse than one that races.

    Found by the 2026-08-31 hooks audit (reasoned from the code, not measured).
    """
    if _CP is None:
        yield False
        return
    try:
        lock = _lock_path(canonical)
    except (ImportError, RuntimeError) as exc:  # DataPathError is a RuntimeError
        print(f"memory-reconcile: no lock location ({exc}); reconciling unlocked",
              file=sys.stderr)
        yield False
        return
    with _CP.file_lock(lock, label="memory-reconcile") as held:
        yield held


def _copy_atomic(src: Path, dst: Path) -> None:
    """`shutil.copy2` semantics, minus the window where `dst` is half a file.

    copy2 TRUNCATES the destination and then streams into it, so for the length
    of that stream a concurrent reader sees a short file, and a reader fast
    enough sees an empty one. This hook IS that reader: the loop below compares
    `fa.read_bytes()` against `fb.read_bytes()` and resolves any difference by
    mtime, so a truncated read is not merely a bad read. It is content, and it
    can win the comparison, because copy2 stamps the source's mtime only after
    the stream finishes.

    MEASURED 2026-08-31 in a scratch sandbox, one writer process looping the copy
    while this process read the destination, on a 4000-byte file (the shape of a
    real memory: 248 of them, largest 18713 bytes). With copy2, 224456 of 566664
    reads returned a size other than 4000 and the smallest was 0, an entirely
    empty store entry. With the copy below, 0 of 420183.

    Copy to a sibling the `*.md` glob cannot see, then `os.replace`, which is
    atomic within a directory. A reader holds either the whole old file or the
    whole new one. mtime and mode both survive: copy2 stamps them onto the
    temporary and a rename does not touch them, so the tie rule in `reconcile`
    reads exactly what it read before.
    """
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        # Clean up the orphan, then re-raise: the caller's per-entry handler
        # reports the failure and syncs the remaining files. Only the cleanup
        # error is suppressed, never the one that brought us here.
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def reconcile(dir_a: Path, dir_b: Path) -> tuple[int, int]:
    """Bidirectional newest-wins sync of *.md between two memory dirs.

    Returns (a_updated, b_updated). `_copy_atomic` preserves mtime so newest-wins
    is stable across repeated runs (an unchanged pair never re-copies). Deletions
    are never propagated.

    An EXACT mtime tie between two differing files goes to `dir_b`, which main()
    always passes as the canonical data-root store. A tie is not a race between
    two edits: a memory edited natively during a session carries the wall clock
    of that edit and is strictly newer. The tie arises when a pair copy2 seeded
    from one mtime then diverged WITHOUT the clock moving, which is what an
    access-metadata bump does by design (see scripts/utils/memory_touch.py --
    it restores mtime so a bump cannot masquerade as a content edit). Resolving
    that toward the durable store keeps the bump; resolving it toward the
    per-launch cache would discard the counter at every SessionStart.
    """
    dir_a.mkdir(parents=True, exist_ok=True)
    dir_b.mkdir(parents=True, exist_ok=True)
    names = {p.name for p in dir_a.glob("*.md")} | {p.name for p in dir_b.glob("*.md")}
    a_upd = b_upd = 0
    for name in sorted(names):
        fa, fb = dir_a / name, dir_b / name
        # Per-entry, not per-run. One unreadable file, a directory that happens
        # to end in `.md`, or a file that vanishes between exists() and
        # read_bytes() used to raise straight out of this loop; main() caught it
        # once and returned, so a single bad entry left every REMAINING memory
        # unsynced. Found by the 2026-08-23 audit. Skipping the entry and
        # continuing syncs the other N-1; failing the run syncs none of them.
        try:
            if fa.exists() and not fb.exists():
                _copy_atomic(fa, fb)
                b_upd += 1
            elif fb.exists() and not fa.exists():
                _copy_atomic(fb, fa)
                a_upd += 1
            else:
                if fa.read_bytes() == fb.read_bytes():
                    continue
                if fa.stat().st_mtime > fb.stat().st_mtime:
                    _copy_atomic(fa, fb)
                    b_upd += 1
                else:
                    _copy_atomic(fb, fa)
                    a_upd += 1
        except OSError as exc:
            print(f"[memory-reconcile] skipped {name}: {exc}", file=sys.stderr)
    return a_upd, b_upd


def _native_from_hook(data: dict) -> Path | None:
    """Resolve the native harness memory dir from SessionStart hook input.

    Prefer transcript_path (authoritative: its parent IS the project dir). Fall back
    to deriving the project-hash from cwd the way Claude Code does (each '/' and '.'
    in the absolute path becomes '-').

    The fallback is POSIX-only, and says so rather than guessing. On Windows
    `Path(cwd).resolve()` yields `C:\\Users\\...`: the backslashes and the drive
    colon are not covered by the two replacements, so the computed slug never
    matched a real store and the hook reconciled against an invented directory,
    creating it. Found by the 2026-08-23 audit.

    Returning None is the right answer there, not a repaired guess. The caller
    already treats None as "nothing to reconcile" and exits 0, and the correct
    Windows slug format is not something this file can verify. transcript_path
    is present in practice, so the fallback is the rare path either way.
    """
    # `isinstance`, not truthiness. A payload field is whatever the sender put
    # there, and `Path()` raises TypeError on anything that is not a string or
    # os.PathLike. MEASURED 2026-08-31 against the live hook: `{"transcript_path":
    # 3}` exited 1 with `TypeError: expected str, bytes or os.PathLike object,
    # not int`, and `[1]`, `{"a": 1}` and `true` each did the same with their own
    # type name. This call sat OUTSIDE main()'s try, so the SessionStart hook died
    # with a traceback. `[]` and `{}` slipped past the old truthiness test only
    # because they are falsy, which is luck rather than a guard.
    #
    # The malformed-payload sweep of the day fed only top-level non-object
    # payloads, so a wrong FIELD type was covered nowhere. That is why this
    # survived the 2026-08-23 sweep. Since the 2026-09-21 test-suite split not
    # even the top-level half is checked any more, so the isinstance guard
    # below is the whole defence and has to stay.
    tp = data.get("transcript_path")
    if isinstance(tp, str) and tp:
        return Path(tp).expanduser().parent / "memory"

    # One owner for the harness project-slug rule, and it returns None off
    # POSIX rather than guessing a Windows form nobody here can verify.
    # The raw string, not a Path: off POSIX `Path()` raises before the
    # resolver can refuse.
    #
    # Read off the module-level `_CP` rather than imported here, so a clone
    # without `scripts/utils/checkpoint_paths.py` refuses in the same place as
    # the lock does instead of raising ImportError out of this function.
    if _CP is None:
        print("[memory-reconcile] no usable transcript_path and no slug "
              "resolver on this clone; skipping rather than guessing a store "
              "path", file=sys.stderr)
        return None
    project = _CP.transcript_dir(data.get("cwd") or os.getcwd())
    if project is None:
        print("[memory-reconcile] no transcript_path and the cwd-slug fallback is "
              "POSIX-only; skipping rather than guessing a store path",
              file=sys.stderr)
        return None
    return project / "memory"


def main() -> int:
    ap = argparse.ArgumentParser(description="Reconcile native harness memory with canonical data auto-memory.")
    ap.add_argument("--native", help="native harness memory dir (CLI mode)")
    ap.add_argument("--canonical", help="canonical data auto-memory dir (CLI mode)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if bool(args.native) != bool(args.canonical):
        # Half a CLI invocation used to fall through to HOOK mode: the directory
        # the operator named was discarded without a word, stdin was read (empty
        # during a cutover, so `{}`), and the two LIVE stores were reconciled
        # instead. `--quiet` then suppressed the summary, so nothing at all was
        # printed about what had been touched. The docstring advertises CLI mode
        # for "one-off cutover seeding and tests" - the two situations where
        # operating on the live stores is most damaging.
        ap.error("--native and --canonical must be given together")

    if args.native and args.canonical:
        native = Path(args.native).expanduser()
        canonical = Path(args.canonical).expanduser()
    else:
        # Hook mode: read SessionStart JSON on stdin.
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except (json.JSONDecodeError, ValueError):
            data = {}
        # A payload that is valid JSON but not an object still reaches `.get`.
        # `[]`, `"x"`, `3` and `null` all parse, then raise an uncaught
        # AttributeError. Swept 2026-08-23 across every stdin hook: six crashed
        # on all four shapes. Same defect checkpoint-inject.py fixed on
        # 2026-08-20; the sweep is how the rest were found.
        if not isinstance(data, dict):
            data = {}
        # Inside the try, not above it. Resolving the native store reads a
        # payload field this file does not control, and until 2026-08-31 the
        # only guarded half of the resolve was the data root.
        try:
            native = _native_from_hook(data)
            from scripts.utils.paths import data_root_is_demo
            from scripts.utils.workspace import get_data_root
            if data_root_is_demo():
                # No data repository: `get_data_root()` falls through to the
                # sentinel `<workspace_root>/examples` inside the public engine
                # tree, and private memory must never be written there.
                print("[memory-reconcile] no data repository; refusing to write "
                      "private memory into the engine tree.", file=sys.stderr)
                return 0
            # data-path-equivalence: do-not-convert. Read by
            # `scripts/dev/data-path-equivalence.py` (`DO_NOT_CONVERT`).
            # STILL A LITERAL, on purpose: `data_path("auto-memory")` cannot
            # answer on a data root with no registry file, which a pull-only
            # service-host clone is. MEASURED 2026-09-20 (yard hos5-phase3-hooks): converted,
            # the hook reconciled NOTHING on such a root and exited 0. Move it
            # only once every overlay carries a registry.
            canonical = get_data_root() / "auto-memory"
        except Exception as e:  # never break the session over a memory sync
            # "store resolve", not "data-root resolve": the try now also covers
            # the native side, and naming only the data root would send the
            # reader to the wrong half.
            print(f"[memory-reconcile] store resolve failed: {e}", file=sys.stderr)
            return 0
        if native is None:
            return 0
        # HOS-371: sync only with a data repository that already holds its
        # store. A scratch root (HEADING_OS_DATA pointed at an empty directory)
        # used to be seeded with every native memory, and a newer file in it
        # travelled back into the native store and from there into the live
        # one. Returns before the lock, so a refusal creates nothing.
        root = canonical.parent
        try:
            is_store = (root / ".git").exists() and canonical.is_dir()
        except OSError as e:
            print(f"[memory-reconcile] data-root check failed: {e}", file=sys.stderr)
            return 0
        if not is_store:
            print(f"[memory-reconcile] {root} is not a data repository with an "
                  f"auto-memory store; not syncing", file=sys.stderr)
            return 0

    try:
        with _canonical_lock(canonical):
            a_upd, b_upd = reconcile(native, canonical)
    except OSError as e:
        print(f"[memory-reconcile] failed: {e}", file=sys.stderr)
        return 0

    if not args.quiet and (a_upd or b_upd):
        print(f"[memory-reconcile] native +{a_upd}, canonical +{b_upd}  "
              f"({native} <-> {canonical})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
