#!/usr/bin/env python3
"""The risk tier of a branch, from the paths it changes (HOS-594).

Usage (library):

    from scripts.utils.risk_tier import changed_paths, tier
    level, reasons = tier(changed_paths(git_run, fork, head), git_run=git_run, revs=[head, main_tip])

`tier(paths)` answers `("low" | "normal" | "high", [reasons])`. High wins over
everything:

* high: `AGENTS.md` itself, which defines the security-critical list below;
  a path `GATE_AND_ENFORCEMENT` matches (the files defining the tier and the
  gate, and those registering or arming enforcement);
  a path under `.claude/hooks/`, `config/` or `scripts/templates/systemd/`;
  a `scripts/install-*-timer.sh`; a path whose text occurs anywhere in the
  raw bytes of a unit template in the commit judged, read through git, so both
  `{{WORKSPACE}}/<path>` and the relative `<path>` a unit runs from
  `WorkingDirectory={{WORKSPACE}}` count (a plain byte search, never a parse
  or a decode: a false high is acceptable, a false normal is not); a file or
  directory prefix listed in the AGENTS.md paragraph that starts with the bold
  "Which files are security-critical here." and ends at the next blank line,
  read through git at every commit in `revs`, the lists united; or a path whose lowercased name holds `auth`,
  `permission`, `crypt` or `guard`. An AGENTS.md that cannot be read, a
  paragraph not found or one that yields no path, and unit templates that
  git cannot list or read at that commit, or of which it lists none, each
  make the tier high with that reason: fail toward the reinforced review.
* low: every path is documentation (`*.md` outside `.claude/`) or under
  `reference/`.
* normal: everything else, and an empty diff.

Each reason names the path and the rule that matched. Operator decision
2026-12-11 (quoted in HOS-594): "High-risk changes do not wait for him. They
get the reinforced review (best eval config plus per-finding verification plus
/security-review) and one Telegram line after the merge." The mapping of those
three terms to mechanisms is HELM's, recorded in `scripts/herdr-relay.py`'s
merge gate.

AGENTS.md and the unit templates are read through git at every commit in
`revs` (HOS-618, HOS-620): the tree judged and main's tip, so neither a
template or a listed path main gained after the fork nor one the branch
carries is missed, and no symlinked or FIFO AGENTS.md in a checkout can steer
or hang the tier. A branch that edits AGENTS.md or a template is high by that
path whatever the file then says, so it cannot lower its own tier by editing
the list it is judged by.

`tier(..., strict=True)` (HOS-620) raises RuntimeError instead of answering
high when a read fails (git exits non-zero, a list does not parse, no commit
given) and no path is high on what did read. `--notify-high-merge` uses it: a
branch high only by a read failure sends nothing, because a false high-risk
notice is worse than none, while a branch high on its own paths still answers
high with the failures among its reasons, so its notice is never lost to a read
failure. The merge gate keeps the default and fails high.

The review classes (HOS-627, replacing HOS-625's two lanes):
`inert_paths(git_run, base, head)` names the changed paths whose change is
comment-only (a modified `.py` file whose token stream, comments and blank
lines dropped, is unchanged, and no directive comment is added, removed or
moved); `review_class(...)` answers critical, bounded or standard, in
that order, the first that applies: critical for a high tier or a path
under `FAST_LANE_BARRED_PREFIXES` or equal to `FAST_LANE_BARRED_FILE`;
bounded when every changed path (at least one) is inert, or when
`eligible(..., skip=inert)` passes (low or normal tier, at most
`FAST_LANE_MAX_LINES` added plus removed lines and `FAST_LANE_MAX_FILES`
files over the non-inert paths, no binary, symlink, submodule or mode
change); standard otherwise, and every non-critical branch while
`FAST_LANE_ON` is False. Size never lowers a high branch, and a data file is
never inert. HOS-627 fix round 3: no class skips /code-review; an inert path
leaves the tier, so a comment-only edit outside the barred paths never
forces a max run by itself, and an all-inert branch keeps the light review
of the bounded class. The merge gate computes all of it with the main
clone's copy of this module, never the branch's, so a branch never chooses
its own class, a change to this file included.
"""
from __future__ import annotations

import ast
import fnmatch
import io
import os
import re
import subprocess
import tokenize
from collections import Counter
from typing import Callable, Iterable

