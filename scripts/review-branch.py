#!/usr/bin/env python3
"""review-branch.py - review a yard branch before HELM merges it.

HELM runs this on a finished yard branch, before `git merge --no-ff
--no-commit`. It sends the branch's diff against `main`, with the work's stated
intent, to one reviewer configuration from `scripts/utils/diff_review.py`, one
call per part when the diff is split at file boundaries to fit the size limit
(code first, prose last), and prints a summary that opens with the count: how many findings need fixing
before the merge, or, plainly, that nothing does. Every finding carries a file
and a line, a bug or security finding blocks, and nits are capped.

A second run on the same branch reviews only what changed since the head the
last round saw, and tells the reviewer what was already reported so the same
finding is not raised twice; a nit that repeats one from an earlier round
anyway is dropped and counted, unless that earlier one is named fixed in the
same answer. A bug or security finding is never dropped as a repeat (HOS-598
review round 4, C1): a stored duplicate costs HELM one `--record`, a dropped
one can be a defect nobody sees. A dismissal reaches only the finding HELM
recorded it on: a new blocking finding that re-raises a dismissed one blocks
until HELM records it as well (review round 7, HELM's direction; no title or
line match carries a dismissal). Every round after the first, a whole-branch
one included, tells the reviewer what is still open and the earlier nits, and
none starts the open findings afresh (review round 7, I4). An earlier
finding's lines are lines of the head its round reviewed: each one is mapped
on its own to this round's head through `git diff -U0`, giving a set of lines,
before the reviewer is told about them and before any comparison (review
rounds 3 to 5). A part of the diff names an earlier finding fixed only when it
showed one of those lines (`diff_review.shows`: the exact set it displayed,
whether or not its file was split), and the round records that finding by
its `round:index`, so only that finding leaves the open ones (review round 5,
D1 to D3). A round runs from the head of the last complete round (not failed,
not partial; review round 8, I2) only when that round
started at the same fork point of `main`; when the base differs from it (the
branch merged `main`, was rebased, or another `--base` was given), it reviews
the whole branch (D4), and an open blocker stays open unless a part of that
whole-branch diff shows its lines and names it fixed. When that
change holds no reviewable file (only `.lock` or image files, a mode change, a
message-only amend), a round is still recorded for the new head, with no model
call and no finding, so the merge gate can see the head (HOS-598, F4). `--full`
reviews the whole branch again.

The target is a branch name or, to review work already merged, the merge
commit: its second parent is the branch head and the fork point of its two
parents the base. A branch name is always a branch, even when its tip is a
merge of `main` into it.

A finding the reviewer marks pre-existing (there before the branch, neither
introduced nor made reachable by it) is reported and never blocks, unless
one of its lines is a line the branch added since the fork point of `main`
and the head: then the mark is overridden, the finding stored with
`pre_existing_overridden`, and it blocks like any other (HOS-611; Anthropic's
pre-existing means "in the codebase before this PR", and from round 2 on the
reviewer sees only the diff since the last round). After `ROUND_CAP`
reviewed rounds with blocking findings still open, the yard is told to
reconsider its approach rather than patch finding by finding, and a further
round runs only with `--past-cap --keep-approach "<why the approach stays>"`,
on HELM's decision; `--past-cap` alone is then a usage error, and the reason
is stored on the round as `past_cap_reason` (HOS-611, decision 4; Anthropic's
Code Review caps rounds the same way, claude.dev blog 2026-10-15).

After the summary a round prints its non-blocking findings (nits and
pre-existing ones) under "Residues for the issue (not sent to the yard)":
HELM records them on the issue and never briefs them (HOS-611, M016.1 as
rewritten 2026-12-13). `--residues KEY` prints every residue of a stored
review as one markdown list for HELM to post.

A blocking finding stays open until a later round's reviewer names it fixed in
the diff it saw, from a part that showed its lines, or HELM records it
contested and checked (`--record KEY
ROUND:INDEX --answer CONTEST --verdict wrong|intended|irrelevant --helm-checked
yes`, HOS-598), or HELM records it fixed after reading the fix at a head
(`--record KEY ROUND:INDEX --answer FIX --verdict fixed --helm-checked yes
--head <the full sha of the head HELM read the fix at>`, review rounds 8 and 9,
I1). A fixed record clears the finding at the head it names and at every
later head whose commits since leave the finding's file untouched (HOS-611,
decision 5: «later rounds focus on the new changes, without reopening
findings that were already closed»); a commit that changes, deletes or
renames that file opens it again, and it is listed to the reviewer and
printed as open until HELM records it again with the new `--head`; a fixed
record without `--head` clears nothing. A clean round,
incremental or whole, does not clear it. A partial round's resolutions
credit nothing (review round 9, I2). A file longer
than the size limit is split across parts at line boundaries (HOS-598), and a
part's answer that names an earlier finding fixed counts only when that part
showed the finding's lines (review round 2, I2). A round is partial only when
at least one ADDED diff line was longer than the limit and was cut (HOS-617:
the round records `truncated_added` and `truncated_context` beside
`truncated`; a cut removed or context line leaves the round complete): it is never reused,
never the base of the next incremental round, and with nothing blocking it
exits 3. A rerun cuts the same line again; the line is shortened in the
branch, or HELM reviews it by hand and decides.

The stated intent is `--intent-file` (the brief or the master instruction the
yard executed) followed by the branch's own commit messages; without the file,
the commit messages alone.

Rounds are records, kept in the data repository under the registry name
`branch-reviews`, one JSON per branch. Every model call goes to a model of the
named trust list, a Claude model directly and any other through the proxy
(`diff_review.call`). Nothing here is scheduled and nothing
merges: it runs when HELM types it and only reports.

The fate of each finding is recorded by hand, so the reviewer's precision can
be measured later, and the merge gate honours a dismissing or fixed record as
above. A finding is addressed by the store KEY (the stem of its JSON
file in `branch-reviews`, such as `w300-some-branch` or `merge-0123456789ab`),
the round and its position in that round's stored findings, both from 1; no git
resolution. `--findings KEY` lists them as `round:index`. `--record KEY
ROUND:INDEX` sets on that finding the yard's `answer` (FIX, CONTEST, ESCALATE),
the `verdict` (fixed: a real defect, fixed; wrong: the reviewer was wrong;
intended: the behaviour is deliberate; irrelevant: true but beside the point),
`helm_checked` (whether HELM checked the verdict itself), an optional `note`,
`recorded_at`, and, for the verdict fixed only and then required, `checked_head`
from `--head`; recording again overwrites them and prints the old values.
`--verdicts` counts, over every stored branch, how many findings carry a verdict
and how they split. None of the three calls a model or runs a review.

`--security KEY --head SHA --security-verdict clean|findings` records, in that
store file, HELM's reading of the yard's `/security-review` verdict for one
head: `security: {head, verdict, note, recorded_at}`, replacing any earlier one
and printing it (`Replaced: nothing` when there was none). The sha must be 40
lowercase hex and a commit in the main clone, and the key must already have a
store file; each refusal exits 2.

`--code-review KEY --head SHA --code-review-level medium|high|max
--code-review-verdict clean|findings|incomplete` records, the same way and with
the same checks, HELM's reading of its own `/code-review` run on the branch
(HOS-597): `code_review: {head, verdict, note, recorded_at, level, fork,
lane_policy}`. HOS-625: `level` is the run's level, `fork` the fork point of
main and the head (`fork_point`, as the merge gate computes it) and
`lane_policy` the `LANE_POLICY` of `scripts/utils/risk_tier.py`; the gate
refuses a record whose level its review class does not accept, or whose fork
or lane policy is not its own. HOS-627: `incomplete` is a run stopped at its
hard stop, stored and never accepted by the gate. The optional
`--elapsed-min` (a number), `--tokens`, `--agents`, `--findings-important`
and `--findings-other` (whole numbers), each >= 0 and independent of the
others, are stored in the record under `elapsed_min`, `tokens`, `agents`,
`findings_important` and `findings_other`; a negative or non-numeric value
is refused. The store keeps one current `code_review` record, which the gate
reads, and every `--code-review` call also appends a copy of the record it
wrote to `code_review_history`, which is only ever appended to, so a run
recorded incomplete and then replaced by its retry is still counted.
`--verdicts` ends with one line per level read from those lists (or from the
current record where a store has none): runs, how many incomplete, and the
median and maximum `elapsed_min` over the records that carry it.
It refuses an empty or whitespace-only `--note`: the note carries the run
date, the `--max-findings` cap, the findings and their answers, or, for a head
no run read, HELM's decision that the fix touches only the lines its findings
named. Every write of a store file (a round, `--record`, `--security`,
`--code-review`) re-reads it under one exclusive lock on the store directory.

`scripts/herdr-relay.py` relays a merge sentence only when the last complete
round reviewed the branch's current head, the rounds counted cover it from the
fork point with the review rules (every round records `rules`), nothing blocking
is open, and both the `security` and the `code_review` record say `clean` for
that same head (every class needs the `code_review` record, HOS-627 fix round 3). Every writer refuses a checkout that is not the main clone
itself, not only `main()` (HOS-598, F8).

`--classes [--days N]` counts findings per defect class over the rounds
recorded in the last N days (default 30), most frequent first, a class outside
the `## Defect classes` list of `REVIEW.md` counted as `other`, with how many
said. Without that list it prints the raw class values. Neither calls a model.

`--rounds-to-pass [--days N]` (HOS-611, decision 6) measures convergence over
the branches whose last counted round (complete, with files) falls in the
last N days (default 7): the share passing in exactly one review iteration,
the share needing five or more, and the mean, counted as `ROUND_CAP` counts
them, a second configuration's round at the same head not counted again;
then each
defect class found in counted rounds of two or more of those branches, as a
rule candidate for `REVIEW.md`. It calls no model.

Usage:
  .venv/bin/python scripts/review-branch.py <branch> [--intent-file BRIEF.md]
  .venv/bin/python scripts/review-branch.py <merge-sha>
  .venv/bin/python scripts/review-branch.py <branch> --full --config opus-rules
  .venv/bin/python scripts/review-branch.py --findings w300-some-branch
  .venv/bin/python scripts/review-branch.py --record w300-some-branch 1:2 --answer FIX --verdict fixed --helm-checked yes --head <40-hex sha> [--note TEXT]
  .venv/bin/python scripts/review-branch.py --record w300-some-branch 1:3 --answer CONTEST --verdict wrong --helm-checked yes [--note TEXT]
  .venv/bin/python scripts/review-branch.py --verdicts
  .venv/bin/python scripts/review-branch.py --security w300-some-branch --head <40-hex sha> --security-verdict clean [--note TEXT]
  .venv/bin/python scripts/review-branch.py --code-review w300-some-branch --head <40-hex sha> --code-review-level medium|high|max --code-review-verdict clean|findings|incomplete --note TEXT [--elapsed-min M] [--tokens N] [--agents N] [--findings-important N] [--findings-other N]
  .venv/bin/python scripts/review-branch.py --classes [--days 30]
  .venv/bin/python scripts/review-branch.py --residues w300-some-branch
  .venv/bin/python scripts/review-branch.py --rounds-to-pass [--days 7]
  .venv/bin/python scripts/review-branch.py <branch> --past-cap --keep-approach "<why the approach stays>"

Exit codes: 0 nothing blocks the merge; 1 bug or security findings, this
round's or still open from an earlier one; 2 usage error; 3 the review did not
happen or did not cover the whole change (the reviewer failed, answered off
contract, `REVIEW.md` could not be read, git printed a diff it could not read,
at least one diff line longer than the size limit was cut, or the rounds
recorded do not cover the head the way the merge gate checks, review round 7,
N14), the store's directory could not be resolved, or the round
ran but was not recorded (the store could not be locked, read or written, or
another round was recorded while this one ran; its findings are printed), which
is never a clean result; 4 `--record`, `--security` or `--code-review` recorded
nothing because the store could not be locked or written.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.atomic import atomic_write_text  # noqa: E402
from scripts.utils.colors import BOLD, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils.data_path import DataPathError, data_path, data_write_dir  # noqa: E402
from scripts.utils.branch_review_store import (  # noqa: E402
    BLOCKING, DISMISSING_VERDICTS, FIXED_VERDICT, KEY_RE, SHA40, StoreMalformed, StoreUnreadable, blocks,
    coverage_problem, dismissed, failed, file_changed, fork_point, lines_of, open_blockers, partial, read_store, store_key,
    store_path,
)
from scripts.utils.clone_guard import CloneGuardError, main_clone_path, require_main_clone  # noqa: E402
from scripts.utils.diff_review import (  # noqa: E402
    CONFIGS, EYES_CODE_REVIEW, OTHER_CLASS, Review, ReviewRulesMissing, Tree, _skipped, begin_run, branch_copy,
    defect_classes, git, git_bytes, git_env, label,
    numbered_parts, raw_diff, review, split_lf, summary_lines,
)
from scripts.utils.paths import DataRootError  # noqa: E402
from scripts.utils.risk_tier import LANE_POLICY  # noqa: E402
from scripts.utils.workspace import get_workspace_root  # noqa: E402

ROOT = get_workspace_root()
# The configuration with the highest located recall in the first eval
# (MEASURED 2026-10-18, 23 defects and 20 clean ranges: astra-rules 5/23 located
# and 22 false reports, measured on gpt-6-astra and not measured on later
# Astras; sonnet-plain 4/23 and 12, opus-rules 4/23 and 14, sonnet-rules 1/23
# and 13). At that size the gaps are inside the noise, so the choice is
# provisional; re-run review-eval before changing it. The voting panels did not
# lower the noise and so did not replace it (MEASURED 2026-10-31, both with
# astra-rules on gpt-6-astra and not measured on later Astras: panel-vote 6/23
# located and 24 false reports on 19 clean ranges, panel-astra-k3 6/23 and 28
# on 20); `--config panel-vote` stays available.
# HOS-590 kept it (MEASURED 2026-12-14, set cases-2026-12-11, 228 defects and
# 40 clean ranges, judge on role review-judge): astra-rules on gpt-6.3-astra
# 147/228 located, 69/228 judged, 23/40 clean ranges flagged; code-review-high
# 136/228, 69/228, 39/40; opus-eyes 51/228, 35/228, 6/40. No configuration
# judged more defects than astra-rules. astra-rules+verify, stopped after 92 of
# 165 defect units: 40/129 judged against astra-rules' 35/129 on the same units,
# and its prover cut the clean ranges flagged from 28/40 to 21/40; a partial
# run is no ground to change the default.
DEFAULT_CONFIG = "astra-rules"
ROUND_CAP = 3
# HOS-597: how long a store write waits for another one holding the store lock.
STORE_LOCK_WAIT_S = 60
RECONSIDER = ("{n} reviewed rounds and blocking findings are still open. Reconsider the approach instead of "
              "patching finding by finding; another round runs only with --past-cap --keep-approach "
              "\"<why the approach stays>\", on HELM's decision.")


def rev(ref: str) -> str | None:
    try:
        return git(ROOT, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip() or None
    except RuntimeError:
        return None


def branch_sha(name: str) -> str | None:
    """The commit of branch `name` when `refs/heads/<name>` exists as a ref, else None.

    Review round 9 (I5): `git show-ref --verify --quiet` exits 0 only for a
    ref that exists by that exact name; `rev-parse refs/heads/main~1` resolves
    an expression, so `main~1` read as a branch and its merge was never
    reviewed. Any other exit is read as no such branch.

    Contract (M039, review round 11, finding 18): git-show-ref(1) of git
    2.56.1, read 2026-12-12: `--verify` requires "an exact ref path" and,
    for one that is missing, returns "an error code of 1"; `--quiet` with it
    "silently" checks "if a reference exists". MEASURED 2026-12-12: exit 1
    for a missing `refs/heads/<name>`.
    """
    proc = subprocess.run(["git", "-C", str(ROOT), "show-ref", "--verify", "--quiet", f"refs/heads/{name}"],
                          capture_output=True, env=git_env(), timeout=30)
    return rev(f"refs/heads/{name}") if proc.returncode == 0 else None


def resolve(target: str, base: str) -> tuple[str, str, str]:
    """(base sha, head sha, store key) for a branch or a merge commit.

    Review round 8 (N22): a branch name and the base are read as `refs/heads/<name>` when that branch
    exists, as the merge gate reads them, so a tag of the same name (a tag `main`) never wins.
    """
    branch_head = branch_sha(target)
    head = branch_head or rev(target)
    if not head:
        raise SystemExit(f"{RED}No commit or branch named {target!r}.{RESET}")
    try:
        ref = "refs/heads/" if branch_head else git(ROOT, "rev-parse", "--symbolic-full-name", target).strip()
    except RuntimeError:
        ref = ""
    is_branch = ref.startswith(("refs/heads/", "refs/remotes/"))
    second = None if is_branch else rev(f"{head}^2")
    if second:
        # The branch's own change is second parent against the fork point, never
        # against the first parent: main moved on after the yard forked, and the
        # first-parent diff shows that later work as reverted by the branch.
        # MEASURED 2026-10-31 on cf1938ea: 24 files from ^1, 12 from the merge-base.
        mb = git(ROOT, "merge-base", f"{head}^1", second).strip()
        return mb, second, f"merge-{head[:12]}"
    base_sha = branch_sha(base) or rev(base)
    if not base_sha:
        raise SystemExit(f"{RED}No base {base!r}.{RESET}")
    mb = git(ROOT, "merge-base", base_sha, head).strip()
    return mb, head, store_key(target)


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", s.lower()))


def repeats(f: dict, earlier: list[dict]) -> bool:
    """Same file and a title sharing most of its words with one already reported.

    HOS-598 review rounds 4 and 5 (C1, N4): a bug or security finding never
    repeats anything, pre-existing or not; only a nit is dropped as a repeat.
    The caller leaves out of `earlier` what this round's answer named fixed, so
    a new defect titled like a fixed one stays.
    """
    if f.get("severity") in BLOCKING:
        return False
    w = _words(f["title"])
    for e in earlier:
        if e["file"] != f["file"]:
            continue
        ew = _words(e["title"])
        if w and ew and len(w & ew) / len(w | ew) >= 0.6:
            return True
    return False


#: Contract (M039, HOS-608 nit 20): the hunk header as `diff_review._HUNK` records it, read in git 2.56.1's
#: `xdl_format_hunk_hdr` (xdiff/xutils.c) on 2026-12-12: ",<count>" is left out when the count is 1, so a
#: missing count reads as 1 here; a count of 0 is an empty side.
_HUNK_SPAN = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def map_line(n: int, hunks: list[tuple[int, int, int, int]]) -> int:
    """Old-file line `n` as a new-file line, through the `-U0` hunks `(a, b, c, d)` of one file's diff.

    A line outside every hunk moves by what the hunks before it added or took
    away. A line a hunk removed or changed maps to a new-file line near where
    it was: `c`, the first line the hunk put in its place, or, when the hunk's
    new side is empty (`+c,0`, the lines after new line `c` were removed),
    `c + 1`, the line that now follows the gap. That is only where to point the
    reviewer and where a later round looks; `diff_review.shows` names a removed
    line by its old-side number, `("-", n)`, and `vouch_points` gives such a
    line that point, never this one (review round 7, I3).
    """
    shift = 0
    for a, b, c, d in hunks:
        if b == 0:  # an insertion after old line a
            if n > a:
                shift += d
                continue
            break
        if n < a:
            break
        if n <= a + b - 1:
            return c if d else c + 1
        shift += d - b
    return n + shift


def relocate(f: dict, origin: str | None, head: str, cache: dict) -> frozenset[int] | None:
    """The lines of finding `f`, raised at `origin`, as the set of lines of `head` they map to; None when unmappable.

    HOS-598 review round 3: a finding's `line` is a line of the head its round
    reviewed, not of a later one; comparing it with a later revision's lines
    without this mapping lets a part that shows the old number vouch for a
    defect that moved, and refuses the part that shows where it went. Review
    round 5 (D2, I1): every line of the finding is mapped on its own, so code
    inserted inside its range is not part of the result. None for a finding
    with no line, no file or no origin. A file deleted at `head` maps to the
    line its removal is shown at; a rename is not followed (`--no-renames`,
    M3), so the old path maps the same way and no part showing the new path
    vouches for it. A git failure raises RuntimeError, and undecodable output
    a ValueError, which each caller handles where it calls (M6, N1, K008).
    """
    lines = lines_of(f)
    if not lines or not origin or not f.get("file"):
        return None
    if origin == head:
        return lines
    # Review round 6 (B2): both ends in the key; vouch_points maps to diff_base through the same cache.
    key = (origin, head, f["file"])
    if key not in cache:
        # Review round 5 (N2): no inter-hunk context, so no unchanged line sits inside a hunk.
        # Review round 8 (N23): no textconv filter, and the path as a literal, never a pattern.
        # Review round 9 (I7): bytes, split at LF only, as git counts the lines `shows()` is compared with.
        text = git_bytes(ROOT, "diff", "-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff",
                         "--no-textconv", "--no-renames", origin, head, "--", f":(literal){f['file']}").decode("utf-8")
        cache[key] = [(int(m.group(1)), int(m.group(2) or 1), int(m.group(3)), int(m.group(4) or 1))
                      for m in map(_HUNK_SPAN.match, split_lf(text)) if m]
    return frozenset(map_line(n, cache[key]) for n in lines)


def vouch_points(f: dict, origin: str | None, diff_base: str, head: str, cache: dict) -> frozenset | None:
    """The points of finding `f` a part of the `diff_base`..`head` diff must show to vouch that it was fixed.

    HOS-598 review round 5 (D1, D2): `f`'s lines are mapped one by one from
    `origin` to `diff_base`, the old side of this round's diff. A line this
    diff removes or changes is the point `("-", n)`, its old-side number, as
    `diff_review.shows` names a removed line; any other line is its number at
    `head`. None when the lines cannot be mapped, which no part shows. Raises
    what `relocate` raises.
    """
    at = relocate(f, origin, diff_base, cache)
    if at is None:
        return None
    key = (diff_base, head, f["file"])
    if key not in cache:
        text = git_bytes(ROOT, "diff", "-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff",
                         "--no-textconv", "--no-renames", diff_base, head, "--",
                         f":(literal){f['file']}").decode("utf-8")
        cache[key] = [(int(m.group(1)), int(m.group(2) or 1), int(m.group(3)), int(m.group(4) or 1))
                      for m in map(_HUNK_SPAN.match, split_lf(text)) if m]
    hunks = cache[key]
    return frozenset(("-", n) if any(b and a <= n <= a + b - 1 for a, b, _, _ in hunks) else map_line(n, hunks)
                     for n in at)


def changed_since(origin: str | None, head: str, path: str) -> bool:
    """True when `path` exists at `head` and differs between `origin` and `head`.

    Review round 8 (I5): a whole-branch round gives a finding vouch points only
    then; a finding whose file never changed since it was raised cannot have
    been fixed by the branch, and a file deleted or renamed away is HELM's to
    clear through its fixed verdict (I1). Raises RuntimeError when git cannot
    say, which the caller handles where it calls. Review round 9 (I1 b): the
    file-level comparison is the store's `file_changed`, the one the fixed
    record is judged by.

    Contract (M039, review round 11, finding 18): git-rev-parse(1) of git
    2.56.1, read 2026-12-12, says only that `--verify --quiet` exits "with
    non-zero status silently" for a name that is not a valid object. MEASURED
    2026-12-12 on git 2.56.1: exit 1 for `<sha>:<path>` with the path absent,
    0 with it present, 128 outside a repository.
    """
    if not origin or origin == head or not path:
        return False
    at = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{head}:{path}"],
                        capture_output=True, env=git_env(), timeout=60)
    if at.returncode == 1:
        return False
    if at.returncode != 0:
        raise RuntimeError(f"git rev-parse {head[:12]}:{path!r} exited {at.returncode}")  # HOS-608 (index 2)
    return file_changed(ROOT, origin, head, path)


def is_ancestor(a: str, b: str) -> bool:
    """True when commit `a` is an ancestor of `b`, or `b` itself (`git merge-base --is-ancestor`).

    Exit 0 is yes and 1 no (git-merge-base(1), git 2.56.1, read 2026-12-12);
    any other exit raises RuntimeError, which the caller handles where it calls.
    """
    proc = subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", a, b],
                          capture_output=True, env=git_env(), timeout=60)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"git merge-base --is-ancestor {a[:12]} {b[:12]} exited {proc.returncode}: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return proc.returncode == 0


def unshown_change(diff_base: str, head: str) -> str | None:
    """None when git lists no change between `diff_base` and `head` that a round with no file may skip past.

    Review round 9 (I3 b): before a round with no reviewable file is recorded,
    the change is listed with no pathspec (`git diff --raw -z`, under
    `git_env`); an entry whose path is skipped (`_skipped`) or whose old and new
    blob are the same (a mode change) is left out. Anything else means the diff
    did not show a change, and so does a git that fails; the message says which.
    Contract (M039): git-diff(1) of git 2.56.1, read 2026-12-12, "Raw output
    format": `:<mode> <mode> <sha> <sha> <status>`, then with `-z` each path
    verbatim and NUL-terminated; `--no-renames` gives one path per entry.
    """
    proc = subprocess.run(["git", "-C", str(ROOT), "diff", "--raw", "-z", "--no-renames", "--no-abbrev",
                           "--no-ext-diff", diff_base, head], capture_output=True, env=git_env(), timeout=120)
    if proc.returncode != 0:
        return (f"The review did not happen: git diff --raw between {diff_base[:12]} and {head[:12]} exited "
                f"{proc.returncode} ({proc.stderr.decode('utf-8', 'replace').strip()[:300]}). Nothing recorded.")
    fields = proc.stdout.split(b"\0")
    # Not strict: the output ends in NUL, so the empty piece after it has no partner and is dropped.
    for meta, raw_path in zip(fields[0::2], fields[1::2], strict=False):
        cols = meta.split()
        path = raw_path.decode("utf-8", "surrogateescape")
        if not meta.startswith(b":") or len(cols) < 5:
            return (f"The review did not happen: git diff --raw between {diff_base[:12]} and {head[:12]} printed "
                    f"an entry this cannot read. Nothing recorded.")
        if cols[2] == cols[3] or _skipped(path):
            continue
        return (f"The review did not happen: git reports a change to {label(path)} between {diff_base[:12]} "
                f"and {head[:12]} that the diff did not show. Nothing recorded.")
    return None


def origins(rounds: list[dict]) -> dict[int, str | None]:
    """The head each stored finding was raised at, keyed by the finding object's id."""
    return {id(f): r.get("head") for r in rounds for f in r.get("findings", [])}


