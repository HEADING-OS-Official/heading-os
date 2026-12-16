#!/usr/bin/env python3
"""What a push will actually send from HISTORY, as opposed to what is on disk now.

THE DEFECT THIS MODULE EXISTS FOR. Every wall in `scripts/push-all.py` decided
what to inspect from the PRESENT state of the clone -- the working tree, the
index, and a two-endpoint `origin/main..HEAD` diff -- and then read the bytes
back off the disk. A push does not send the present state. It sends every object
the commits carry, including the version of a file that an intermediate commit
introduced and a later edit removed. MEASURED on a real repository with a real
bare remote, 2026-08-29:

  a secret committed with `--no-verify`, then wiped from the working tree
    -> the wall listed the file, read the CLEANED bytes off the disk,
       "No secrets detected.", exit 0, and the push shipped the commit.
  commit A adds the secret, commit B removes it, both unpushed
    -> the two-endpoint diff nets to nothing, the file was not even listed,
       exit 0, and the push shipped commit A.
  control: the same secret sitting in the working tree
    -> refused, so the harness was measuring something.

The first case is the exact scenario `content_scan`'s own docstring claims to
cover: "a bypassed commit is still caught before anything leaves the machine".
It was not.

`git rev-list <base>..HEAD | git diff-tree --stdin -r -z -m --root --no-renames`
is the primitive: one process, every commit in the range, and for each changed
entry both the path and the destination blob.

`git rev-list --objects` was the first choice and it is WRONG here, measured
2026-08-29. It prints each object ONCE, with ONE of its paths, because it walks
reachability rather than change. Two byte-identical files at
`docs/note.md` and `outputs/operations/note.md`, both added and then removed in  # leak-guard: ok (history: the 2026-08-29 reproduction's files)
the range, produced exactly one line naming only `docs/note.md` -- so the
routing wall, which judges by PATH, would never have seen the private one. The
blob SETS the two commands produce are identical (verified on this repository:
28 and 28, no difference either way); only the path coverage differs, and the
path is half the question.

`-m` makes a merge diff against each parent, `--root` makes the first commit of
a fresh repository diff against the empty tree, and `--no-renames` is explicit
so a rename can never emit the two-path record this parser does not read.

Nothing here reads the working tree. A caller that needs the present state keeps
using `engine_guard.repo_carried_paths`; the two answers are different questions
and a push wall needs BOTH.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE = "origin/main"


class HistoryUnavailable(RuntimeError):
    """git could not report the unpushed objects. NOT the same as "there are none".

    The distinction is the whole reason this is an exception rather than an empty
    list. A wall that reads a broken git environment as "nothing to inspect"
    fails OPEN precisely when it cannot see, which is the failure mode every
    other gate in this workspace has already been fixed for once.
    """


@dataclass(frozen=True)
class HistoryBlob:
    """One (path, blob) pair the push will send. `sha` is the BLOB, not a commit."""

    rel: str
    sha: str


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                          check=False)


def has_base(root: Path, base: str = DEFAULT_BASE) -> bool:
    """True when *base* resolves. What an unresolved base means is the caller's
    decision: `unpushed_blobs` then walks the whole history, the two
    `published_*` readers below excuse nothing."""
    return _git(root, "rev-parse", "--verify", "-q", base).returncode == 0


def unpushed_blobs(root: Path, base: str = DEFAULT_BASE) -> list[HistoryBlob]:
    """Every (path, blob) reachable from HEAD and not from *base*, deduplicated.

    Returns `[]` when HEAD does not resolve: nothing is committed, so a push can
    carry no history, and the caller's working-tree coverage is the whole
    answer. When HEAD resolves and *base* does not (a first push to a new
    remote, a remote added and not yet fetched, or a `git rev-parse` that
    failed), the push carries the WHOLE history, so every commit reachable from
    HEAD is walked. Until HOS-548 (2026-12-08) that case returned `[]` as well,
    and a file committed and deleted again left the machine unread.

    Paths are POSIX and repo-relative. `-z` is load-bearing for the same reason
    `engine_guard.repo_carried_paths` needs it: without it git C-quotes any path
    holding a non-ASCII byte, and this is a bilingual workspace where
    `docs/докум.md` is an ordinary filename. Decoding is surrogate-escape rather
    than the locale, so the bytes survive the round trip back into git.

    Only the DESTINATION blob of each change is taken. A blob that is new to the
    range appears as the destination of some change in the range by definition;
    a blob that only ever appears as a SOURCE came from *base*, which means it is
    already pushed and taking it would refuse a backup over published history
    forever.
    """
    if not has_base(root, "HEAD"):
        return []

    span = f"{base}..HEAD" if has_base(root, base) else "HEAD"
    commits = _git(root, "rev-list", span)
    if commits.returncode != 0:
        raise HistoryUnavailable(
            f"git rev-list failed: "
            f"{commits.stderr.decode('utf-8', 'replace').strip() or 'no message'}")
    if not commits.stdout.strip():
        return []

    walk = subprocess.run(
        ["git", "diff-tree", "-r", "-z", "-m", "--root", "--no-renames",
         "--no-commit-id", "--stdin"],
        cwd=str(root), input=commits.stdout, capture_output=True, check=False)
    if walk.returncode != 0:
        raise HistoryUnavailable(
            f"git diff-tree failed: "
            f"{walk.stderr.decode('utf-8', 'replace').strip() or 'no message'}")

    # The `-z` raw stream alternates: a metadata field beginning with ':', then
    # the NUL-terminated path it describes.
    #   :<srcmode> <dstmode> <srcsha> <dstsha> <status>\0<path>\0
    fields = [f for f in walk.stdout.split(b"\0") if f]
    seen: set[tuple[str, str]] = set()
    out: list[HistoryBlob] = []
    index = 0
    while index + 1 < len(fields):
        meta, raw_path = fields[index], fields[index + 1]
        index += 2
        if not meta.startswith(b":"):
            # Resynchronise rather than mis-pair. A field that is not metadata
            # means the stream is not the shape this parser was written for, and
            # silently pairing the next two would attach a path to the wrong blob.
            index -= 1
            continue
        parts = meta.split(b" ")
        if len(parts) < 5:
            continue
        sha = parts[3].decode("ascii", "replace")
        if set(sha) == {"0"}:          # a deletion has no destination blob
            continue
        rel = raw_path.decode("utf-8", "surrogateescape").replace("\\", "/").lstrip("/")
        if not rel:
            continue
        key = (rel, sha)
        if key in seen:
            continue
        seen.add(key)
        out.append(HistoryBlob(rel=key[0], sha=key[1]))
    return sorted(out, key=lambda b: (b.rel, b.sha))


def unpushed_paths(root: Path, base: str = DEFAULT_BASE) -> list[str]:
    """The distinct paths of `unpushed_blobs`, for a wall that judges by path."""
    return sorted({b.rel for b in unpushed_blobs(root, base)})


ROUTING_MAP_REL = "config/routing-map.yaml"


def published_engine_paths(root: Path, base: str = DEFAULT_BASE) -> frozenset[str]:
    """Paths already PUBLISHED as engine: tracked at *base* AND routed `engine`
    by the routing map *base* itself carried.

    Why a history wall needs it. The walls judge every path in the unpushed range
    by the map at HEAD. When a file leaves the engine, its per-file `engine` rule
    leaves the map with it, so an edit made to that file EARLIER in the same
    unpushed range starts routing private, and the push is refused over a file
    the remote already holds as engine and HEAD no longer carries. MEASURED
    2026-09-25 on the engine's own main: 41 such paths, every one absent from
    HEAD, present at origin/main, `engine` under origin/main's map and `private`
    under HEAD's. Keeping dead rules alive in the map to answer that would undo
    the move one line at a time.

    Why BOTH conditions, and not the map alone. The map at *base* may hold a
    prefix rule, so on its own it would open every NEW path under that prefix:
    a private file added and deleted inside the range, at a path the remote has
    never held, would pass. Requiring the path in *base*'s tree means only a
    path the remote already publishes as engine is excused, and a new path is
    judged by HEAD's map exactly as before.

    Why the base map and not the map of the commit that carried the blob. Only
    *base* is already public. A map that exists only inside the unpushed range
    could add an `engine` rule and remove it again around a private file, and
    trusting it would let that file out.

    What this does NOT excuse: the BYTES. A blob of such a path is still new
    content, so the content wall must read it; the push wall passes this set to
    both walls for that reason. The base map alone decides: the data
    repository's rule file, which could only close a path, is not read since
    HOS-232, and no path it named was ever published. The working tree is not
    touched: a file on disk is judged by HEAD's map alone.

    Fails closed: no *base*, no map at *base*, or a map that does not parse all
    yield fewer paths, never more. A tree git cannot list raises.
    """
    from scripts.utils.workspace import route_by_map, routing_map_from_text

    if not has_base(root, base):
        return frozenset()
    shown = _git(root, "show", f"{base}:{ROUTING_MAP_REL}")
    if shown.returncode != 0:
        return frozenset()
    routing_map = routing_map_from_text(shown.stdout.decode("utf-8", "replace"))

    listed = _git(root, "ls-tree", "-r", "-z", "--name-only", base)
    if listed.returncode != 0:
        raise HistoryUnavailable(
            f"git ls-tree {base} failed: "
            f"{listed.stderr.decode('utf-8', 'replace').strip() or 'no message'}")
    tree = (entry.decode("utf-8", "surrogateescape")
            for entry in listed.stdout.split(b"\0") if entry)
    return frozenset(rel for rel in tree
                     if route_by_map(rel, routing_map) == "engine")


ALLOWLIST_REL = "config/engine-allowlist.yaml"


def history_allowed_paths(root: Path) -> frozenset[str]:
    """History paths the allowlist AT HEAD lets the push send: the `history:`
    entries of HEAD's `config/engine-allowlist.yaml` that HEAD's tree does not
    hold.

    Why a history wall needs it (HOS-494). A path added and renamed inside the
    unpushed range is judged by today's allowlist, which no longer names it,
    and putting the old entry back is refused by `check-engine-only.py` as a
    rule covering no tracked file. MEASURED 2026-12-06 on the engine's main: an
    empty models template added and renamed before its first push refused all
    26 unpushed commits, and no allowlist state let them out.

    Why HEAD and not the commit that carried the blob. The wall already judges
    every path the push carries by HEAD's lists, so an entry in HEAD's file adds
    no authority HEAD's file did not already have. A rule that exists only
    inside the range is never trusted: one commit could add an `engine` rule
    around a private file and a later one remove both (see
    `published_engine_paths`).

    What this does NOT excuse: the BYTES, which the content wall still reads
    (the push wall passes this set to both walls), and a path HEAD's tree
    holds, which is judged by today's lists. A NEVER path or a binary suffix,
    which the content wall cannot read, is never counted; each such entry, or
    one with no path or no reason, is skipped alone.

    Fails closed: no HEAD, no file at HEAD, a parse error, or a missing or
    non-list section all yield an empty set. A tree git cannot list raises.
    """
    import yaml

    from scripts.utils.engine_allowlist import is_never
    from scripts.utils.engine_guard import BINARY_SUFFIXES

    if not has_base(root, "HEAD"):
        return frozenset()
    shown = _git(root, "show", f"HEAD:{ALLOWLIST_REL}")
    if shown.returncode != 0:
        return frozenset()
    try:
        data = yaml.safe_load(shown.stdout.decode("utf-8", "replace"))
    except yaml.YAMLError:
        # Fails closed by design: an unreadable allowlist excuses nothing.
        return frozenset()
    entries = data.get("history") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return frozenset()
    named = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        rel, reason = entry.get("path"), entry.get("reason")
        if not (isinstance(rel, str) and rel.strip()
                and isinstance(reason, str) and reason.strip()):
            continue
        if is_never(rel) or Path(rel).suffix.lower() in BINARY_SUFFIXES:
            continue
        named.add(rel)
    if not named:
        return frozenset()
    listed = _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    if listed.returncode != 0:
        raise HistoryUnavailable(
            f"git ls-tree HEAD failed: "
            f"{listed.stderr.decode('utf-8', 'replace').strip() or 'no message'}")
    tree = {entry.decode("utf-8", "surrogateescape")
            for entry in listed.stdout.split(b"\0") if entry}
    return frozenset(named - tree)


def published_bytes(root: Path, rel: str, base: str = DEFAULT_BASE) -> bytes | None:
    """The bytes of *rel* as *base* holds it, or None when *base* does not hold it.

    For the content wall's history sweep: a token already present in the
    remote's own version of the SAME path is already public, so a history blob
    carrying it publishes nothing new (see `engine_content_scan`). Every failure
    reads as "not published", so the caller excuses less, never more: no *base*,
    a path absent at *base*, and a git error all return None.
    """
    if not has_base(root, base):
        return None
    shown = _git(root, "cat-file", "blob", f"{base}:{rel}")
    if shown.returncode != 0:
        return None
    return shown.stdout


def read_blob(root: Path, sha: str) -> bytes:
    """The bytes of one blob. Raises HistoryUnavailable rather than returning b"".

    An empty file and an unreadable object are different states, and a content
    gate that cannot tell them apart reports the second as clean.
    """
    result = _git(root, "cat-file", "blob", sha)
    if result.returncode != 0:
        raise HistoryUnavailable(
            f"{sha}: cannot read the blob: "
            f"{result.stderr.decode('utf-8', 'replace').strip() or 'git failed'}")
    return result.stdout


def _above(rel: str) -> list[str]:
    """Every directory path above *rel*: `a/b/c` gives `a` and `a/b`."""
    parts = rel.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def generations(blobs) -> list[list[HistoryBlob]]:
    """Split *blobs* into groups that can each be laid out as one tree.

    A scanner that takes file PATHS cannot be handed two versions of one path at
    once, so the history has to be laid out on disk in passes. Grouping by
    repeated path rather than by commit makes the number of passes equal to the
    largest number of versions any single file has in the range -- typically one,
    and two when a file was touched twice. Grouping by commit would have made it
    the commit count, which is unbounded for no gain.

    A path and a directory above it cannot share a group either (HOS-548). `a`
    as a file and `a/b` under it are both legal in one unpushed range, when a
    file became a directory or the reverse, and one tree cannot hold both: the
    layout raised `FileExistsError` or `IsADirectoryError` and every push
    stopped on a traceback. `folders` holds, per group, every directory the
    group's paths sit under.
    """
    groups: list[list[HistoryBlob]] = []
    taken: list[set[str]] = []
    folders: list[set[str]] = []
    for blob in blobs:
        above = _above(blob.rel)
        for group, rels, dirs in zip(groups, taken, folders, strict=True):
            if blob.rel in rels or blob.rel in dirs or not rels.isdisjoint(above):
                continue
            group.append(blob)
            rels.add(blob.rel)
            dirs.update(above)
            break
        else:
            groups.append([blob])
            taken.append({blob.rel})
            folders.append(set(above))
    return groups