HIGH_PREFIXES = (".claude/hooks/", "config/", "scripts/templates/systemd/")
# AGENTS.md holds the security-critical list this module reads; editing it at
# normal tier would let a branch change the rules it is judged by in later
# merges (review-branch round 1 note, HELM brief of round 2).
HIGH_FILES = ("AGENTS.md",)
# The files that define the tier and the merge gate, and everything that
# registers or arms enforcement (hooks, commit and push gates, CI, installers,
# the own-sink notifier). A branch editing one of them changes how every later
# branch is judged or guarded, so it never passes at normal or low tier
# (/code-review max of 9ca2bb05, findings 1 and 2). fnmatch patterns; `*`
# also matches `/`, so `.github/*` is the whole tree under it.
GATE_AND_ENFORCEMENT = (
    "scripts/utils/risk_tier.py", "scripts/herdr-relay.py", "scripts/review-branch.py",
    "scripts/utils/branch_review_store.py", "scripts/utils/diff_review.py", "REVIEW.md",
    ".claude/settings.json", ".pre-commit-config.yaml", ".github/*", "scripts/setup-platform.sh",
    "scripts/install-*.sh", "scripts/install-git-hooks.py", "scripts/utils/telegram_notify.py",
    # The commit and push gates themselves (this round's /security-review, measured normal before):
    # the pre-push hooks install-git-hooks.py copies into place, the check-* gates .pre-commit-config.yaml
    # registers, the push path that runs the push-time scan, and the brief gate.
    ".githooks/*", "scripts/check-*.py", "scripts/push-all.py", "scripts/herdr-brief.py",
)
TIMER_INSTALLER = "scripts/install-*-timer.sh"
NAME_WORDS = ("auth", "permission", "crypt", "guard")
AGENTS_HEADING = "**Which files are security-critical here.**"
PATH_SUFFIXES = (".py", ".sh", ".md", ".json", ".yaml")
TEMPLATES_REL = HIGH_PREFIXES[2]
_BACKTICKED = re.compile(r"`([^`\n]+)`")


def security_critical(git_run: Callable[..., subprocess.CompletedProcess], rev: str) -> tuple[list[str], str | None]:
    """(paths and directory prefixes of the AGENTS.md list at `rev`, None) or ([], why the list could not be read).

    HOS-620: read through git, `git cat-file blob <rev>:AGENTS.md`, like the
    unit templates, never the checkout's filesystem: a symlinked AGENTS.md could
    steer the list and a FIFO could hang the gate. An OSError or a timeout
    raised by `git_run` is a read failure like a non-zero exit, handled here at
    the call (K008). One read, so no partial list can be lost (HOS-620 round 3).
    """
    try:
        proc = git_run("cat-file", "blob", f"{rev}:AGENTS.md")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"AGENTS.md unreadable at {rev[:12]} ({type(exc).__name__}: {exc})"
    if proc.returncode != 0:
        err = proc.stderr
        err = err.decode("utf-8", "replace") if isinstance(err, bytes) else (err or "")
        return [], f"AGENTS.md unreadable at {rev[:12]} (exit {proc.returncode}: {err.strip()[:300]})"
    raw = proc.stdout if isinstance(proc.stdout, bytes) else os.fsencode(proc.stdout)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [], f"AGENTS.md at {rev[:12]} is not UTF-8 ({exc})"
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(AGENTS_HEADING)), None)
    if start is None:
        return [], f"AGENTS.md at {rev[:12]} has no paragraph starting {AGENTS_HEADING!r}"
    para = []
    for ln in lines[start:]:
        if not ln.strip():
            break
        para.append(ln)
    found = [t.strip() for t in _BACKTICKED.findall(" ".join(para))]
    paths = [t for t in found if "/" in t or t.endswith(PATH_SUFFIXES)]
    if not paths:
        return [], f"the AGENTS.md security-critical paragraph at {rev[:12]} yields no path"
    return paths, None