def print_open(carried: list[dict]) -> None:
    if carried:
        print(f"{RED}{len(carried)} blocking finding(s) from earlier rounds still open "
              f"(no round has seen them fixed; the yard fixes them, or HELM records one it checked):{RESET}")
        for ln in summary_lines(carried)[1:]:
            print(ln)


def _showed(seen: dict[str, frozenset], f: dict, at: frozenset | None) -> bool:
    """True when a part that rendered `seen` showed one of the points `at` of finding `f`.

    `seen` maps each file the part rendered to the exact set of points it
    showed (`diff_review.shows`), split or not; `at` is the finding's points
    in this round's diff (`vouch_points`), None when its lines could not be
    mapped, which no part shows (review round 5, D1, D2, P5).
    """
    return bool(at) and bool(at & seen.get(f.get("file"), frozenset()))


def merge_parts(reviews: list[Review], part_files: list[dict[str, frozenset]],
                already: list[dict] | None, where: list[frozenset | None] | None = None) -> Review:
    """One Review from the parts' reviews, in part order; the last one's error, if any, stops the round.

    A resolved id `R<i>` counts only from a part that showed one of the points
    of `already[i-1]` in this round's diff, `where[i-1]` (review rounds 2 to
    5): a part that never saw them cannot vouch that they were fixed, and
    without `where` no part can.

    `models_called` is the union of the parts' lists in part order, each id
    once, on the error return too (HOS-604 review round 5, B1).
    """
    called = list(dict.fromkeys(m for p in reviews for m in p.extra.get("models_called") or []))
    if reviews[-1].error:
        return Review([], "", sum(p.seconds for p in reviews), sum(p.prompt_chars for p in reviews),
                      sum(p.answer_chars for p in reviews), error=reviews[-1].error, dropped_nits=0,
                      raw=reviews[-1].raw, extra={"resolved": [], "models_called": called})
    resolved: set[str] = set()
    for p, seen in zip(reviews, part_files, strict=True):
        for x in p.extra.get("resolved", []):
            m = re.fullmatch(r"R(\d{1,9})", x)
            i = int(m.group(1)) if m else 0
            if already and 1 <= i <= len(already) and _showed(seen, already[i - 1],
                                                              where[i - 1] if where else None):
                resolved.add(x)
    return Review([f for p in reviews for f in p.findings], " | ".join(p.summary for p in reviews),
                  sum(p.seconds for p in reviews), sum(p.prompt_chars for p in reviews),
                  sum(p.answer_chars for p in reviews), error=None,
                  dropped_nits=sum(p.dropped_nits for p in reviews), raw="\n".join(p.raw for p in reviews),
                  extra={"resolved": sorted(resolved), "models_called": called})


