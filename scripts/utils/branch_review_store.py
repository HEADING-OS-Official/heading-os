"""branch_review_store - the one reader of the branch-review store, and what blocks a merge.

`scripts/review-branch.py` writes one JSON file per reviewed branch under the
registry name `branch-reviews`; `scripts/herdr-relay.py` reads it before it
relays a merge sentence (HOS-591). Both take the key derivation, the store
reader and the blocking rules from here, so the two never disagree about what a
round says. `scripts/utils/diff_review.py` imports `BLOCKING` and `blocks` back
from this module, for its own callers.

This module imports nothing from `diff_review.py`: the relay loads it, and the
relay has no business importing a model transport.

`read_store` returns None only when the key has no file. A file that cannot be
read, is not JSON, or is not a JSON object raises `StoreUnreadable`, which every
caller deciding a merge treats as a refusal, never as a pass.

HOS-598. One predicate says whether a round failed, `failed`: its `error` is
anything but null. The gate, `check_rounds`, `open_blockers` and
`review-branch.py` all read it, so a hand-edited `"error": ""` is a failed round
everywhere (F11). A blocking finding HELM recorded as contested and checked
(`--record ... --verdict wrong|intended|irrelevant --helm-checked yes`) no longer
blocks (`dismissed`). `coverage_problem` says whether the complete rounds of a
store cover a head from its fork point with the review rules (F5).

HOS-598 review round 7 (HELM's direction): a dismissal reaches only the
finding HELM recorded it on. A later finding that re-raises a dismissed one
blocks until HELM records it too; no match of titles or lines carries a
dismissal to another finding, so no fuzzy rule can clear a blocker HELM never
saw (I2, I3). A whole-branch round no longer starts the open findings afresh
(I4): a blocker leaves only when a round names it fixed from a part that
showed it, or when HELM dismisses it.

HOS-598 review round 8 (I1, HELM's direction): HELM's record of a fix it read
(`--answer FIX --verdict fixed --helm-checked yes`) clears that one blocker too, for the
fixes no part can be shown vouching for (a rename, a deletion, a restored file,
a fix away from the flagged lines); a fixed verdict HELM did not check clears
nothing.

HOS-598 review round 9 (I1, HELM's design): a fixed record names the head HELM
read the fix at (`--head <40-hex sha>`, stored as `checked_head`); a fixed
record with no `checked_head`, or judged with no head, clears nothing. Every
git call here runs under `git_env()`, which `diff_review.py` re-exports.

HOS-598 review round 13 (indices 0 and 1, HELM's design) made a fixed record
clear the finding only at the exact head it names. HOS-611 (decision 5, the
operator's word of 2026-12-13) widens that, as Anthropic's Code Review does:
«later rounds focus on the new changes, without reopening findings that were
already closed». A fixed record also holds at a later head when its
`checked_head` is an ancestor of that head, the finding's file is a file at
`checked_head` (so a padded path naming no real file never holds, round 13
index 0), and `git diff --name-status` between the two names no entry for
that file. The whole file is compared, not the span, so no line number is
mapped across commits. A fix that lived in another file is not followed
(round 13 index 1, accepted by that decision): the later rounds review the
commit that touches it. A git failure, an exception, or no git runner given
means the record does not hold (fail closed).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from scripts.utils.data_path import data_path  # noqa: E402

#: The variables that change what git's diff prints or which paths a pathspec names: GIT_DIFF_OPTS the
#: context and hunk shape (review round 8, N23); the four pathspec ones turn `:(literal)`, `:(exclude)`
#: and `*.md` into other patterns, and GIT_LITERAL_PATHSPECS=1 made every pathspec diff empty, so a round
#: changing code recorded no reviewable file (review round 9, I3).
_GIT_ENV_DROPPED = ("GIT_DIFF_OPTS", "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                    "GIT_ICASE_PATHSPECS")


def git_env() -> dict[str, str]:
    """The environment every git call of the review runs in: this process's, without `_GIT_ENV_DROPPED`."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROPPED}