def unit_texts(git_run: Callable[..., subprocess.CompletedProcess], rev: str) -> tuple[list[bytes], str | None]:
    """(the raw bytes of every unit template of the commit `rev` that did read, why one did not, or None).

    HOS-618: read through git, never the filesystem, so the templates judged
    are those of the tree being judged (the branch head at the gate, the merge
    commit's second parent after the merge), and no symlinked directory, FIFO
    or unreadable directory of a checkout can hide or block one (w323 findings
    4:1 to 4:3). `git ls-tree -r -z --full-tree <rev> -- <dir>` lists them
    (`git ls-files` lists the main clone's index, which is not the tree
    judged), and `git cat-file blob <rev>:<path>` reads each, both through
    `git_run(*args)`, which answers bytes. Any git exit but 0, an entry that is
    not a plain file (a symbolic link, a submodule), a listing that does not
    parse, or zero files listed each answer a reason, which makes the tier
    high. An OSError or a timeout raised by `git_run` is a read failure like a
    non-zero exit, handled at each call (K008). A failure on one entry or blob
    never discards the blobs that did read: the rest are still read and every
    failure is named in the reason (HOS-620 round 3), so a template that names
    a changed path still makes it high in strict mode.

    Deliberately not parsed (review-branch round 2, 2:1 to 2:3: comments inside
    a continued directive, whitespace before `=`, and quoted paths with spaces
    each hid a daemon source from a line parser), and not decoded (round 3,
    3:2: a decode or a newline translation can change the bytes a path is
    compared with). A path is named when `os.fsencode(path)` occurs anywhere in
    one file's bytes, which covers `{{WORKSPACE}}/<path>` and the relative path
    a unit runs from `WorkingDirectory={{WORKSPACE}}` (`ExecStart={{PYTHON}}
    scripts/sentinel.py`, measured 2026-12-14 in five templates). A false high
    is acceptable, a false normal is not.
    """
    def why(proc: subprocess.CompletedProcess) -> str:
        err = proc.stderr
        err = err.decode("utf-8", "replace") if isinstance(err, bytes) else (err or "")
        return f"exit {proc.returncode}: {err.strip()[:300]}"

    def raised(exc: BaseException) -> str:
        return f"{type(exc).__name__}: {exc}"

    try:
        listing = git_run("ls-tree", "-r", "-z", "--full-tree", rev, "--", TEMPLATES_REL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"unit templates under {TEMPLATES_REL} could not be listed at {rev[:12]} ({raised(exc)})"
    if listing.returncode != 0:
        return [], f"unit templates under {TEMPLATES_REL} could not be listed at {rev[:12]} ({why(listing)})"
    out = listing.stdout if isinstance(listing.stdout, bytes) else os.fsencode(listing.stdout)
    names: list[str] = []
    failed: list[str] = []
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, tab, name = entry.partition(b"\t")
        fields = meta.split(b" ")
        if not tab or len(fields) != 3:
            failed.append(f"git ls-tree output for {TEMPLATES_REL} did not parse at {rev[:12]}")
            continue
        path = os.fsdecode(name)
        if fields[1] != b"blob" or fields[0] == b"120000":
            failed.append(f"unit template entry {path} is not a plain file (mode {os.fsdecode(fields[0])})")
            continue
        names.append(path)
    if not names and not failed:
        return [], f"no unit template found under {TEMPLATES_REL} at {rev[:12]}"
    blobs: list[bytes] = []
    for path in sorted(names):
        try:
            blob = git_run("cat-file", "blob", f"{rev}:{path}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            failed.append(f"unit template {path} unreadable at {rev[:12]} ({raised(exc)})")
            continue
        if blob.returncode != 0:
            failed.append(f"unit template {path} unreadable at {rev[:12]} ({why(blob)})")
            continue
        blobs.append(blob.stdout if isinstance(blob.stdout, bytes) else os.fsencode(blob.stdout))
    return blobs, ("; ".join(failed) if failed else None)


def _high_reasons(path: str, critical: list[str], units: list[bytes]) -> list[str]:
    out = []
    if path in HIGH_FILES:
        out.append(f"{path}: defines the security-critical list the tier reads")
    for pat in GATE_AND_ENFORCEMENT:
        if fnmatch.fnmatchcase(path, pat):
            out.append(f"{path}: defines the tier or the gate, or arms enforcement ({pat})")
            break
    for pre in HIGH_PREFIXES:
        if path.startswith(pre):
            out.append(f"{path}: under {pre}")
    if fnmatch.fnmatchcase(path, TIMER_INSTALLER) and "/" not in path[len("scripts/"):]:
        out.append(f"{path}: a timer installer ({TIMER_INSTALLER})")
    needle = os.fsencode(path)
    if any(needle in blob for blob in units):
        out.append(f"{path}: named in a unit template's text")
    for c in critical:
        if (c.endswith("/") and path.startswith(c)) or path == c:
            out.append(f"{path}: security-critical in AGENTS.md ({c})")
            break
    low = path.lower()
    for w in NAME_WORDS:
        if w in low:
            out.append(f"{path}: name holds {w!r}")
    return out


def _is_low(path: str) -> bool:
    return path.startswith("reference/") or (path.endswith(".md") and not path.startswith(".claude/"))


#: HOS-618 (w323 nit 1:4): low and normal output name at most this many paths, each with its rule.
LISTED_MAX = 20


def _rule(path: str) -> str:
    """The rule a path that is not high matched, as a reason naming it."""
    if path.startswith("reference/"):
        return f"{path}: under reference/"
    if _is_low(path):
        return f"{path}: documentation (*.md outside .claude/)"
    return f"{path}: no high-risk rule matched, and not documentation"


def read_context(git_run: Callable[..., subprocess.CompletedProcess],
                 revs: Iterable[str]) -> tuple[list[str], list[bytes], list[str]]:
    """(the AGENTS.md security-critical entries of every rev, united; the bytes of every unit template; one
    reason per read that failed): what `tier` judges paths against.

    HOS-627 review-branch round 1 (1:1): the merge gate calls it too when every changed path is inert, so a
    read that fails forces the tier high there as well, as it does in `tier`.
    """
    critical: list[str] = []
    units: list[bytes] = []
    failures: list[str] = []
    for rev in revs:
        # HOS-620: both readers turn a git that raises into a reason at the call (K008) and keep what read.
        listed_here, cwhy = security_critical(git_run, rev)
        critical.extend(c for c in listed_here if c not in critical)
        if cwhy:
            failures.append(cwhy)
        blobs, uwhy = unit_texts(git_run, rev)
        units.extend(blobs)
        if uwhy:
            failures.append(uwhy)
    return critical, units, failures


def tier(paths: Iterable[str], *, git_run: Callable[..., subprocess.CompletedProcess], revs: Iterable[str],
         strict: bool = False) -> tuple[str, list[str]]:
    """("low" | "normal" | "high", reasons) of a branch changing `paths`; see the module docstring.

    `revs` are the commits whose AGENTS.md list and unit templates are read
    through `git_run`, and a path any of them names is high: the head judged
    and main's tip, so a template main gained after the fork still counts (this
    branch's /security-review, the dropped candidate). The AGENTS.md lists of
    all `revs` are united (HOS-620). A read that fails makes the tier high, or,
    with `strict`, raises RuntimeError naming every failure unless a path is
    high on what did read, when the answer is high with the failures listed
    first among the reasons. Low and normal name each path with its rule, the
    first `LISTED_MAX`, then "and N more".
    """
    paths = list(dict.fromkeys(paths))
    revs = list(dict.fromkeys(revs))
    if not paths:
        return "normal", ["no changed path"]
    failures: list[str] = []
    if not revs:
        failures.append("no commit was given whose AGENTS.md and unit templates could be read")
    critical, units, unread = read_context(git_run, revs)
    failures += unread
    by_path = [r for p in paths for r in _high_reasons(p, critical, units)]
    # HOS-620 review: strict raises only when no path is high on what did read, so a branch high anyway
    # (one that breaks or deletes AGENTS.md, say) still answers high, its read failures named first.
    if failures and strict and not by_path:
        raise RuntimeError("; ".join(failures))
    high = failures + by_path
    if high:
        return "high", high
    listed = [_rule(p) for p in paths[:LISTED_MAX]]
    if len(paths) > LISTED_MAX:
        listed.append(f"and {len(paths) - LISTED_MAX} more")
    return ("low" if all(_is_low(p) for p in paths) else "normal"), listed


def changed_paths(git_run: Callable[..., subprocess.CompletedProcess], base: str, head: str) -> list[str]:
    """Every path `base..head` touches: added, modified and deleted, a rename as its old and its new path.

    `git diff --name-status --no-renames -z`, through `git_run(*args)`, which
    answers bytes or text. Bytes are decoded per path with `os.fsdecode`, so a
    name that is not UTF-8 is still a path (HOS-594: the yard-containment
    tests' non-UTF-8 name crashed a text decode). Raises RuntimeError when git
    fails or its output does not parse; the caller decides what that means.
    HOS-627 fix round 2 (finding 4): read through `_diff_fields`, with the same pins as the inert check and
    the bounded class, so `diff.ignoreSubmodules=all` or a textconv in config cannot drop a path from it.
    """
    fields = _diff_fields(git_run, "name-status", base, head)
    if len(fields) % 2:
        raise RuntimeError("git diff --name-status -z output did not pair status and path")
    return [fields[i + 1] for i in range(0, len(fields), 2)]


# ============================================================
# The fast lane (HOS-625)
# ============================================================

#: HOS-625: on, by HELM's criterion (at least one in five non-high merges eligible). MEASURED 2026-12-15 by
#: `eligible()` over the last 50 first-parent merges on main: 46 high, 4 non-high, 3 of the 4 eligible.
FAST_LANE_ON = True
#: HOS-625: the version of the lane rules a /code-review record was made under; the gate refuses another.
#: HOS-627: 2, the four review classes; a record made under policy 1 is refused.
LANE_POLICY = 2
#: HOS-625: provisional thresholds (Astra's critique, the operator's "yes" of 2026-12-15, comment #5630 on HOS-625), tests counted in full.
FAST_LANE_MAX_LINES = 80
FAST_LANE_MAX_FILES = 3
#: HOS-625 /code-review max: a changed path under these prefixes, or equal to `FAST_LANE_BARRED_FILE`, keeps a
#: branch in the full lane whatever its tier. `scripts/utils/` holds modules the merge and release gates import;
#: `.claude/` and CLAUDE.md hold the instructions and procedures (operator decision, 2026-12-15, HOS-625).
FAST_LANE_BARRED_PREFIXES = ("scripts/utils/", ".claude/")
FAST_LANE_BARRED_FILE = "CLAUDE.md"
#: Modes that make a branch full whatever its size: a symlink and a submodule (gitlink).
_SPECIAL_MODES = ("120000", "160000")


def _diff_fields(git_run: Callable[..., subprocess.CompletedProcess], kind: str, base: str,
                 head: str) -> list[str]:
    """The NUL-separated fields of `git diff --<kind> --no-renames -z base head`, decoded per field like
    `changed_paths`. Raises RuntimeError when git exits non-zero; OSError and TimeoutExpired pass through.

    HOS-625 review round 1: every option that config or `.gitmodules` could set to hide or shrink a change
    is pinned on the command line (`--ignore-submodules=none` against a submodule's `ignore=all` or
    `diff.ignoreSubmodules`, `--no-ext-diff`, `--no-textconv`, `--no-relative`), so what is counted is
    the whole change."""
    proc = git_run("diff", f"--{kind}", "--no-renames", "--ignore-submodules=none", "--no-ext-diff",
                   "--no-textconv", "--no-relative", "-z", base, head)
    out, err = proc.stdout, proc.stderr
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --{kind} exited {proc.returncode}: {(err or '').strip()[:300]}")
    fields = [os.fsdecode(f) for f in out.split(b"\0")] if isinstance(out, bytes) else out.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    return fields


def eligible(git_run: Callable[..., subprocess.CompletedProcess], base: str, head: str,
             level: str, *, skip: frozenset[str] = frozenset()) -> tuple[bool, list[str]]:
    """(eligible, reasons) for the bounded class of `base..head`, whatever `FAST_LANE_ON` says (HOS-625).

    HOS-627: a record whose path is in `skip` (the inert paths) is left out of
    the line count, the file count and the barred-path rule; the binary,
    symlink, submodule and mode-change rules still apply to every record not
    skipped, and the two readings must still agree over all of them. With the
    default `skip` it behaves exactly as before.

    Eligible only when the tier `level` is low or normal, added plus removed
    lines over every file (tests included) are at most `FAST_LANE_MAX_LINES`,
    at most `FAST_LANE_MAX_FILES` files change, none is binary (numstat `-`),
    no entry has a symlink or submodule mode on either side, and no entry
    changes mode between two non-zero modes, and no path is under
    `FAST_LANE_BARRED_PREFIXES` or equal to `FAST_LANE_BARRED_FILE`. `--no-renames` counts a rename as
    a deletion and an addition. Read through `git_run`, bytes or text, from
    `--numstat` and `--raw`. Eligible: `["<n> lines", "<m> files"]`; not: one
    reason per failed rule. A git failure or output that does not parse is not
    eligible, with the reason: fail toward the full review.
    """
    reasons: list[str] = []
    if level not in ("low", "normal"):
        reasons.append(f"risk tier {level}")
    try:
        num = _diff_fields(git_run, "numstat", base, head)
        raw = _diff_fields(git_run, "raw", base, head)
        lines, files, binary = 0, [], []
        for rec in num:
            parts = rec.split("\t", 2)
            if len(parts) != 3 or not parts[2]:
                raise RuntimeError(f"git diff --numstat -z gave a record that does not parse: {rec[:200]!r}")
            added, removed, path = parts
            files.append(path)
            if added == "-" and removed == "-":
                if path not in skip:
                    binary.append(path)
            elif added.isdigit() and removed.isdigit():
                if path not in skip:
                    lines += int(added) + int(removed)
            else:
                raise RuntimeError(f"git diff --numstat -z gave counts that do not parse: {rec[:200]!r}")
        if len(raw) % 2:
            raise RuntimeError("git diff --raw -z output did not pair an entry and a path")
        special, moded, raw_paths = [], [], []
        for i in range(0, len(raw), 2):
            meta, path = raw[i].split(" "), raw[i + 1]
            raw_paths.append(path)
            if len(meta) < 5 or not meta[0].startswith(":"):
                raise RuntimeError(f"git diff --raw -z gave an entry that does not parse: {raw[i][:200]!r}")
            old, new = meta[0][1:], meta[1]
            if not (re.fullmatch(r"[0-7]{6}", old) and re.fullmatch(r"[0-7]{6}", new)):
                raise RuntimeError(f"git diff --raw -z gave modes that do not parse: {raw[i][:200]!r}")
            if path in skip:
                continue
            if old in _SPECIAL_MODES or new in _SPECIAL_MODES:
                special.append(path)
            elif old != "000000" and new != "000000" and old != new:
                moded.append(f"{path} ({old} to {new})")
        # HOS-625 review round 1: the two readings must name exactly the same paths, one record each;
        # anything else means one of them missed part of the change.
        if (len(set(files)) != len(files) or len(set(raw_paths)) != len(raw_paths)
                or set(files) != set(raw_paths)):
            raise RuntimeError(f"git diff --numstat and --raw disagree ({len(files)} and {len(raw_paths)} "
                               f"records, {len(set(files) ^ set(raw_paths))} paths in only one)")
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as exc:
        return False, reasons + [f"the size of the change could not be read ({type(exc).__name__}: {exc})"]
    counted = [p for p in files if p not in skip]
    if lines > FAST_LANE_MAX_LINES:
        reasons.append(f"{lines} lines, more than {FAST_LANE_MAX_LINES}")
    if len(counted) > FAST_LANE_MAX_FILES:
        reasons.append(f"{len(counted)} files, more than {FAST_LANE_MAX_FILES}")
    reasons += [f"binary file {p}" for p in binary]
    reasons += [f"symlink or submodule {p}" for p in special]
    reasons += [f"mode change {p}" for p in moded]
    # `--no-renames` lists both sides of a rename, so either side under a barred path is caught here.
    # HOS-627 fix round 2 (finding 2): every path, inert or not; `inert_paths` never finds a barred path inert.
    reasons += [f"gate or instruction path {p}" for p in files if barred(p)]
    if reasons:
        return False, reasons
    return True, [f"{lines} lines", f"{len(counted)} files"]


def barred(path: str) -> bool:
    """HOS-625: a gate module or an instruction file, never in a lighter class whatever its tier."""
    return path.startswith(FAST_LANE_BARRED_PREFIXES) or path == FAST_LANE_BARRED_FILE


# ============================================================
# Inert files and the review classes (HOS-627)
# ============================================================

#: HOS-627: a comment holding one of these (case-insensitive) steers a tool, so a change to it is not inert.
#: `nosec` most of all: bandit runs as a pre-commit gate and `# nosec` silences it.
#: The verification of the /security-review fix added the markers this workspace's own gates honour
#: (`leak-guard: ok`, `home-path: ok`, `content-guard: ok`, all of the shape "<word>: ok") and the common
#: suppression words of other tools, so a comment that silences any checker is never inert.
DIRECTIVE_WORDS = ("noqa", "nosec", "type:", "pragma", "fmt:", "isort:", "pylint:", "mypy:", "pyright:",
                   "pytype:", "ruff:", ": ok", "nosemgrep", "gitleaks", "pyre-", "noinspection", "ignore",
                   "disable", "allow", "skip")
#: PEP 723: the opening or closing line of an inline metadata block (`# /// script` ... `# ///`), any type.
_PEP723 = re.compile(rb"(?m)^#[ \t]*///")
#: PEP 263: the encoding declaration, honoured on line 1 or 2.
_CODING = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
#: HOS-627: the classes, decided in this order (the first that applies wins); the /code-review levels
#: each accepts and the level the gate suggests. Fix round 3: the inert class is gone, every class needs a
#: /code-review record, and an all-inert branch is bounded.
CLASSES = ("critical", "bounded", "standard")
CLASS_LEVELS = {"critical": ("max",), "bounded": ("medium", "high", "max"), "standard": ("high", "max")}
CLASS_SUGGESTED = {"critical": "max", "bounded": "medium", "standard": "high"}


def _directive(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in DIRECTIVE_WORDS)


def _token_view(blob: bytes) -> tuple[list[tuple[int, str]], Counter, tuple]:
    """(the (type, string) pair of every token but COMMENT and NL; the directive comments as a multiset of
    (count of code tokens before it, text); the header directives: the shebang and the PEP 263 lines 1-2).

    Raises what `tokenize` raises for a blob it cannot read (TokenError, SyntaxError, UnicodeDecodeError).
    """
    code: list[tuple[int, str]] = []
    directives: Counter = Counter()
    # The raw first line goes in whole (BOM included, which tokenize strips): what the kernel reads of a
    # shebang is bytes, so a BOM put before it, or any change to line 1, is never inert.
    header: list[tuple[int, object]] = [(0, blob.split(b"\n", 1)[0])]
    nl_since_code = 0
    for tok in tokenize.tokenize(io.BytesIO(blob).readline):
        if tok.type == tokenize.COMMENT:
            row = tok.start[0]
            if (row == 1 and tok.start[1] == 0 and tok.string.startswith("#!")) or (
                    row <= 2 and _CODING.match(tok.line or tok.string)):
                header.append((row, tok.string))
            if _directive(tok.string):
                # Anchored to its place in the code AND the line breaks since the last code token, so a
                # directive MOVED to another line is a change too, inside brackets as well (where the
                # break is an NL token, not a NEWLINE).
                directives[(len(code), nl_since_code, tok.string)] += 1
            continue
        if tok.type == tokenize.NL:
            nl_since_code += 1
            continue
        nl_since_code = 0
        code.append((tok.type, tok.string))
    return code, directives, tuple(header)


def inert_paths(git_run: Callable[..., subprocess.CompletedProcess], base: str,
                head: str) -> tuple[set[str], list[str]]:
    """(the changed paths of `base..head` whose change is comment-only, one reason per changed path) (HOS-627).

    A path is inert only when it is a `.py` file, modified (status M, the same
    regular-file mode on both sides: no addition, deletion, rename, mode
    change, symlink or gitlink), both blobs tokenize, the two token streams are
    equal once COMMENT and NL tokens are dropped (only the (type, string) pairs
    are compared, never positions or the `line` attribute), and no directive
    comment is added, removed or moved: the shebang on line 1, a PEP 263
    coding line on lines 1-2, or a comment holding one of `DIRECTIVE_WORDS`.
    So a changed, added or removed comment and a blank-line change can be
    inert; a docstring or string change, a line turned from code into a
    comment and a `#` inside a string are not, since each changes a
    non-comment token. Two more conditions, from this branch's
    /security-review: neither blob holds a lone carriage return or a NUL byte
    (`tokenize` reads "# note\\r<code>" as one comment, the interpreter as a
    comment and code), and `ast.dump(ast.parse(...))` of the two blobs is
    equal, so the real parser agrees. And, from the verification of that
    fix: the raw bytes of line 1 are unchanged (a BOM put before a shebang
    hides it from the kernel, and a file run by path then runs under the
    shell), and a directive is anchored by the line breaks since the last
    code token too, so one moved to another line inside brackets is a
    change. From HELM's /code-review max (fix round 2): a gate or instruction path (`barred`), a blob
    whose source encoding is not UTF-8, and a blob holding a PEP 723 block line are never inert either.
    Data files are never inert, and this module is judged
    like any other file. Read through `git_run`, bytes or text, with the
    options `_diff_fields` pins. A failure for one path (git error, unreadable
    blob, undecodable bytes, an unknown or non-text codec, tokenize error) makes that path not inert, with
    its reason; a listing that fails returns an empty set with one reason.
    It never raises for those causes.
    """
    try:
        raw = _diff_fields(git_run, "raw", base, head)
        if len(raw) % 2:
            raise RuntimeError("git diff --raw -z output did not pair an entry and a path")
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as exc:
        return set(), [f"the changed paths could not be listed for the inert check ({type(exc).__name__}: {exc})"]
    inert: set[str] = set()
    reasons: list[str] = []
    for i in range(0, len(raw), 2):
        meta, path = raw[i].split(" "), raw[i + 1]
        if not path.endswith(".py"):
            reasons.append(f"{path}: not inert (not a .py file)")
            continue
        if barred(path):
            # HOS-627 fix round 2 (finding 2): a gate module or an instruction file is never inert; a comment
            # there can be an instruction an agent must read (MEASURED 2026-12-16: a comment change under
            # .claude/ was inert).
            reasons.append(f"{path}: not inert (gate or instruction path)")
            continue
        if len(meta) < 5 or not meta[0].startswith(":"):
            reasons.append(f"{path}: not inert (git diff --raw gave an entry that does not parse)")
            continue
        old, new, status = meta[0][1:], meta[1], meta[4]
        if status != "M" or old != new or old not in ("100644", "100755"):
            reasons.append(f"{path}: not inert (status {status}, mode {old} to {new})")
            continue
        try:
            blobs = []
            for rev in (base, head):
                proc = git_run("cat-file", "blob", f"{rev}:{path}")
                if proc.returncode != 0:
                    raise RuntimeError(f"git cat-file exited {proc.returncode} at {rev[:12]}")
                out = proc.stdout
                blobs.append(out if isinstance(out, bytes) else out.encode("utf-8", "surrogateescape"))
            before, after = (_token_view(b) for b in blobs)
            # /security-review of this branch: `tokenize` ends a line only at "\n", while the interpreter also
            # ends one at a lone "\r", so "# note\r<code>" is a comment to the first and code to the second.
            # So a blob with a lone CR or a NUL is never inert, and the real parser must agree as well.
            odd = next((b for b in blobs if b"\0" in b or re.search(rb"\r(?!\n)", b)), None)
            # HOS-627 fix round 2. Finding 3: the CR scan reads bytes, so only a file Python reads as UTF-8
            # (`detect_encoding`: utf-8 or utf-8-sig) can be inert; under utf-7 "+AA0-" decodes to a CR.
            # Finding 1: a PEP 723 block (`# /// script` to `# ///`) is data `uv run` reads, so a file with
            # one on either side is never inert (MEASURED 2026-12-16: a dependency added there was inert).
            foreign = next((enc for enc in (tokenize.detect_encoding(io.BytesIO(b).readline)[0] for b in blobs)
                            if enc not in ("utf-8", "utf-8-sig")), None)
            metadata = any(_PEP723.search(b) for b in blobs)
            same_tree = odd is None and ast.dump(ast.parse(blobs[0])) == ast.dump(ast.parse(blobs[1]))
        except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError, SyntaxError, LookupError,
                tokenize.TokenError, RecursionError, MemoryError) as exc:
            # UnicodeDecodeError is a ValueError, IndentationError a SyntaxError. LookupError (review-branch
            # round 1, 1:4): tokenize raises it for a PEP 263 line naming a registered non-text codec
            # (`# coding: base64_codec`; MEASURED 2026-12-16 for base64_codec, rot13, zlib_codec, hex_codec).
            reasons.append(f"{path}: not inert ({type(exc).__name__}: {str(exc)[:200]})")
            continue
        if foreign is not None:
            reasons.append(f"{path}: not inert (source encoding {foreign}, not UTF-8)")
        elif metadata:
            reasons.append(f"{path}: not inert (a PEP 723 metadata block, which `uv run` reads)")
        elif odd is not None:
            reasons.append(f"{path}: not inert (a lone carriage return or a NUL byte, which the parser and "
                           f"tokenize read differently)")
        elif not same_tree:
            reasons.append(f"{path}: not inert (the parsed syntax tree changed)")
        elif before[0] != after[0]:
            reasons.append(f"{path}: not inert (a token other than a comment or a blank line changed)")
        elif before[1] != after[1] or before[2] != after[2]:
            reasons.append(f"{path}: not inert (a directive comment was added, removed or moved)")
        else:
            inert.add(path)
            reasons.append(f"{path}: inert (comments or blank lines only)")
    return inert, reasons


#: The Official manifest and the prefix its keys carry for an engine path (`official-build.py`).
OFFICIAL_MANIFEST = "config/official-manifest.yaml"
_MANIFEST_ENGINE_PREFIX = "heading-os/"


def manifest_cut_paths(git_run: Callable[..., subprocess.CompletedProcess], revs: Iterable[str]) -> set[str]:
    """The engine paths `config/official-manifest.yaml` names under `cut:` at any commit in `revs`, read
    through `git_run` (HOS-627 fix round 3, finding 3).

    A cut is anchored on a line's text, a comment included, so a comment-only change to such a file can move
    what the Official tree ships; the merge gate never finds one inert. A rev that carries no manifest adds
    nothing. Raises RuntimeError when git fails, the manifest does not decode or parse, or `cut:` is not a
    mapping; OSError and TimeoutExpired pass through. The caller decides what that means.
    """
    import yaml  # only the merge gate needs YAML here

    from scripts.utils import yamlio

    found: set[str] = set()
    for rev in revs:
        listed = git_run("ls-tree", "-z", "--name-only", rev, "--", OFFICIAL_MANIFEST)
        if listed.returncode != 0:
            raise RuntimeError(f"git ls-tree {rev[:12]} exited {listed.returncode}")
        if not listed.stdout:
            continue
        proc = git_run("show", f"{rev}:{OFFICIAL_MANIFEST}")
        if proc.returncode != 0:
            raise RuntimeError(f"git show {rev[:12]}:{OFFICIAL_MANIFEST} exited {proc.returncode}")
        out = proc.stdout
        try:
            text = out.decode("utf-8") if isinstance(out, bytes) else out
            data = yamlio.safe_load(text)
        except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
            raise RuntimeError(f"{OFFICIAL_MANIFEST} at {rev[:12]} does not parse ({type(exc).__name__})") from exc
        cuts = data.get("cut") if isinstance(data, dict) else None
        if cuts is None:
            continue
        if not isinstance(cuts, dict):
            raise RuntimeError(f"{OFFICIAL_MANIFEST} at {rev[:12]}: `cut:` is not a mapping")
        found.update(k[len(_MANIFEST_ENGINE_PREFIX):] for k in cuts
                     if isinstance(k, str) and k.startswith(_MANIFEST_ENGINE_PREFIX))
    return found


def review_class(git_run: Callable[..., subprocess.CompletedProcess], base: str, head: str, level: str,
                 tier_reasons: list[str], paths: Iterable[str],
                 inert: set[str]) -> tuple[str, list[str], list[str]]:
    """(class, reasons, focus) of `base..head` (HOS-627); see the module docstring.

    `level` and `tier_reasons` are the tier computed on the non-inert paths, or
    forced high by a read failure; `paths` every changed path and `inert` the
    inert ones. `focus` names, for critical, the non-inert paths that made it
    critical (the /code-review focus of step 7 of § 5 of autonomous-work.md),
    and is empty otherwise. The round limit is the merge gate's, which reads
    the store.
    """
    paths = list(dict.fromkeys(paths))
    rest = [p for p in paths if p not in inert]
    gated = [p for p in paths if barred(p)]  # HOS-627 fix round 2 (finding 2): inert or not
    if level == "high" or gated:
        focus = [p for p in rest if p in gated or any(r.startswith(f"{p}: ") for r in tier_reasons)]
        why = (["risk tier high"] if level == "high" else []) + [f"gate or instruction path {p}" for p in gated]
        return "critical", why, focus
    if not FAST_LANE_ON:
        return "standard", ["the lighter classes are off (FAST_LANE_ON is False)"], []
    if paths and not rest:
        # HOS-627 fix round 3 (findings 1 and 5): an all-inert branch keeps a light review, never none.
        return "bounded", [f"{len(paths)} inert file(s), every changed path"], []
    ok, why = eligible(git_run, base, head, level, skip=frozenset(inert))
    return ("bounded" if ok else "standard"), why, []