def recorded_model(cfg, r: Review) -> str:
    """The id a round records and prints: the ids `r` was called with, else the declared `cfg.model_id`.

    Never `cfg.model`: read again after a refused review it raised UntrustedModel, so the run gave a
    traceback and exit 1 and recorded no round (HOS-604 review round 5, B1).
    """
    return ", ".join(r.extra.get("models_called") or []) or cfg.model_id


ANSWERS = ("FIX", "CONTEST", "ESCALATE")
VERDICTS = ("fixed", "wrong", "intended", "irrelevant")
RECORD_FLAGS = ("answer", "verdict", "helm_checked", "note")
SECURITY_VERDICTS = ("clean", "findings")
#: HOS-627: `incomplete` is a run stopped at its hard stop; it is stored and never satisfies the merge gate.
CODE_REVIEW_VERDICTS = ("clean", "findings", "incomplete")
#: HOS-625, HOS-627: the /code-review levels a record may carry; the merge gate says which its class accepts.
CODE_REVIEW_LEVELS = ("medium", "high", "max")
#: HOS-627: the optional measurements of a /code-review run, (flag dest, store key, type), each >= 0.
CODE_REVIEW_MEASURES = (("elapsed_min", "elapsed_min", float), ("tokens", "tokens", int),
                        ("agents", "agents", int), ("findings_important", "findings_important", int),
                        ("findings_other", "findings_other", int))
SHA_RE = re.compile(r"[0-9a-f]{40}")
DEFAULT_CLASS_DAYS = 30
#: HOS-611 (decision 6): the window of `--rounds-to-pass`, one week, as the weekly review reads it.
DEFAULT_PASS_DAYS = 7


def usage_error(msg: str) -> int:
    print(f"{RED}{msg}{RESET}", file=sys.stderr)
    return 2


#: Review round 9 (I1 d): what judging a fixed record at a head could raise. Review round 11 (finding 7):
#: ValueError too, which subprocess raises for a stored path holding NUL. Since HOS-611 a fixed record
#: past its own head asks git and keeps the finding open on any failure itself; the callers keep the guard.
GIT_ERRORS = (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError)


def cannot_tell(e: Exception) -> int:
    """A gate question that could not be answered: said in red on stderr, exit 3, nothing recorded."""
    # HOS-608 (index 2): the error text can carry a stored path, so it is printed through `label`.
    print(f"{RED}Cannot tell which blockers are open ({type(e).__name__}: {label(str(e))}). "
          f"Nothing recorded.{RESET}", file=sys.stderr)
    return 3


def head_problem(head: str) -> str | None:
    """None when `head` is 40 lowercase hex and a commit in the main clone, else why not.

    Review round 11 (finding 17, K008): it handles nothing. A main clone that
    cannot be resolved and a git that fails raise RuntimeError, OSError or
    CloneGuardError, which each caller handles where it calls.
    """
    if not SHA_RE.fullmatch(head):
        return f"Bad head {head!r}: a full commit sha, 40 lowercase hex characters."
    repo = main_clone_path(ROOT)
    found = git(repo, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}").strip()
    if found != head:
        return f"Head {head} is not a commit in the main clone ({repo})."
    return None


#: Exit code of a verdict or finding record the store refused (lock held, OS error).
NOT_RECORDED = 4


#: What a store write can raise: an OS error (TimeoutError from `store_locked`
#: included), or a `branch-reviews` directory that cannot be resolved or made.
STORE_ERRORS = (OSError, DataPathError, DataRootError)


def not_recorded(e: Exception) -> int:
    """A record that could not be written: said on stderr, exit 4, never usage_error's 2."""
    print(f"{RED}Nothing recorded: {e}.{RESET}", file=sys.stderr)
    return NOT_RECORDED


@contextlib.contextmanager
def store_locked():
    """Hold an exclusive flock on the `branch-reviews` directory for the block.

    HOS-597: every read-modify-write of a store file (a review round's write,
    `--record`, `--security`, `--code-review`) runs under it, re-reading the
    store inside, so a verdict recorded while a round waits on its model is
    never written back over. The directory itself is locked, not a sidecar
    file, so no lock file lands in the data repository. The relay only reads
    the store, which `atomic_write_text` replaces whole, so it takes no lock.
    Raises TimeoutError when another writer holds it for STORE_LOCK_WAIT_S, and
    any other OSError from opening or locking the directory; every caller
    catches OSError, which TimeoutError is.
    """
    fd = os.open(data_write_dir("branch-reviews"), os.O_RDONLY)
    try:
        deadline = time.monotonic() + STORE_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"the branch-reviews store lock was held for {STORE_LOCK_WAIT_S}s by "
                                       f"another writer") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def load_store(key: str) -> tuple[Path, dict] | None:
    """The store file and its state for a key, or None (said on stderr) for a bad, unknown or misshapen one.

    HOS-598: rounds or findings that are not lists of objects are said and
    return None (exit 2 at the caller), never a traceback (F12). A
    `branch-reviews` directory that cannot be resolved raises DataPathError or
    DataRootError, which each caller handles where it calls (review round 2,
    N10, K008): exit 3 for `--findings`, exit 4 for a write.
    """
    if not KEY_RE.fullmatch(key) or key in (".", ".."):
        usage_error(f"Bad key {key!r}: letters, digits, dot, underscore and hyphen only.")
        return None
    try:
        path = store_path(key)
        state = read_store(key)
    except StoreUnreadable as e:
        usage_error(f"The stored review under key {key!r} cannot be read: {type(e).__name__}: {e}")
        return None
    if state is None:
        usage_error(f"No stored review under key {key!r} ({path}).")
        return None
    if not _countable(state.get("rounds", [])):
        usage_error(f"The stored review under key {key!r} is malformed: its rounds or findings are not lists "
                    f"of objects ({path}).")
        return None
    return path, state