def file_changed(repo: Path, a: str, b: str, path: str) -> bool:
    """True when `path` differs between commits `a` and `b` in `repo`, at file level, renames not followed.

    Review round 9 (I1). `git diff --quiet` exits 0 for unchanged and 1 for
    changed; anything else raises RuntimeError naming git's exit code and
    stderr, as do OSError and subprocess.TimeoutExpired from the run itself,
    which each caller handles where it calls (K008); so does ValueError, which
    `subprocess` raises for a path holding NUL (review round 11, finding 7).

    Contract (M039, review round 11, finding 18): git-diff(1) of git 2.56.1,
    read 2026-12-12: `--quiet` "Disable all output of the program. Implies
    --exit-code", and `--exit-code` "exits with 1 if there were differences
    and 0 means no differences".
    """
    proc = subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "--no-renames", "--no-ext-diff",
                           "--no-textconv", a, b, "--", f":(literal){path}"],
                          capture_output=True, env=git_env(), timeout=60)
    if proc.returncode not in (0, 1):
        # Review round 11 (finding 4): the path as its repr, so no control character reaches a terminal.
        raise RuntimeError(f"git diff --quiet {a[:12]} {b[:12]} -- {path!r} exited {proc.returncode}: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return proc.returncode == 1


def fix_still_holds(f: dict, head: str | None, repo: Path | None, *,
                    git_run: Callable[..., subprocess.CompletedProcess] | None = None) -> bool:
    """True when the fixed record of `f` holds at the judged `head`.

    It holds only for a finding with no `ambiguous_paths` (review round 10,
    bug 2), a `checked_head` of 40 hex, and `head` and `repo` given. At
    `head == checked_head` it holds with no git call (review round 13).
    HOS-611 (decision 5): it also holds at a later head when `git_run` is
    given and all of these are true, asked through `git_run(*args)` in the main
    clone: `checked_head` is an ancestor of `head`; the finding's file is a
    file at `checked_head`; and `git diff --name-status` between the two names
    no entry for it, neither a change, a deletion nor either side of a rename
    (`_file_untouched`). Anthropic's words: «later rounds focus on the new
    changes, without reopening findings that were already closed». Any other
    git exit, an exception (said on stderr), or `git_run` None means it does
    not hold. Raises nothing.
    """
    checked = f.get("checked_head")
    # Review round 10 (bug 2): a finding whose label named two stored paths is never cleared by a fixed record.
    if "ambiguous_paths" in f:
        return False
    if head is None or repo is None or not isinstance(checked, str) or not SHA40.fullmatch(checked):
        return False
    if SHA40.fullmatch(head) is None:
        return False
    if head == checked:
        return True
    path = f.get("file")
    if git_run is None or not isinstance(path, str) or not path:
        return False
    try:
        return _file_untouched(git_run, checked, head, path)
    except Exception as e:  # noqa: BLE001 - HOS-611: any failure keeps the finding open (fail closed), and is said
        print(f"branch-review store: cannot tell whether {path!r} changed between {checked[:12]} and "
              f"{head[:12]} ({type(e).__name__}: {e}); the fixed record does not hold there", file=sys.stderr)
        return False


def _file_untouched(git_run: Callable[..., subprocess.CompletedProcess], checked: str, head: str,
                    path: str) -> bool:
    """True when `checked` is an ancestor of `head`, `path` a file at `checked`, and no entry since names it.

    Contracts (M039, HOS-611), read in git-merge-base(1) and git-diff(1) and
    MEASURED 2026-12-13 on git 2.56.1 in this repository's history:
    `git merge-base --is-ancestor A B` exits 0 when A is an ancestor of B (or
    B itself), 1 when it is not, 128 for a name that is no commit (measured 0,
    1 and 128). `git ls-tree -r -z --name-only --full-tree <sha>` prints every
    file path of the commit's tree, each NUL-terminated. `git diff
    --name-status -z` prints `<status>NUL<path>NUL` for each entry, and for a
    rename or copy `R<score>NUL<old>NUL<new>NUL` (measured `R100`) or
    `C<score>...`; with `--no-renames` a rename is a `D` of the old path and
    an `A` of the new one (measured). Paths are compared as exact strings,
    never through a pathspec, so no normalisation can match a path git did not
    name. Any exit but 0, or an entry this cannot read, is False; raises what
    `git_run` raises.
    """
    if git_run("merge-base", "--is-ancestor", checked, head).returncode != 0:
        return False
    tree = git_run("ls-tree", "-r", "-z", "--name-only", "--full-tree", checked)
    if tree.returncode != 0 or path not in tree.stdout.split("\0"):
        return False
    proc = git_run("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", checked, head)
    if proc.returncode != 0:
        return False
    fields = proc.stdout.split("\0")
    i = 0
    while i < len(fields) and fields[i]:
        width = 2 if fields[i][:1] in ("R", "C") else 1
        named = fields[i + 1:i + 1 + width]
        if len(named) != width or path in named:
            return False
        i += 1 + width
    # The output ends in NUL, so one empty piece follows the last entry; anything else is not read (fail closed).
    return i == len(fields) - 1

KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BLOCKING = ("bug", "security")
SHA40 = re.compile(r"[0-9a-f]{40}")
#: The verdicts of `review-branch.py --record` that say the finding was no defect
#: of this change; with `helm_checked` true they stop it blocking (HOS-598).
DISMISSING_VERDICTS = ("wrong", "intended", "irrelevant")
#: Review round 8 (I1): the verdict that says HELM read the fix; with `helm_checked` true it clears the blocker.
FIXED_VERDICT = "fixed"


def fork_point(git_run: Callable[..., subprocess.CompletedProcess], head: str) -> str | None:
    """The merge-base of `refs/heads/main` and `head`, asked through `git_run(*args)` in the main clone.

    The one answer to "where does the branch start" that the merge gate and
    `review-branch.py`'s own exit code both use (review round 7, B3: the latter
    took the base it was given, so a narrowed round reported clean). None when
    the two share no history (git exits 1 with nothing on either stream; review
    round 2, N10); raises RuntimeError when git cannot say.

    Contract (M039, review round 9, N8): read 2026-12-12 against git 2.56.1,
    the git-merge-base documentation (without --is-ancestor, status 1 with no
    output when the two commits have no merge base), and run on that git with
    an orphan branch: exit 1, nothing on stdout or stderr.
    """
    proc = git_run("merge-base", "refs/heads/main", head)
    fork = proc.stdout.strip()
    if proc.returncode == 1 and not fork and not proc.stderr.strip():
        return None
    if proc.returncode != 0 or not SHA40.fullmatch(fork):
        raise RuntimeError(f"git merge-base exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return fork


class StoreUnreadable(Exception):
    """A store file exists but cannot be read as a JSON object."""


class StoreMalformed(ValueError):
    """A store file reads as JSON but its rounds do not have the shape a merge decision needs."""


def check_rounds(rounds: object) -> list[dict]:
    """`rounds` itself when every round can be judged, else StoreMalformed naming the first bad one.

    HOS-591 review round 2: `open_blockers` reads a missing `findings` as an
    empty list, so a completed round without the key would read as clean. Every
    round `open_blockers` counts (its `error` empty) must carry `findings` as a
    list of objects, and `resolved`, where present, as a list of strings. The
    merge gate calls this before `open_blockers`; a refusal, never a pass.
    """
    if not isinstance(rounds, list) or not all(isinstance(r, dict) for r in rounds):
        raise StoreMalformed("rounds is not a list of objects")
    for i, r in enumerate(rounds, 1):
        if failed(r):
            continue
        findings = r.get("findings")
        if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
            raise StoreMalformed(f"round {i} has no findings list of objects")
        if "resolved" in r and (not isinstance(r["resolved"], list)
                                or not all(isinstance(k, str) for k in r["resolved"])):
            raise StoreMalformed(f"round {i} has a resolved value that is not a list of strings")
    return rounds


def store_key(branch: str) -> str:
    """The store key of a branch name: every run of other characters becomes one hyphen."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", branch)


def store_path(key: str) -> Path:
    """Where the store file of `key` is read from. Raises ValueError on a key that is not a plain file stem."""
    if not KEY_RE.fullmatch(key) or key in (".", ".."):
        raise ValueError(f"bad store key {key!r}: letters, digits, dot, underscore and hyphen only")
    return data_path("branch-reviews") / f"{key}.json"


def read_store(key: str) -> dict | None:
    """The parsed store of `key`, or None when it has no file.

    Raises StoreUnreadable when the file cannot be read or is not a JSON
    object, and ValueError on a bad key.
    """
    path = store_path(key)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise StoreUnreadable(f"{path}: {type(e).__name__}: {e}") from e
    try:
        state = json.loads(text)
    except json.JSONDecodeError as e:
        raise StoreUnreadable(f"{path}: not JSON: {e}") from e
    if not isinstance(state, dict):
        raise StoreUnreadable(f"{path}: not a JSON object")
    return state


def failed(r: dict) -> bool:
    """True when the round did not complete: its `error` is anything but null (HOS-598, F11)."""
    return r.get("error") is not None


def partial(r: dict) -> bool:
    """True when a round reviewed less than its whole change, so it is no complete round (HOS-617).

    A round records `truncated_added` since HOS-617: True when an ADDED diff
    line was longer than a part could hold and was cut. Such a round is
    partial. A round where only removed or context lines were cut
    (`truncated_context`) reviewed every added line and is complete. A round
    stored before the field existed is partial whenever its `truncated` is
    set, as before; a `truncated_added` that is not exactly False counts as
    True, so a malformed record never passes.
    """
    if "truncated_added" in r:
        return r["truncated_added"] is not False
    return bool(r.get("truncated"))


def blocks(f: dict) -> bool:
    """A bug or security finding the change itself is answerable for; a pre-existing one never blocks."""
    return f.get("severity") in BLOCKING and not f.get("pre_existing")


def dismissed(f: dict, *, head: str | None = None, repo: Path | None = None,
              git_run: Callable[..., subprocess.CompletedProcess] | None = None) -> bool:
    """A finding HELM checked and recorded as no longer blocking at the judged `head` of `repo`.

    No defect of this change (contested and upheld), or fixed: the yard's
    answer FIX, HELM having read the fix at its `checked_head`, and the record
    holding at `head` as `fix_still_holds` judges it (review rounds 8, 9 and
    13; HOS-611): at that exact head, or at a later one whose commits since
    leave the finding's file untouched, asked through `git_run`. With `head`
    None a fixed record clears nothing. A record that contests a finding and
    calls it fixed says two things and clears nothing. Raises nothing.
    """
    if f.get("helm_checked") is not True:
        return False
    if f.get("verdict") == FIXED_VERDICT:
        return f.get("answer") == "FIX" and fix_still_holds(f, head, repo, git_run=git_run)
    return f.get("verdict") in DISMISSING_VERDICTS


#: HOS-598 review round 7 (I8): the most lines one finding may span past its `line`. A reviewer's
#: `end_line` of 1e9 made `lines_of` build a set of a billion lines; `_clean` of `diff_review` clamps
#: what is stored, and this clamps what an older round stored.
MAX_SPAN = 5000


def _span(f: dict) -> tuple[int, int] | None:
    try:
        lo = int(f.get("line"))
        hi = int(f.get("end_line") or lo)
    except (TypeError, ValueError, OverflowError) as e:
        # Review round 9 (N4): said, so HELM learns why no part can ever clear this finding.
        print(f"branch-review store: finding {f.get('file')!r}:{f.get('line')!r} has no usable line span "
              f"(line {f.get('line')!r}, end_line {f.get('end_line')!r}: {type(e).__name__}); no part can "
              f"name it fixed", file=sys.stderr)
        return None
    return lo, min(max(lo, hi), lo + MAX_SPAN)


def lines_of(f: dict) -> frozenset[int]:
    """Every line from a finding's `line` to its `end_line`, at most MAX_SPAN past `line`; empty when it names none."""
    span = _span(f)
    return frozenset(range(span[0], span[1] + 1)) if span else frozenset()


def fkey(f: dict) -> str:
    return f"{f['file']}:{f['line']}:{f['title']}"


def open_blockers(rounds: list[dict], *, head: str | None = None, repo: Path | None = None,
                  include_dismissed: bool = False,
                  git_run: Callable[..., subprocess.CompletedProcess] | None = None) -> list[dict]:
    """Blocking findings no later round resolved and HELM did not dismiss.

    Review round 7 (I4): no round starts the open findings afresh, a
    whole-branch round included, so a blocker survives a merge of main, a
    rebase or `--full` until a round names it fixed from a part that showed it.
    A finding HELM recorded as dismissed is left out unless `include_dismissed`:
    `review-branch.py` still lists it to the reviewer as already reported. Only
    the finding's own record dismisses it (review round 7, HELM's direction).

    A round's `resolved` names each finding it saw fixed by its `round:index`
    address, and removes only that finding (review round 5, D3): two open
    findings can share a file, a stored line and a title. An entry in the old
    `file:line:title` form, which only rounds written before that change hold,
    still removes every open finding with that key.

    Review round 9: a partial round's (`partial`, HOS-617) `resolved` credits nothing (I2), since
    no later round chains from it to show an undo; and a finding is dismissed
    as `dismissed` judges it at `head` (I1), so a fixed record clears nothing
    with `head` None; it clears at its own `checked_head` (review round 13),
    and at a later head only when `git_run` is given and the commits since
    leave the finding's file untouched (HOS-611).
    """
    found: list[tuple[str, dict]] = []
    for rn, r in enumerate(rounds, 1):
        if failed(r):
            continue
        gone = set() if partial(r) else set(r.get("resolved", []))
        found = [(a, f) for a, f in found if a not in gone and fkey(f) not in gone]
        found += [(f"{rn}:{i}", f) for i, f in enumerate(r.get("findings", []), 1) if blocks(f)]
    kept = [f for _, f in found]
    if include_dismissed:
        return kept
    return [f for f in kept if not dismissed(f, head=head, repo=repo, git_run=git_run)]


def coverage_problem(rounds: list[dict], head: str, fork: str) -> str | None:
    """None when the complete rounds review `head` whole, from `fork`, with the review rules; else why not.

    HOS-598, F5. The rounds that count are the last complete whole-branch round
    (`scope` "whole branch", not `partial`, HOS-617) and every complete round after it.
    That round's `base` and `diff_base` must be `fork` (the merge-base of main
    and the head), so a round run with another `--base` covers nothing; each
    later round's `diff_base` must be the head of the complete round before it,
    or, for a second configuration's round at the same head (HOS-600), that
    round's own `diff_base` and `head`;
    every range the chain reviewed (its rounds with one `diff_base` and
    `head`) must have a round carrying `rules: true`, which a round run with a
    configuration that sends no review rules does not (HOS-615); the last
    must have reviewed `head`. Failed rounds are skipped, as everywhere, and so
    are truncated ones after the whole-branch round (review round 8, I2: the
    next round chains from the last complete round, so a partial round is no
    link of the chain; one at the head still fails the last check). A
    counted round whose `base`, `diff_base` or `head` is not a 40-hex sha
    raises StoreMalformed, which the gate refuses (review round 2, N1).
    """
    done = [r for r in rounds if not failed(r)]
    if not done:
        return "no completed review round"
    whole = [i for i, r in enumerate(done) if r.get("scope") == "whole branch" and not partial(r)]
    if not whole:
        return "no complete whole-branch review round"
    # HOS-615 (w319 /code-review max 2): the chain starts at the first of the complete whole-branch rounds that
    # reviewed the same range as the last one (other configurations at the same head), so a sibling round that
    # sends no review rules never pushes the one that did out of the chain. Review round 1 (1:2): a truncated
    # round between them is skipped and the scan goes on (a failed round is not in `done`); it stops at the
    # first complete round that is not such a sibling.
    start = i = whole[-1]
    while i > 0:
        i -= 1
        if partial(done[i]):
            continue
        if i in whole and all(done[i].get(k) == done[whole[-1]].get(k) for k in ("head", "diff_base")):
            start = i
            continue
        break
    chain = [r for r in done[start:] if not partial(r)]
    for r in chain:
        # HOS-598 review round 2 (N1): a missing sha must not compare equal to another missing one.
        if not all(isinstance(r.get(k), str) and SHA40.fullmatch(r[k]) for k in ("base", "diff_base", "head")):
            raise StoreMalformed("a counted round has a base, diff_base or head that is not a 40-hex sha")
    first = chain[0]
    if first.get("base") != fork or first.get("diff_base") != fork:
        return (f"the whole-branch round reviewed from {str(first.get('diff_base'))[:12]}, not from the fork "
                f"point {fork[:12]} of main and the head")
    for prev, r in zip(chain, chain[1:], strict=False):
        # HOS-600: a second configuration's round at the same head reviewed the same range as the round before
        # it (same diff_base, same head), so it is a link of the chain too; the round before it was checked.
        if r.get("head") == prev.get("head") and r.get("diff_base") == prev.get("diff_base"):
            continue
        if r.get("diff_base") != prev.get("head"):
            return (f"a round reviewed from {str(r.get('diff_base'))[:12]}, not from {str(prev.get('head'))[:12]} "
                    f"where the round before it ended")
    # HOS-615 (w319 /code-review max 2): rules per link, not per round. A link is the rounds that reviewed one
    # range (same diff_base and head); one of them run with the review rules covers it, so a second
    # configuration that sends none (panel-vote, sonnet-plain) beside it no longer fails coverage.
    links: dict[tuple, bool] = {}
    for r in chain:
        k = (r.get("diff_base"), r.get("head"))
        links[k] = links.get(k, False) or r.get("rules") is True
    if not all(links.values()):
        return "a range counted was reviewed only without the review rules (or before rounds recorded them)"
    if chain[-1].get("head") != head:
        return f"the last completed review round saw {str(chain[-1].get('head'))[:12]}, not the current head {head[:12]}"
    return None