def cmd_findings(key: str) -> int:
    try:
        loaded = load_store(key)
    except (DataPathError, DataRootError) as e:
        print(f"{RED}The branch-reviews store cannot be resolved: {type(e).__name__}: {e}{RESET}", file=sys.stderr)
        return 3
    if loaded is None:
        return 2
    _, state = loaded
    for rn, r in enumerate(state.get("rounds", []), 1):
        fs = r.get("findings", [])
        print(f"{BOLD}Round {rn}{RESET} ({r.get('at', '?')}, {r.get('scope', '?')}): {len(fs)} finding(s)"
              # HOS-615 (w319 /code-review max 1): the stored error can hold the tail of a child's output.
              + (f", error: {label(str(r['error']))}" if failed(r) else ""))
        for i, f in enumerate(fs, 1):
            v = f.get("helm_checked")
            checked = "yes" if v is True else "no" if v is False else "?"  # review round 4 (M4)
            fate = (f"  [{f.get('answer', '?')} / {f['verdict']}, HELM checked: {checked}]"
                    if f.get("verdict") else "")
            # HOS-608 (index 5): said, so HELM knows a fixed record cannot clear it.
            if "ambiguous_paths" in f:
                fate += "  [ambiguous file: a fixed record cannot clear it]"
            # HOS-598 (F12): any stored value prints; a null severity raised TypeError in the format. Review
            # round 11 (finding 8): the path through `label`, so a non-UTF-8 or control-character name prints.
            print(f"  {rn}:{i}  {str(f.get('severity', '?')):<8} {label(f.get('file', '?'))}:{f.get('line', '?')}  "
                  f"{label(f.get('title', ''))}{fate}")  # HOS-608 (index 4): reviewer text through `label`
    return 0


def cmd_record(key: str, where: str, args) -> int:
    m = re.fullmatch(r"(\d{1,6}):(\d{1,6})", where)
    if not m:
        return usage_error(f"Bad finding address {where!r}: expected ROUND:INDEX, such as 1:2.")
    missing = [n for n, v in (("--answer", args.answer), ("--verdict", args.verdict),
                              ("--helm-checked", args.helm_checked)) if v is None]
    if missing:
        return usage_error(f"--record needs {', '.join(missing)}.")
    # Review round 9 (I1 a): a fixed record names the head HELM read the fix at, and only a fixed one does.
    if args.verdict == FIXED_VERDICT and args.head is None:
        return usage_error("--record --verdict fixed needs --head <the full sha of the head HELM read the fix at>.")
    if args.head is not None and args.verdict != FIXED_VERDICT:
        return usage_error("--head goes with --record only for --verdict fixed.")
    if args.head is not None:
        try:
            problem = head_problem(args.head)
        except (RuntimeError, OSError, CloneGuardError) as e:
            problem = f"Head {args.head} could not be resolved in the main clone: {type(e).__name__}: {e}"
        if problem:
            return usage_error(problem)
    # HOS-598 (F8): the writer refuses a yard itself, not only main(), so an import skips nothing.
    require_main_clone(__file__)
    try:
        with store_locked():
            done = _record_finding(key, m, args)
    except STORE_ERRORS as e:
        return not_recorded(e)
    if isinstance(done, int):
        return done
    for line in done:
        print(line)
    return 0


def _record_finding(key: str, m: re.Match, args) -> int | list[str]:
    """`cmd_record`'s read-modify-write, run under `store_locked`: an exit code
    when nothing was written, else the lines to print once the lock is let go,
    so a failing print is never reported as "Nothing recorded"."""
    loaded = load_store(key)
    if loaded is None:
        return 2
    path, state = loaded
    rounds = state.get("rounds", [])
    rn, idx = int(m.group(1)), int(m.group(2))
    if not 1 <= rn <= len(rounds):
        return usage_error(f"Round {rn} out of range: {key!r} has {len(rounds)} round(s).")
    fs = rounds[rn - 1].get("findings", [])
    if not 1 <= idx <= len(fs):
        return usage_error(f"Finding {idx} out of range: round {rn} of {key!r} has {len(fs)} finding(s).")
    f = fs[idx - 1]
    # HOS-608 (index 5): a fixed record never clears a finding whose label named two stored paths
    # (`fix_still_holds`), so it is refused rather than reported as recorded while the gate keeps refusing.
    if args.verdict == FIXED_VERDICT and "ambiguous_paths" in f:
        paths = f["ambiguous_paths"]
        amb = ", ".join(label(p) for p in paths) if isinstance(paths, list) else label(paths)
        return usage_error(f"Finding {rn}:{idx} of {key!r} names more than one file (ambiguous: "
                           f"{amb}), and a fixed record never clears such a finding. Record what HELM checked with "
                           f"--verdict {' or '.join(DISMISSING_VERDICTS)}, the only record that clears it; no later "
                           f"round can name it fixed either. Nothing recorded.")
    old = {k: f[k] for k in (*RECORD_FLAGS, "checked_head", "recorded_at") if k in f}
    f.update({"answer": args.answer.upper(), "verdict": args.verdict.lower(),
              "helm_checked": args.helm_checked == "yes", "note": args.note or "",
              "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    if args.head is not None:
        f["checked_head"] = args.head
    else:
        f.pop("checked_head", None)
    atomic_write_text(path, json.dumps(state, indent=1) + "\n")
    lines = [f"Recorded {key} {rn}:{idx} ({label(f.get('file', '?'))}:{f.get('line', '?')} {label(f.get('title', ''))}): "
             f"{f['answer']} / {f['verdict']}, HELM checked: {'yes' if f['helm_checked'] else 'no'}"
             + (f", read at {args.head[:12]}" if args.head is not None else "")]
    if old:
        lines.append(f"Replaced: {json.dumps(old)}")
    return lines


def _record_verdict(key: str, field: str, label: str, head: str | None, verdict: str | None, note: str | None,
                    verdict_flag: str, mode_flag: str, note_required: bool = False,
                    bind: Callable[[str], dict | str] | None = None, history: str | None = None) -> int:
    """Record HELM's reading of one verdict (`field` in the store) for one head of one stored branch.

    `bind(head)`, called once the head is checked, gives more fields for the record, or a refusal (exit 2).
    `history` (HOS-627), when given, names a list in the store a copy of the record is appended to, never
    rewritten, so a record later replaced is still counted; a value there that is not a list refuses (exit 2).
    """
    missing = [n for n, v in (("--head", head), (verdict_flag, verdict)) if v is None]
    if missing:
        return usage_error(f"{mode_flag} needs {', '.join(missing)}.")
    if note_required and not (note or "").strip():
        return usage_error(f"{mode_flag} needs a --note that is not empty: the run date, the --max-findings cap "
                           f"used, the findings count and how each was answered, or, for a head no run read, "
                           f"HELM's decision that the fix touches only the lines its findings named.")
    try:
        problem = head_problem(head)
    except (RuntimeError, OSError, CloneGuardError) as e:
        problem = f"Head {head} could not be resolved in the main clone: {type(e).__name__}: {e}"
    if problem:
        return usage_error(problem)
    require_main_clone(__file__)  # HOS-598 (F8): in the writer, not only in main()
    more = bind(head) if bind is not None else {}
    if isinstance(more, str):
        return usage_error(more)
    try:
        with store_locked():
            loaded = load_store(key)
            if loaded is None:
                return 2
            path, state = loaded
            old = state.get(field)
            state[field] = {"head": head, "verdict": verdict, "note": note or "",
                            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **more}
            if history is not None:
                # Review-branch round 1 (1:5): a store written before the history existed holds its current
                # record only in `field`; the history starts with that record, so the first new one keeps it.
                kept = state.setdefault(history, [dict(old)] if isinstance(old, dict) else [])
                if not isinstance(kept, list):
                    return usage_error(f"The stored review under key {key!r} has a {history!r} that is not a "
                                       f"list ({path}). Nothing recorded.")
                kept.append(dict(state[field]))
            atomic_write_text(path, json.dumps(state, indent=1) + "\n")
    except STORE_ERRORS as e:
        return not_recorded(e)
    print(f"Recorded {label} verdict for {key} at {head[:12]}: {verdict}")
    print(f"Replaced: {json.dumps(old) if old is not None else 'nothing'}")
    return 0


def cmd_security(key: str, head: str | None, verdict: str | None, note: str | None) -> int:
    """Record HELM's reading of the yard's /security-review verdict for one head of one stored branch."""
    return _record_verdict(key, field="security", label="security", head=head, verdict=verdict, note=note,
                           verdict_flag="--security-verdict", mode_flag="--security")


def cmd_code_review(key: str, head: str | None, verdict: str | None, note: str | None,
                    level: str | None = None, measures: dict | None = None) -> int:
    """Record HELM's reading of its /code-review run for one head of one stored branch (HOS-597).

    HOS-625: with its `level`, the fork point of main and the head as the merge gate computes it, and the
    `LANE_POLICY` this module imported. HOS-627: with the run's `measures` given (elapsed_min, tokens, agents,
    findings_important, findings_other), and a copy appended to `code_review_history`.
    """
    if level is None:
        return usage_error(f"--code-review needs --code-review-level {'|'.join(CODE_REVIEW_LEVELS)}: the level "
                           f"the /code-review ran at.")
    extra = {k: v for k, v in (measures or {}).items() if v is not None}

    def bound(at: str) -> dict | str:
        try:
            fork = fork_point(_git_root, at)
        except GIT_ERRORS as e:
            return f"The fork point of main and {at} could not be read: {type(e).__name__}: {e}"
        if fork is None:
            return f"Head {at} shares no history with main, so it has no fork point to bind the record to."
        return {"level": level, "fork": fork, "lane_policy": LANE_POLICY, **extra}
    return _record_verdict(key, field="code_review", label="/code-review", head=head, verdict=verdict, note=note,
                           verdict_flag="--code-review-verdict", mode_flag="--code-review",
                           note_required=True, bind=bound, history="code_review_history")


def _non_negative(kind: type) -> Callable[[str], int | float]:
    """An argparse type for a measurement >= 0 of `kind` (int or float); a negative, non-finite or non-numeric
    value is refused, exit 2 (HOS-627)."""
    def parse(text: str) -> int | float:
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a {'number' if kind is float else 'whole number'}") from None
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            raise argparse.ArgumentTypeError(f"{text!r} is not >= 0")
        return value
    return parse


def _round_time(r: dict) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(r.get("at")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _countable(rounds: object) -> bool:
    """True when `rounds` is a list of objects whose `findings`, where present, are a list of objects."""
    if not isinstance(rounds, list) or not all(isinstance(r, dict) for r in rounds):
        return False
    return all(isinstance(r.get("findings", []), list)
               and all(isinstance(f, dict) for f in r.get("findings", [])) for r in rounds)


def stored_rounds() -> tuple[list[list[dict]], list[str]]:
    """The rounds of every store file the reports can count, and the skipped files, each with why."""
    keyed, skipped = stored_keyed_rounds()
    return [rounds for _key, rounds in keyed], skipped


def stored_keyed_rounds() -> tuple[list[tuple[str, list[dict]]], list[str]]:
    """Each countable store file as (store key, rounds), and the skipped files, each with why.

    HOS-592 review round 4: one unreadable or misshapen file ended a report in a
    traceback. Each file is read through `read_store`; a file that cannot be read
    or does not have the shape `_countable` asks for is skipped, and the caller
    names it, so a report never claims more files than it read.
    """
    store = data_path("branch-reviews")
    files = sorted(store.glob("*.json")) if store.is_dir() else []
    read: list[tuple[str, list[dict]]] = []
    skipped: list[str] = []
    for fp in files:
        try:
            state = read_store(fp.stem)
        except (StoreUnreadable, ValueError) as e:
            skipped.append(f"{fp.name} (unreadable: {type(e).__name__})")
            continue
        if state is None:
            skipped.append(f"{fp.name} (gone before it was read)")
            continue
        rounds = state.get("rounds", [])
        if not _countable(rounds):
            skipped.append(f"{fp.name} (rounds or findings are not lists of objects)")
            continue
        read.append((fp.stem, rounds))
    return read, skipped


def print_skipped(skipped: list[str]) -> None:
    if skipped:
        print(f"{YELLOW}{len(skipped)} store file(s) skipped and not counted: {', '.join(skipped)}{RESET}")


def _class_counts(stores: list[list[dict]], since: datetime,
                  names: list[str] | None) -> tuple[dict[str, int], int, int, int]:
    """Findings per class over the rounds of `stores` whose own `at` is at or after `since`.

    The one counting loop of `--classes` and `--rounds-to-pass` (HOS-611). A
    class outside `names` is counted as `OTHER_CLASS` (and in the free-text
    count) when `names` is given; with `names` None the raw values are kept.
    Returns (counts, free-text count, undated rounds, rounds counted).
    """
    counts: dict[str, int] = {}
    free_text = undated = rounds_in = 0
    for rounds in stores:
        for r in rounds:
            t = _round_time(r)
            if t is None:
                undated += 1
                continue
            if t < since:
                continue
            rounds_in += 1
            for f in r.get("findings", []):
                cls = str(f.get("class") or "")
                if names is not None and cls not in names and cls != OTHER_CLASS:
                    free_text += 1
                    cls = OTHER_CLASS
                counts[cls] = counts.get(cls, 0) + 1
    return counts, free_text, undated, rounds_in


def counted(r: dict) -> bool:
    """A round that completed and had files; `iterations` counts these toward `ROUND_CAP` and `--rounds-to-pass`."""
    return not failed(r) and bool(r.get("files"))


def iterations(rounds: list[dict]) -> int:
    """The review iterations among `rounds`: the counted rounds, a sibling counted once (HOS-615).

    A counted round at the same head as the counted round before it is
    another configuration's review of the same iteration (HOS-600), so two
    configurations per head count one iteration, not two reviewers' worth.
    """
    # HOS-617 (#5430, 2): a sentinel, not None, so a first counted round stored without a head still counts.
    n, last = 0, object()
    for r in rounds:
        if counted(r):
            if r.get("head") != last:
                n += 1
            last = r.get("head")
    return n


def round_config(r: dict) -> str:
    """The configuration a round ran with; a round stored before rounds recorded `config` is DEFAULT_CONFIG (HOS-600)."""
    return r.get("config") or DEFAULT_CONFIG


def rounds_at_head(rounds: list[dict], head: str) -> list[tuple[int, dict]]:
    """(round number, round) of the rounds at the end of `rounds` whose `head` is `head`, oldest first (HOS-600)."""
    n = len(rounds)
    while n and rounds[n - 1].get("head") == head:
        n -= 1
    return list(enumerate(rounds, 1))[n:]


def cmd_rounds_to_pass(days: int, since: datetime) -> int:
    """How many counted rounds the branches of the last `days` days took to pass, and the rule candidates.

    HOS-611 (decision 6). A branch is in the window when its last counted
    round with a readable `at` falls at or after `since`; a counted round with
    no readable `at` is skipped and counted. Anthropic's reference figures for
    the weekly review: 78% after one round, 1.5% needing five or more, 1.32
    mean. A rule candidate is a class (never `other`, never empty) that
    appears, at any severity, in the in-window counted rounds of two or more
    of those branches, passed or not, counted by `_class_counts` as `--classes` counts.

    Review round 2 (CR1): the three numbers count passed branches only. A
    branch has passed when `open_blockers` at its last round's head, through
    the main clone's git and with dismissed findings cleared as the merge gate
    clears them, finds none; the in-window branches that have not are left out
    and counted on their own line, and so are those it cannot tell for (a head
    that is not a full sha, a git failure). A `merge-<sha>` store reviews a
    merge commit, not a branch, and is left out and counted.
    """
    keyed, skipped = stored_keyed_rounds()
    branches: list[list[dict]] = []
    passed: list[list[dict]] = []
    undated = merges = not_passed = 0
    unknown: list[str] = []
    for key, rounds in keyed:
        if key.startswith("merge-"):
            merges += 1
            continue
        dated = []
        for r in rounds:
            if not counted(r):
                continue
            if _round_time(r) is None:
                undated += 1
                continue
            dated.append(r)
        if not dated or _round_time(dated[-1]) < since:
            continue
        branches.append(dated)
        head = rounds[-1].get("head")
        if not (isinstance(head, str) and SHA40.fullmatch(head)):
            unknown.append(f"{key} (its last round's head is not a full commit sha)")
            continue
        try:
            still = open_blockers(rounds, head=head, repo=ROOT, git_run=_git_root)
        except GIT_ERRORS as e:
            unknown.append(f"{key} ({type(e).__name__}: {e})")
            continue
        if still:
            not_passed += 1
        else:
            passed.append(dated)
    n = len(passed)
    sizes = [iterations(b) for b in passed]
    print(f"{n} passed branch(es) whose last counted round falls in the last {days} day(s), "
          f"of {len(keyed)} stored.")
    print(f"not yet passed: {not_passed} (left out)")
    if unknown:
        print(f"{YELLOW}cannot tell whether passed: {len(unknown)} (left out): {', '.join(unknown)}{RESET}")
    if merges:
        print(f"merge-commit reviews: {merges} (left out)")
    of = "of passed branches"
    print(f"  passed after one round ({of}): {100 * sizes.count(1) / n:.1f}%" if n
          else f"  passed after one round ({of}): n/a")
    print(f"  needed 5 or more rounds ({of}): {100 * sum(1 for s in sizes if s >= 5) / n:.1f}%" if n
          else f"  needed 5 or more rounds ({of}): n/a")
    print(f"  mean rounds ({of}): {sum(sizes) / n:.2f}" if n else f"  mean rounds ({of}): n/a")
    if undated:
        print(f"undated rounds skipped: {undated}")
    try:
        names = defect_classes()
    except ReviewRulesMissing as e:
        names, why = None, str(e)
    else:
        why = "REVIEW.md has no defect-class list"
    if names is None:
        print(f"rule candidates: unavailable ({why})")
    else:
        spread: dict[str, int] = {}
        for b in branches:
            for cls in _class_counts([b], since, names)[0]:
                if cls and cls != OTHER_CLASS:
                    spread[cls] = spread.get(cls, 0) + 1
        found = sorted(((c, k) for c, k in spread.items() if k >= 2), key=lambda ck: (-ck[1], ck[0]))
        for cls, k in found:
            print(f"rule candidate: {cls} ({k} branches)")
        if not found:
            print("rule candidates: none")
    print_skipped(skipped)
    return 0


def residue_line(rn: int, i: int, f: dict) -> str:
    """One residue as a markdown list item: round:index, file:line, title and the stored class."""
    # HOS-608 (index 4): the reviewer's title and class through `label`, as the path.
    return (f"- {rn}:{i} {label(f.get('file', '?'))}:{f.get('line', '?')} {label(f.get('title', ''))} "
            f"({label(f.get('class') or 'no class')})")


def cmd_residues(key: str) -> int:
    """Every residue (a finding `blocks` says does not block) of the completed rounds of a stored review.

    HOS-611: one markdown list for HELM to post on the issue; a residue is
    never briefed to the yard. A repeat with the same `file:line:title` is
    printed once, at its first round. Read-only.
    """
    try:
        loaded = load_store(key)
    except (DataPathError, DataRootError) as e:
        print(f"{RED}The branch-reviews store cannot be resolved: {type(e).__name__}: {e}{RESET}", file=sys.stderr)
        return 3
    if loaded is None:
        return 2
    _, state = loaded
    seen: set[str] = set()
    out: list[str] = []
    for rn, r in enumerate(state.get("rounds", []), 1):
        if failed(r):
            continue
        for i, f in enumerate(r.get("findings", []), 1):
            if blocks(f):
                continue
            k = f"{f.get('file')}:{f.get('line')}:{f.get('title')}"
            if k in seen:
                continue
            seen.add(k)
            out.append(residue_line(rn, i, f))
    print(f"Residues of {key} for the issue (not sent to the yard): {len(out)}")
    for ln in out:
        print(ln)
    return 0


def cmd_classes(days: int, since: datetime) -> int:
    """Count findings per class over rounds recorded since `since` (the last `days` days), most frequent first."""
    try:
        names = defect_classes()
    except ReviewRulesMissing as e:
        print(f"{RED}{e}{RESET}", file=sys.stderr)
        return 3
    stores, skipped = stored_rounds()
    counts, free_text, undated, rounds_in = _class_counts(stores, since, names)
    if names is None:
        print(f"{YELLOW}The defect-class list is missing from REVIEW.md; raw class values follow.{RESET}")
    total = sum(counts.values())
    print(f"{total} finding(s) in {rounds_in} round(s) of {len(stores)} stored branch(es), last {days} day(s).")
    for cls, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {n:>5}  {cls or '(no class)'}")
    if free_text:
        print(f"({free_text} of the 'other' were free-text classes outside the list, counted as other)")
    if undated:
        print(f"({undated} round(s) with no readable date left out)")
    print_skipped(skipped)
    return 0


def cmd_verdicts() -> int:
    stores, skipped = stored_rounds()
    total, other = 0, 0
    counts = dict.fromkeys(VERDICTS, 0)
    for rounds in stores:
        for r in rounds:
            for f in r.get("findings", []):
                total += 1
                v = f.get("verdict")
                # HOS-592 review round 6: a list or dict verdict is unhashable; count it as unknown.
                if isinstance(v, str) and v in counts:
                    counts[v] += 1
                elif v is not None:
                    other += 1
    with_v = sum(counts.values()) + other
    share = f"{100 * with_v / total:.1f}%" if total else "n/a"
    print(f"{len(stores)} stored branch(es), {total} finding(s), {with_v} with a verdict ({share}).")
    for v in VERDICTS:
        part = f"{100 * counts[v] / with_v:.1f}%" if with_v else "n/a"
        print(f"  {v:<11} {counts[v]:>5}  {part}")
    if other:
        print(f"  {'unknown':<11} {other:>5}  {100 * other / with_v:.1f}% (a verdict outside {', '.join(VERDICTS)})")
    print_skipped(skipped)
    print_code_review_runs()
    return 0


def code_review_runs() -> tuple[list[dict], list[str]]:
    """Every recorded /code-review run over the stored branches (HOS-627): each store's `code_review_history`,
    or its current `code_review` record when the list is absent; and the store files skipped, each with why."""
    store = data_path("branch-reviews")
    files = sorted(store.glob("*.json")) if store.is_dir() else []
    runs: list[dict] = []
    skipped: list[str] = []
    for fp in files:
        try:
            state = read_store(fp.stem)
        except (StoreUnreadable, ValueError) as e:
            skipped.append(f"{fp.name} (unreadable: {type(e).__name__})")
            continue
        if not isinstance(state, dict):
            continue
        kept = state.get("code_review_history")
        if kept is None:
            kept = [state["code_review"]] if isinstance(state.get("code_review"), dict) else []
        if not isinstance(kept, list):
            skipped.append(f"{fp.name} (code_review_history is not a list)")
            continue
        runs.extend(r for r in kept if isinstance(r, dict))
    return runs, skipped


def print_code_review_runs() -> None:
    """One line per /code-review level: runs, how many incomplete, median and maximum elapsed_min (HOS-627)."""
    runs, skipped = code_review_runs()
    levels = [lv for lv in CODE_REVIEW_LEVELS if any(r.get("level") == lv for r in runs)]
    print(f"/code-review runs recorded: {len(runs)}.")
    for lv in levels:
        mine = [r for r in runs if r.get("level") == lv]
        times = sorted(float(r["elapsed_min"]) for r in mine
                       if isinstance(r.get("elapsed_min"), (int, float)) and not isinstance(r["elapsed_min"], bool))
        stop = sum(r.get("verdict") == "incomplete" for r in mine)
        if times:
            mid = len(times) // 2
            median = times[mid] if len(times) % 2 else (times[mid - 1] + times[mid]) / 2
            timing = f"elapsed_min median {median:g}, max {times[-1]:g} over {len(times)}"
        else:
            timing = "no elapsed_min recorded"
        print(f"  {lv:<7} {len(mine):>4} run(s), {stop} incomplete, {timing}")
    other = sum(r.get("level") not in CODE_REVIEW_LEVELS for r in runs)
    if other:
        print(f"  {other} run(s) with no level or another level")
    print_skipped(skipped)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    ap.add_argument("target", nargs="?", help="a branch name, or a merge commit to review work already merged")
    ap.add_argument("--base", default="main")
    ap.add_argument("--intent-file", type=Path, help="the brief or master instruction the work executed")
    ap.add_argument("--config", default=DEFAULT_CONFIG, choices=sorted(CONFIGS))
    ap.add_argument("--full", action="store_true", help="review the whole branch even if a round exists")
    ap.add_argument("--past-cap", action="store_true",
                    help=f"run a round after {ROUND_CAP} reviewed rounds with blocking findings still open; "
                         f"there it needs --keep-approach")
    ap.add_argument("--keep-approach", metavar="REASON",
                    help="with --past-cap: why the approach stays; required at the cap, stored on the round")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--findings", metavar="KEY", help="list a stored review's findings as round:index; read-only")
    mode.add_argument("--record", nargs=2, metavar=("KEY", "ROUND:INDEX"), help="record the fate of one finding")
    mode.add_argument("--verdicts", action="store_true", help="count recorded verdicts over every stored review")
    mode.add_argument("--security", metavar="KEY", help="record HELM's reading of the yard's /security-review verdict")
    mode.add_argument("--code-review", metavar="KEY",
                      help="record HELM's reading of its /code-review run on the branch")
    mode.add_argument("--classes", action="store_true", help="count findings per defect class over recent rounds")
    mode.add_argument("--residues", metavar="KEY",
                      help="list a stored review's residues (nits and pre-existing findings) for the issue; read-only")
    mode.add_argument("--rounds-to-pass", action="store_true",
                      help="rounds each recent branch took to pass, and the defect classes that recur; read-only")
    ap.add_argument("--answer", type=str.upper, choices=ANSWERS, help="with --record: the yard's answer")
    ap.add_argument("--verdict", type=str.lower, choices=VERDICTS, help="with --record: what the finding proved to be")
    ap.add_argument("--helm-checked", choices=("yes", "no"), help="with --record: whether HELM checked the verdict")
    ap.add_argument("--note", help="with --record or --security: a free note; with --code-review: required and "
                                   "not empty (the run date, the --max-findings cap, the findings and their answers)")
    ap.add_argument("--head", help="with --security or --code-review: the full sha of the head the verdict is "
                                   "for; with --record, required for --verdict fixed and refused otherwise: the "
                                   "full sha of the head HELM read the fix at")
    ap.add_argument("--security-verdict", choices=SECURITY_VERDICTS, help="with --security: clean or findings")
    ap.add_argument("--code-review-verdict", choices=CODE_REVIEW_VERDICTS,
                    help="with --code-review: clean, findings, or incomplete for a run stopped at its hard stop "
                         "(stored, never passes the merge gate)")
    ap.add_argument("--code-review-level", choices=CODE_REVIEW_LEVELS,
                    help="with --code-review, required: the level the /code-review ran at, medium, high or max")
    for dest, _key, kind in CODE_REVIEW_MEASURES:
        ap.add_argument(f"--{dest.replace('_', '-')}", dest=dest, type=_non_negative(kind), default=None,
                        help=f"with --code-review, optional: the run's {dest.replace('_', ' ')} "
                             f"({'minutes, a number' if kind is float else 'a whole number'} >= 0, HOS-627)")
    ap.add_argument("--days", type=int, help=f"with --classes: the window in days (default {DEFAULT_CLASS_DAYS}); "
                                             f"with --rounds-to-pass (default {DEFAULT_PASS_DAYS})")
    args = ap.parse_args()

    stray = not args.record and any(getattr(args, n) is not None for n in RECORD_FLAGS if n != "note")
    if stray:
        return usage_error("--answer, --verdict and --helm-checked go only with --record.")
    # HOS-597: `--security ""` and `--code-review ""` are given, not absent, so
    # the two modes are tested with `is not None` and an empty key reaches
    # load_store, which refuses it by name.
    security, code_review = args.security is not None, args.code_review is not None
    if args.note is not None and not (args.record or security or code_review):
        return usage_error("--note goes only with --record, --security or --code-review.")
    if args.head is not None and not (security or code_review or args.record):
        return usage_error("--head goes only with --record, --security or --code-review.")
    if args.security_verdict is not None and not security:
        return usage_error("--security-verdict goes only with --security.")
    if args.code_review_verdict is not None and not code_review:
        return usage_error("--code-review-verdict goes only with --code-review.")
    if args.code_review_level is not None and not code_review:
        return usage_error("--code-review-level goes only with --code-review.")
    measures = {key: getattr(args, dest) for dest, key, _kind in CODE_REVIEW_MEASURES}
    if not code_review and any(v is not None for v in measures.values()):
        return usage_error("--elapsed-min, --tokens, --agents, --findings-important and --findings-other go only "
                           "with --code-review.")
    if args.days is not None and not (args.classes or args.rounds_to_pass):
        return usage_error("--days goes only with --classes or --rounds-to-pass.")
    # HOS-611 (decision 4): a reason to keep the approach is asked only past the cap.
    if args.keep_approach is not None and not args.past_cap:
        return usage_error("--keep-approach goes only with --past-cap.")
    residues = args.residues is not None
    if (args.findings is not None or args.record or args.verdicts or security or code_review or args.classes
            or residues or args.rounds_to_pass):
        if args.target:
            return usage_error("--findings, --record, --verdicts, --security, --code-review, --classes, --residues "
                               "and --rounds-to-pass take no review target.")
        if args.findings is not None:
            return cmd_findings(args.findings)
        if residues:
            return cmd_residues(args.residues)
        if args.record:
            # HOS-591: the store is HELM's; the relay trusts it, so a yard never writes it.
            require_main_clone(__file__)
            return cmd_record(args.record[0], args.record[1], args)
        if security:
            require_main_clone(__file__)
            return cmd_security(args.security, args.head, args.security_verdict, args.note)
        if code_review:
            require_main_clone(__file__)
            return cmd_code_review(args.code_review, args.head, args.code_review_verdict, args.note,
                                   args.code_review_level, measures)
        if args.classes or args.rounds_to_pass:
            days = (DEFAULT_CLASS_DAYS if args.classes else DEFAULT_PASS_DAYS) if args.days is None else args.days
            if days < 1:
                return usage_error(f"--days must be 1 or more, not {days}.")
            # HOS-592 review round 6: a window reaching before year 1 overflows the date.
            try:
                since = datetime.now(timezone.utc) - timedelta(days=days)
            except OverflowError:
                return usage_error(f"--days {days} reaches before the earliest date Python can hold; give fewer days.")
            try:
                return cmd_classes(days, since) if args.classes else cmd_rounds_to_pass(days, since)
            except (DataPathError, DataRootError) as e:
                print(f"{RED}The branch-reviews store cannot be resolved: {type(e).__name__}: {e}{RESET}",
                      file=sys.stderr)
                return 3
        try:
            return cmd_verdicts()
        except (DataPathError, DataRootError) as e:
            print(f"{RED}The branch-reviews store cannot be resolved: {type(e).__name__}: {e}{RESET}", file=sys.stderr)
            return 3
    if not args.target:
        return usage_error("No review target: give a branch or a merge commit, or one of --findings, --record, "
                           "--verdicts, --security, --code-review, --classes, --residues, --rounds-to-pass.")
    # A review round writes the store (HOS-591): refused before any model is called.
    require_main_clone(__file__)
    intent = ""
    if args.intent_file:
        # HOS-617 (#5430, 0): a missing or non-UTF-8 file is a usage error, exit 2 with one line, never a
        # traceback's exit 1, which means findings. Read before git or any model runs.
        try:
            intent = args.intent_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            why = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
            return usage_error(f"--intent-file {label(args.intent_file)} cannot be read as UTF-8 text "
                               f"({type(e).__name__}: {label(why)}). Nothing reviewed.")

    try:
        base, head, key = resolve(args.target, args.base)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as e:
        # Review round 11 (finding 13): a git that fails or hangs is exit 3, never a traceback's exit 1, which
        # means findings; a branch sharing no history with main fails its merge-base here.
        print(f"{RED}The review did not happen: git could not resolve {args.target!r} against {args.base!r} "
              f"({type(e).__name__}: {e}). Nothing recorded.{RESET}", file=sys.stderr)
        return 3
    try:
        state = read_store(key) or {"target": args.target, "rounds": []}
    except (StoreUnreadable, ValueError) as e:
        # ValueError: a key that is no plain file stem (HOS-598, F13).
        return usage_error(f"The stored review of {args.target} cannot be read: {e}")
    except (DataPathError, DataRootError) as e:
        print(f"{RED}The branch-reviews store cannot be resolved: {type(e).__name__}: {e}{RESET}", file=sys.stderr)
        return 3
    rounds = state.get("rounds", [])
    if not _countable(rounds):
        return usage_error(f"The stored review of {args.target} is malformed: its rounds or findings are not lists "
                           f"of objects.")
    # Review round 8 (N27): a stored head reaches git as an argument (the next round's diff base, a finding's
    # origin), so one that is not exactly 40 lower-case hex characters, an option such as --output=<file>
    # included, makes the store malformed and is never used.
    if not all(isinstance(r.get("head"), str) and SHA40.fullmatch(r["head"]) for r in rounds):
        return usage_error(f"The stored review of {args.target} is malformed: a round's head is not a full commit "
                           f"sha (40 lower-case hex characters).")
    # HOS-597 round 6: what this round saw, compared again under the lock below.
    seen = [(r.get("at"), r.get("head")) for r in rounds if isinstance(r, dict)]
    earlier = [f for r in rounds for f in r.get("findings", [])]

    # Review round 9 (I1 c, d): a fixed record is judged at this head, here and in the summary alike; HOS-611:
    # through the main clone's git, so a record holds past a commit that leaves the finding's file untouched.
    cleared = functools.partial(dismissed, head=head, repo=ROOT, git_run=_git_root)
    # A round with no reviewable file called no model and does not count (HOS-598).
    reviewed = iterations(rounds)
    try:
        still = open_blockers(rounds, head=head, repo=ROOT, git_run=_git_root)
    except GIT_ERRORS as e:
        return cannot_tell(e)
    # HOS-611 (decision 4): an empty or whitespace-only reason is no reason. Checked before the
    # already-reviewed return below, so an unchanged head at the cap is exit 2 too, never exit 1
    # (review round 1, finding 1). The exits above it cannot see the cap and are 2 or 3 already.
    reason = (args.keep_approach or "").strip()
    if args.past_cap and reviewed >= ROUND_CAP and still and not reason:
        return usage_error(f"{reviewed} reviewed rounds and blocking findings are still open: --past-cap needs "
                           f"--keep-approach \"<why the approach stays>\", which the round stores. Nothing reviewed.")
    # HOS-600: "already reviewed" is per head AND config. Among the rounds at the end of the store that saw this
    # head, the latest non-failed round of this configuration decides: complete (not `partial`) and it is not
    # run again. A failed attempt is passed over (branch review round 1, 1:2), because the merge gate reads the
    # last non-failed round and a failed one changes nothing there. /code-review max finding 0: a truncated one
    # is not passed over, and the round is run again when the store's last non-failed round, the one the gate
    # reads, is truncated (of any configuration), or the gate would refuse this head for ever. Another
    # configuration at the same head runs its own round. A round stored before rounds recorded `config` counts
    # as DEFAULT_CONFIG. Only the trailing rounds at this head are read, so a head the branch left and came
    # back to is reviewed again, as before, and the chain the merge gate checks stays unbroken.
    done_here = [(n, x) for n, x in rounds_at_head(rounds, head) if not failed(x)]
    mine = next(((n, x) for n, x in reversed(done_here) if round_config(x) == args.config), None)
    if mine and not partial(mine[1]) and not partial(done_here[-1][1]) and not args.full:
        mine_n, mine_r = mine
        print(f"{BOLD}Already reviewed at {head[:12]} by {args.config} (round {mine_n}); nothing new to "
              f"review.{RESET}")
        try:
            lines = summary_lines(mine_r["findings"], mine_r.get("dropped_nits", 0), cleared=cleared)
        except GIT_ERRORS as e:
            return cannot_tell(e)
        for ln in lines:
            print(ln)
        print_open([f for f in still if not any(f is x for x in mine_r["findings"])])
        return 1 if still else uncovered(rounds, head, base, key != store_key(args.target))

    if reviewed >= ROUND_CAP and still and not args.past_cap:
        print(f"{RED}{RECONSIDER.format(n=reviewed)}{RESET}")
        print_open(still)
        return 1

    # Review round 8 (I2): chained from the last COMPLETE round, so a failed or partial round no longer
    # forces the next one to review the whole branch; none complete, and the round is whole-branch.
    anchor_n, anchor = next(((n, x) for n, x in reversed(list(enumerate(rounds, 1)))
                             if not failed(x) and not partial(x)), (0, None))
    # HOS-600: when that round saw this very head (another configuration reviewed it), this round reviews the
    # same range as that one: from the head it chained from, or the whole branch when it was whole-branch. A
    # chain from this head itself would be an empty diff, and `coverage_problem` accepts such a sibling round.
    if anchor and anchor.get("head") == head:
        sibling = anchor
        anchor_n, anchor = (0, None) if sibling.get("scope") == "whole branch" else next(
            ((n, x) for n, x in reversed(list(enumerate(rounds, 1)))
             if not failed(x) and not partial(x) and x.get("head") == sibling.get("diff_base")), (0, None))
    since = None
    if anchor and not args.full and anchor.get("head"):
        if anchor.get("base") == base:
            since = anchor["head"]
        else:
            # HOS-598 review round 5 (D4): last head..head can hold main's own work, and a chain from
            # another base covers nothing. Review round 7 (N15): the base is all this knows differs.
            print(f"{YELLOW}This round's base {base[:12]} differs from the last complete round's "
                  f"{str(anchor.get('base'))[:12]}; this round reviews the whole branch, and what is still open "
                  f"stays open unless a part of it shows the lines and names it fixed.{RESET}")
    diff_base = since or base
    try:
        diff = raw_diff(ROOT, diff_base, head, prose_context=3)
    except (RuntimeError, ValueError) as e:
        # Review round 7 (I6): a diff git printed in a form this cannot read is no review, never a clean one.
        # Review round 8 (I6): bytes that are not UTF-8 raise UnicodeDecodeError, a ValueError, here too.
        print(f"{RED}The review did not happen: the diff of {diff_base[:12]}..{head[:12]} could not be read "
              f"({type(e).__name__}: {e}). Nothing recorded.{RESET}", file=sys.stderr)
        return 3
    parts, files, truncated, part_files = numbered_parts(diff)
    if not files:
        # Review round 9 (I3 b): only when git, asked with no pathspec, lists nothing the diff should have shown.
        try:
            unseen = unshown_change(diff_base, head)
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as e:
            # Review round 11 (finding 13): a git that cannot run or hangs says so, exit 3.
            unseen = (f"The review did not happen: git diff --raw between {diff_base[:12]} and {head[:12]} could "
                      f"not run ({type(e).__name__}: {e}). Nothing recorded.")
        if unseen is not None:
            print(f"{RED}{unseen}{RESET}", file=sys.stderr)
            return 3
        # HOS-598 (F4): still recorded below, for this head, with no model call,
        # or the gate's advice to run this command again would loop.
        print(f"{YELLOW}No reviewable change between {diff_base[:12]} and {head[:12]}; a round with no "
              f"finding is recorded for this head.{RESET}")

    try:
        log = git(ROOT, "log", "--no-merges", "--format=%B%n---", f"{base}..{head}")
    except (RuntimeError, ValueError) as e:
        # Review round 8 (I6): the commit messages are part of what the reviewer is given.
        print(f"{RED}The review did not happen: the commit messages of {base[:12]}..{head[:12]} could not be "
              f"read ({type(e).__name__}: {e}). Nothing recorded.{RESET}", file=sys.stderr)
        return 3
    intent = (intent + "\n\nBranch commit messages:\n" + log).strip()

    cfg = CONFIGS[args.config]
    begin_run()  # one model choice per run (A9), never an earlier run's (HOS-609)
    # "Already reported" is what is still open plus the earlier nits; a finding
    # resolved since is left out, so the same defect brought back is raised again.
    # A pre-existing bug or security finding is left out too: a later change can
    # make it reachable, and then it must be raised again and block.
    # A blocking finding HELM recorded as dismissed is still listed, so it is not raised again as new.
    # Review round 7 (I4): a whole-branch round is told too, because it no longer resets what is open.
    # Review round 9 (I1 e): a finding a fixed record clears at this head is left out, so a defect brought
    # back is raised again; since HOS-611 a fixed record clears at its own head and at every later head whose
    # commits leave the finding's file untouched, so only after a commit that touches that file is the finding
    # told to the reviewer as open. I2: a truncated round's resolutions credit nothing here either
    # (`open_blockers`).
    try:
        already = ([f for f in open_blockers(rounds, include_dismissed=True)
                    if not (f.get("verdict") == FIXED_VERDICT and cleared(f))]
                   + [f for f in earlier if f.get("severity") == "nit"]) if rounds else None
    except GIT_ERRORS as e:
        return cannot_tell(e)
    # HOS-598 review rounds 3 and 4 (P3): each earlier finding's lines, mapped to this head before the
    # reviewer is told about them, and used again to decide which split part showed them.
    cache: dict = {}
    born = origins(rounds)
    where: list[frozenset | None] = []
    told: list[dict] | None = [] if already else None
    for f in already or []:
        if "ambiguous_paths" in f:
            # Review round 10 (bug 2): its label named two stored paths, so it has no one file to map; no
            # part can name it fixed, and the reviewer is told it as it was raised.
            where.append(None)
            told.append(f)
            continue
        try:
            at = relocate(f, born.get(id(f)), head, cache)
            # Review round 7 (I4): a whole-branch diff runs from the fork point, which no finding was
            # raised on, so a finding's points there are its lines at the head, as that diff numbers them.
            # Review round 8 (I5): only when its file changed since the finding was raised.
            # Review round 9 (I6): a finding raised after diff_base (by a truncated round the chain skips)
            # takes its points as the whole-branch case does, the lines the reviewer is told.
            origin = born.get(id(f))
            if since and (origin is None or is_ancestor(origin, diff_base)):
                where.append(vouch_points(f, origin, diff_base, head, cache))
            else:
                where.append(at if at and changed_since(origin, head, f.get("file")) else None)
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"{YELLOW}Cannot map {label(f.get('file'))} to {head[:12]} ({label(str(exc))}); no part can name "
                  f"that finding fixed.{RESET}", file=sys.stderr)
            at = None
            where.append(None)
        told.append({**f, "line": min(at), "end_line": max(at)} if at else f)
    done: list[Review] = []
    if cfg.eyes == EYES_CODE_REVIEW and len(parts) > 1:
        # HOS-590: the built-in /code-review reviews the copy's whole diff at once, so the parts are one
        # review: every part's text and every file it showed, never the same diff reviewed once per part.
        merged: dict[str, frozenset] = {}
        for shown in part_files:
            for path, pts in shown.items():
                merged[path] = merged.get(path, frozenset()) | pts
        parts, part_files = ["\n".join(parts)], [merged]
    try:
        with contextlib.ExitStack() as stack:
            # HOS-590: a configuration that reads the tree, or proves its findings, reads one throwaway copy
            # of diff_base..head, made once for every part of this round.
            work = stack.enter_context(branch_copy(Tree(ROOT, diff_base, head))) if cfg.needs_tree and parts else None
            for part, shown in zip(parts, part_files, strict=True):
                # The tree goes only to a configuration that reads it; every other call keeps its old shape.
                eyes = {"tree": work} if work is not None else {}
                done.append(review(cfg, part, intent, already=told, paths=list(shown), **eyes))
                if done[-1].error:
                    break
    except ReviewRulesMissing as e:
        # HOS-598: not a finding (exit 1); the review did not happen (exit 3), and nothing is recorded.
        print(f"{RED}The review did not happen: {e}. Nothing recorded.{RESET}", file=sys.stderr)
        return 3
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        # HOS-590: the copy could not be built; no review ran.
        print(f"{RED}The review did not happen: the review copy of {diff_base[:12]}..{head[:12]} could not be "
              f"built ({type(e).__name__}: {label(str(e))}). Nothing recorded.{RESET}", file=sys.stderr)
        return 3
    r = (merge_parts(done, part_files, already, where) if done
         else Review([], "no reviewable change", 0.0, 0, 0, extra={"resolved": [], "models_called": []}))
    dropped_repeats = 0
    resolved: list[str] = []
    if already and not r.error:
        ids = set(r.extra.get("resolved", []))
        # Review round 5 (D3): by address, so a resolution removes only the finding it names.
        address = {id(x): f"{rn}:{j}" for rn, rd in enumerate(rounds, 1) for j, x in enumerate(rd.get("findings", []), 1)}
        resolved = [address[id(f)] for i, f in enumerate(already, 1) if f"R{i}" in ids and blocks(f)]
        # HOS-598: an earlier finding this answer names fixed is no reason to drop a new one.
        still = [f for i, f in enumerate(already, 1) if f"R{i}" not in ids]
        kept = [f for f in r.findings if not repeats(f, still)]
        dropped_repeats = len(r.findings) - len(kept)
        r.findings = kept
    if not r.error:
        overrule_pre_existing(r.findings, head, base if key != store_key(args.target) else None)

    scope = f"since round {anchor_n} ({since[:12]})" if since else "whole branch"
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "base": base, "head": head,
             "diff_base": diff_base, "scope": scope, "config": cfg.name, "model": recorded_model(cfg, r), "rules": cfg.sends_rules,
             "files": files,
             "truncated": bool(truncated), "truncated_added": truncated.added,
             "truncated_context": truncated.context,
             "parts": len(parts), "seconds": round(r.seconds, 1), "findings": r.findings,
             "dropped_nits": r.dropped_nits, "dropped_repeats": dropped_repeats, "resolved": resolved,
             "summary": r.summary, "error": r.error}
    if args.past_cap and reason:
        entry["past_cap_reason"] = reason
    # HOS-597: the store is re-read under the lock and only this round's entry is
    # appended, so a --security, --code-review or --record written while this
    # round waited on its model survives. A round that ran but could not be
    # recorded still prints what it found, then exits 3: the model call is paid
    # and its findings are not lost with the store write.
    # Review round 9 (I1 d): what the gate will see is judged before the store is written, so a git that
    # cannot say whether a file changed records nothing. Review round 10 (bug 1): judged under the lock, from
    # the rounds as re-read there plus this entry, so a record HELM changed while this round waited on its
    # model (a dismissal withdrawn) is what the exit and the printed blockers say, as the merge gate judges.
    carried: list[dict] = []
    blocking_now: list[dict] = []
    lines: list[str] = []
    unrecorded = None
    out = None
    require_main_clone(__file__)  # HOS-598 (F8): in the writer, not only before the model calls
    try:
        out = data_write_dir("branch-reviews") / f"{key}.json"
        with store_locked():
            try:
                state = read_store(key) or {"target": args.target, "rounds": []}
            except StoreUnreadable as e:
                unrecorded = f"the stored review of {args.target} became unreadable during the round ({e})"
            else:
                rounds = state.setdefault("rounds", [])
                if not isinstance(rounds, list):
                    unrecorded = f"the stored review of {args.target} has no list of rounds"
                elif [(x.get("at"), x.get("head")) for x in rounds if isinstance(x, dict)] != seen:
                    # Another round landed while this one waited on its model: its
                    # cap and "already reviewed" checks read a store that is gone,
                    # and an older head landing last would reset the open findings.
                    unrecorded = (f"another review round of {args.target} was recorded while this one ran, "
                                  f"so its checks read a stale store")
                else:
                    if not r.error:
                        try:
                            carried = [f for f in open_blockers([*rounds, entry], head=head, repo=ROOT,
                                                                git_run=_git_root)
                                       if not any(f is x for x in r.findings)]  # HOS-608 nit 16: by identity
                            # Review round 7: a new finding is dismissed only by its own record, which it cannot
                            # carry yet.
                            blocking_now = [f for f in r.findings if blocks(f) and not cleared(f)]
                            lines = summary_lines(r.findings, r.dropped_nits, cleared=cleared)
                        except GIT_ERRORS as e:
                            # Review round 11 (finding 9): the round ran, so its findings are printed below
                            # and it exits 3; nothing is written.
                            unrecorded = f"cannot tell which blockers are open ({type(e).__name__}: {e})"
                    if unrecorded is None:
                        rounds.append(entry)
                        atomic_write_text(out, json.dumps(state, indent=1) + "\n")
    except STORE_ERRORS as e:
        unrecorded = f"{type(e).__name__}: {e}"
    if unrecorded is not None:
        print(f"{BOLD}Review of {args.target}{RESET}: {base[:12]}..{head[:12]}, {scope}, {len(files)} file(s), "
              f"{cfg.name} ({recorded_model(cfg, r)}), {r.seconds:.0f}s, NOT recorded, parts: {len(parts)}")
        if r.error:
            print(f"{RED}The review did not happen: {label(r.error)}.{RESET}")
        else:
            for ln in summary_lines(r.findings, r.dropped_nits):
                print(ln)
        print(f"{RED}The round ran but was not recorded: {label(unrecorded)}. The merge gate cannot see it; run the "
              f"review again once the store is repaired. This is not a clean result.{RESET}", file=sys.stderr)
        return 3

    print(f"{BOLD}Review of {args.target}{RESET}: {base[:12]}..{head[:12]}, {scope}, {len(files)} file(s), "
          f"{cfg.name} ({recorded_model(cfg, r)}), {r.seconds:.0f}s, round {len(rounds)}, parts: {len(parts)}")
    if r.error:
        # HOS-615 (w319 /code-review max 1): the error can carry a transport's or the child's own text.
        print(f"{RED}The review did not happen: {label(r.error)}. This is not a clean result.{RESET}")
        print(f"Recorded: {out}")
        return 3
    colour = RED if blocking_now or carried else GREEN
    print(colour + lines[0] + RESET)
    for ln in lines[1:]:
        print(ln)
    if dropped_repeats:
        print(f"({dropped_repeats} nit(s) repeating an earlier round dropped)")
    if resolved:
        print(f"({len(resolved)} earlier finding(s) named fixed by this diff)")
    # HOS-611 (M016.1 as rewritten 2026-12-13): nits and pre-existing findings are recorded on the issue by
    # HELM and never sent back to the yard for a fix round.
    residues = [residue_line(len(rounds), i, f) for i, f in enumerate(r.findings, 1) if not blocks(f)]
    if residues:
        print("Residues for the issue (not sent to the yard):")
        for ln in residues:
            print(ln)
    print_open(carried)
    if truncated.added:
        print(f"{YELLOW}PARTIAL: at least one added diff line was longer than the size limit and was cut; the rest "
              f"of each such line was not reviewed. This is not a clean result, the round is not reused, and a rerun, "
              f"--full included, cuts the same line again: shorten the line in the branch, or HELM reviews it "
              f"by hand and decides.{RESET}")
    elif truncated.context:
        # HOS-617: every added line was reviewed, so the round is complete; what was not read is said.
        print(f"{YELLOW}Note: at least one removed or context diff line was longer than the size limit and was "
              f"cut; every added line was reviewed, so the round counts as complete.{RESET}")
    print(f"Recorded: {out}")
    if blocking_now or carried:
        # The yard that receives these answers each one as FIX, CONTEST (with
        # evidence the reviewer could read) or ESCALATE.
        print("Triage for the yard (blocking findings only): FIX / CONTEST / ESCALATE, "
              ".claude/skills/goldfish/references/triage.md")
        if iterations(rounds) >= ROUND_CAP:
            print(f"{YELLOW}{RECONSIDER.format(n=ROUND_CAP)}{RESET}")
        return 1
    return 3 if truncated.added else uncovered(rounds, head, base, key != store_key(args.target))


def _git_root(*args: str) -> subprocess.CompletedProcess:
    """git in ROOT, which require_main_clone made the main clone, as the relay asks its own."""
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=30, env=git_env())


#: HOS-611: what a pre-existing mark overridden by the branch's own added lines is stored with.
OVERRIDDEN = "added by this branch since the fork point"


def added_lines(fork: str, head: str, path: str) -> tuple[tuple[int, int], ...]:
    """The new-side lines of `path` that `git diff -U0 <fork>..<head>` shows as added, as (first, last) intervals.

    Contract (M039, HOS-611), git-diff(1) unified hunks, MEASURED 2026-12-13
    on git 2.56.1 in this repository's history: with
    `-U0` each hunk header is `@@ -a[,b] +c[,d] @@`, the count omitted when it
    is 1 (`@@ -482 +486 @@`), `+c,0` when the hunk adds nothing
    (`@@ -477,0 +478,3 @@` adds new lines 478 to 480); the added lines are
    `c` to `c + d - 1`. `--no-renames`, so a file the branch renamed counts as
    added whole. Review round 2 (CR2): read as bytes, decoded strictly as UTF-8 and split at LF only, as
    `relocate` reads its diff, and kept as intervals, so no hunk count, however large, builds a set; a hunk
    adding nothing (`+c,0`) gives no interval. Raises RuntimeError when git exits non-zero (`git_bytes`),
    and UnicodeDecodeError, a ValueError, on a diff that is not UTF-8.
    """
    text = git_bytes(ROOT, "diff", "-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff", "--no-textconv",
                     "--no-renames", fork, head, "--", f":(literal){path}").decode("utf-8")
    spans = ((int(m.group(3)), int(m.group(4) or 1)) for m in map(_HUNK_SPAN.match, split_lf(text)) if m)
    return tuple((c, c + d - 1) for c, d in spans if d > 0)


def overrule_pre_existing(findings: list[dict], head: str, merged_base: str | None) -> None:
    """Clear the pre-existing mark of each finding whose lines the branch itself added since the fork point.

    HOS-611 (report section 5): from round 2 on the reviewer sees only the diff
    since the previous round, so it can call a defect in code the branch added
    in an earlier round pre-existing; Anthropic's pre-existing means "in the
    codebase before this PR". For each finding marked `pre_existing`, its span
    (`lines_of`) is checked against the lines the branch added in its file
    since the fork point of main and `head` (`merged_base` instead, for a
    merge commit under review, whose base is its own fork point). When one is
    added, `pre_existing` becomes false and `pre_existing_overridden` says why,
    so the finding blocks like any other. When git fails, the fork point
    cannot be read or is None, the finding has no usable span, or it carries
    `ambiguous_paths`, the reviewer's mark stays and one line says which.
    """
    marked = [f for f in findings if f.get("pre_existing")]
    if not marked:
        return
    fork: str | None = merged_base
    why = None
    if fork is None:
        try:
            fork = fork_point(_git_root, head)
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as e:
            why = f"the fork point cannot be read ({type(e).__name__}: {e})"
        else:
            if fork is None:
                why = "the head shares no history with main"
    cache: dict[str, tuple[tuple[int, int], ...]] = {}
    for f in marked:
        where = f"{label(f.get('file', '?'))}:{f.get('line', '?')}"
        if why is None and "ambiguous_paths" in f:
            reason = "its label named more than one path"
        elif why is None and not lines_of(f):
            reason = "it has no usable line span"
        else:
            reason = why
        if reason is None:
            path = f.get("file")
            try:
                if not isinstance(path, str) or not path:
                    raise ValueError("no file")
                if path not in cache:
                    cache[path] = added_lines(fork, head, path)
            except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as e:
                reason = f"git could not say which lines the branch added ({type(e).__name__}: {e})"
            else:
                lo, hi = min(lines_of(f)), max(lines_of(f))
                if any(first <= hi and lo <= last for first, last in cache[path]):
                    f["pre_existing"] = False
                    f["pre_existing_overridden"] = OVERRIDDEN
                    print(f"{YELLOW}Pre-existing mark overridden at {where}: {OVERRIDDEN}; it blocks.{RESET}")
                continue
        print(f"{YELLOW}Pre-existing mark kept at {where}, unchecked: {reason}.{RESET}")


def uncovered(rounds: list[dict], head: str, base: str, merged: bool) -> int:
    """0 when the recorded rounds cover `head` as the merge gate checks, else 3, saying why.

    Review round 7 (N14): "nothing blocks the merge" with exit 0 was printed for
    rounds the gate refuses (a chain from another base, a round without the
    review rules), so the yard was told it could merge and the relay refused.
    Review round 7 (B3): a branch is judged from the fork point of `main` and
    `head`, the gate's own start, never the `--base` this run was given, which
    can narrow the round to nothing. `merged` marks a merge commit under review,
    whose `base` is already its own fork point and which no gate merges.
    """
    if not merged:
        try:
            base = fork_point(_git_root, head)
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as e:
            print(f"{RED}The fork point of main and {head[:12]} cannot be read ({type(e).__name__}: {e}), so "
                  f"whether the rounds cover the head is unknown.{RESET}", file=sys.stderr)
            return 3
        if base is None:
            print(f"{YELLOW}{head[:12]} shares no history with main, so the merge gate will refuse it.{RESET}")
            return 3
    try:
        gap = coverage_problem(rounds, head, base)
    except StoreMalformed as e:
        gap = str(e)
    if gap is None:
        return 0
    print(f"{YELLOW}Nothing blocks, but the merge gate will refuse: {gap}. Run this command again with "
          f"--full, no --base (the gate starts at the fork point of main), and a configuration that sends the "
          f"review rules (the default {DEFAULT_CONFIG} does).{RESET}")
    return 3


if __name__ == "__main__":
    sys.exit(main())
