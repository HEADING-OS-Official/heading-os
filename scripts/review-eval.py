#!/usr/bin/env python3
"""review-eval.py - score a code-reviewer configuration on defects this engine really shipped.

The defect set is built from the engine's own history. Every fix that shipped
without a test carries a `Fix-Note:` line (Phase 5 of
`.claude/rules/development-standards.md`), so the history already says, per
fix, what broke. `harvest` keeps the fixes whose defect can be placed on lines
of code, blames those lines on the fix's parent to find the commit that
introduced them, and stores one case per defect: the introducing commit, the
file and the line region in that commit's version, and the Fix-Note text. It
also stores known-clean ranges: commits whose added code lines all still stand
unchanged at the head of `main`, which no fix ever touched.

`run` gives each introducing commit's diff, with its own commit message as the
stated intent, to one reviewer configuration (`scripts/utils/diff_review.py`
`CONFIGS`) and scores it: a defect is FOUND when a finding names its file and a
line within `TOLERANCE` lines of its region, and, with `--judge`, when a second
model also agrees the finding describes the Fix-Note's defect. On the clean
ranges every bug or security finding counts as a false report. That count is an
upper bound on noise: a line nobody changed can still be wrong.

`report` compares the runs: recall, false reports on clean ranges, time and
estimated tokens per configuration.

The mechanical filters cannot tell a code defect from a note about a new
requirement, a recorded number or drift in the environment, so a reviewed list
of exclusions, `curation.json` beside the cases (fix commit prefix -> reason),
is applied after them and counted under "curated out: <reason>".

What the location of a defect rests on, stated because it is not a human's
confirmation: the lines the fix commit removed or rewrote. A fix that only
added code has no such line and is excluded, as are several other shapes; each
exclusion is counted under its reason in the harvest summary.

Cases and runs are records and live in the data repository, under the registry
names `review-eval-cases` and `review-eval-runs`. Every model call goes to the
named trust list only, a Claude model directly through `claude -p` and any other
through the proxy (`diff_review.call`). Nothing here is scheduled: it runs when
typed.

Sets are named: `harvest --set NAME` writes `NAME.json` and refuses a name
that already exists, so a set a run was scored on is never rewritten; `run`
records the set in its meta row and `report` shows it per run. The default name
is `cases`, the October set.

A run file is never deleted (HOS-598 review round 9, N7, M003): a run that
stops on an exception after creating its file ends it with one row
`{"kind": "aborted", "reason": "<type>: <message>"}`, and `report` skips such
a file, naming it. A file left partial by a kill, which raises nothing, keeps
no such row and is not told apart.

The judge must answer MATCH or NO as its first word: the first
whitespace-separated word, with punctuation and "_" stripped from its two ends
only, so "«MATCH»" reads MATCH and "MATCH/NO" reads neither; any other answer,
like a failed call, is no verdict and is left out of the judged count, never
read as a non-match. A defect with several located findings is matched when any
one is, and has no verdict when none matched and any call gave none. The report
divides the judged matches by the defects that HAVE a verdict (a defect no
finding located counts as a non-match, a located one with no verdict counts in
neither) and says how many had none; a run whose meta row names a judge whose
every call gave no verdict says "no verdict", never "not run" (HOS-598).

A run file is named by its UTC time to the microsecond and opened with
exclusive creation, so two runs of one configuration in the same second never
write into one file (HOS-598). `run` reads `REVIEW.md` once before it opens the
file: an unreadable one stops it with exit 2 and no partial run file.

Usage:
  .venv/bin/python scripts/review-eval.py harvest --set cases-2026-12-11
  .venv/bin/python scripts/review-eval.py run --set cases-2026-12-11 --config sonnet-rules --sample 12 --clean 6 --judge
  .venv/bin/python scripts/review-eval.py report [--set cases-2026-12-11]
  .venv/bin/python scripts/review-eval.py configs

Exit codes: 0 ok, 1 nothing to do (no cases, no runs), 2 usage error.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils.remote_models import ModelUnavailable  # noqa: E402
from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils.diff_review import (  # noqa: E402
    CONFIGS, Config, ReviewRulesMissing, Tree, blocks, branch_copy, call, defect_classes,
    est_tokens, git, is_trusted, numbered,
    begin_run,
    role_model,
    Review, raw_diff, review, review_rules,
)
from scripts.utils.workspace import get_workspace_root  # noqa: E402

# ============================================================
# Configuration
# ============================================================

ROOT = get_workspace_root()

TOLERANCE = 5            # lines either side of a defect region that still count as a hit
MAX_FIX_LINES = 200      # a fix wider than this in code is a sweep, not one locatable defect
MAX_FIX_FILES = 3
MAX_INTRO_LINES = 1500   # an introducing diff larger than this does not fit one review pass
CLEAN_MAX_LINES = 1500   # a clean range's own size cap, kept apart so MAX_INTRO_LINES does not move the clean pool
MIN_CLEAN_LINES = 30
CLEAN_MIN_AGE_DAYS = 7
CLEAN_SURVIVAL = 0.9
CLEAN_POOL = 40
# The judge is a role of the remote models file (HOS-609), resolved once per
# run through diff_review.role_model (A9).
JUDGE_ROLE = "review-judge"
SET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

_HUNK0 = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def is_code(path: str) -> bool:
    """Engine code a reviewer is asked about: Python, shell, hooks; never the tests."""
    p = Path(path)
    if path.startswith("tests/") or "/tests/" in path or p.name.startswith("test_") or p.name == "conftest.py":
        return False
    return p.suffix in (".py", ".sh") or path.startswith(".claude/hooks/")


# ============================================================
# Harvest
# ============================================================


def fix_notes(message: str) -> list[str]:
    return [ln.strip()[len("Fix-Note:"):].strip() for ln in message.splitlines() if ln.strip().startswith("Fix-Note:")]


def non_code_lines(text: str, path: str) -> set[int]:
    """Blank, comment and docstring lines of a file, 1-based."""
    lines = text.splitlines()
    out = {i + 1 for i, ln in enumerate(lines) if not ln.strip() or ln.strip().startswith("#")}
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return out
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant) \
                        and isinstance(first.value.value, str):
                    out.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return out


def removed_old_lines(sha: str, path: str) -> list[int]:
    """Old-side line numbers the commit removed or rewrote in `path`."""
    out: list[int] = []
    for ln in git(ROOT, "diff", "-U0", "--no-color", f"{sha}^", sha, "--", path).splitlines():
        m = _HUNK0.match(ln)
        if m:
            start, count = int(m.group(1)), int(m.group(2) or "1")
            out.extend(range(start, start + count))
    return out


def blame(rev: str, path: str, lines: list[int]) -> list[tuple[str, str, int]]:
    """(introducing sha, its filename, its line) for each line of `path` at `rev`."""
    out: list[tuple[str, str, int]] = []
    ranges: list[tuple[int, int]] = []
    for n in sorted(set(lines)):
        if ranges and n == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], n)
        else:
            ranges.append((n, n))
    args = ["blame", "--line-porcelain", "-w"]
    for a, b in ranges:
        args += ["-L", f"{a},{b}"]
    text = git(ROOT, *args, rev, "--", path)
    sha = orig = None
    for ln in text.splitlines():
        head = re.match(r"^([0-9a-f]{40}) (\d+) \d+", ln)
        if head:
            sha, orig = head.group(1), int(head.group(2))
        elif ln.startswith("filename ") and sha:
            out.append((sha, ln[len("filename "):], orig))
            sha = None
    return out


def numstat(sha: str, base: str | None = None) -> list[tuple[str, int, int]]:
    rows = []
    args = ["diff", "--numstat", "-M", base or f"{sha}^", sha]
    for ln in git(ROOT, *args).splitlines():
        a, d, p = ln.split("\t", 2)
        if "=>" in p:  # rename shown as old => new
            p = re.sub(r"\{[^{}]*=> ([^{}]*)\}", r"\1", p).split(" => ")[-1]
        if a == "-":
            continue
        rows.append((p, int(a), int(d)))
    return rows


def parents(sha: str) -> list[str]:
    return git(ROOT, "rev-list", "--parents", "-n1", sha).split()[1:]


def harvest_one(sha: str, why: Counter) -> dict | None:
    msg = git(ROOT, "log", "-1", "--format=%B", sha)
    notes = fix_notes(msg)
    if len(notes) != 1:
        why["several Fix-Notes in one commit (a sweep; no single defect to locate)"] += 1
        return None
    code = [(p, a, d) for p, a, d in numstat(sha) if is_code(p)]
    if not code:
        why["fix touched no engine code (documentation, rule, config or process)"] += 1
        return None
    if len(code) > MAX_FIX_FILES or sum(a + d for _, a, d in code) > MAX_FIX_LINES:
        why[f"fix wider than {MAX_FIX_FILES} code files or {MAX_FIX_LINES} changed code lines"] += 1
        return None
    defect_lines: dict[str, list[int]] = {}
    any_removed = False
    for path, _, d in code:
        if not d:
            continue
        old = removed_old_lines(sha, path)
        if not old:
            continue
        any_removed = True
        try:
            text = git(ROOT, "show", f"{sha}^:{path}")
        except RuntimeError:
            continue
        skip = non_code_lines(text, path)
        real = [n for n in old if n not in skip]
        if real:
            defect_lines[path] = real
    if not any_removed:
        why["fix only added code (no line of the defect to locate)"] += 1
        return None
    if not defect_lines:
        why["fix changed only comments or docstrings in code files"] += 1
        return None
    blamed: list[tuple[str, str, int]] = []
    for path, lines in defect_lines.items():
        blamed += blame(f"{sha}^", path, lines)
    if not blamed:
        why["blame returned nothing"] += 1
        return None
    intro, _ = Counter(b[0] for b in blamed).most_common(1)[0]
    if len(parents(intro)) != 1:
        why["defect lines come from a merge resolution or the root commit"] += 1
        return None
    intro_code = [(p, a, d) for p, a, d in numstat(intro) if is_code(p)]
    if sum(a + d for _, a, d in intro_code) > MAX_INTRO_LINES:
        why[f"introducing change larger than {MAX_INTRO_LINES} code lines (initial import, bulk move)"] += 1
        return None
    region: dict[str, list[int]] = defaultdict(list)
    for s, fname, line in blamed:
        if s == intro:
            region[fname].append(line)
    if not any(f in {p for p, _, _ in intro_code} for f in region):
        why["defect file is not in the introducing commit's code diff"] += 1
        return None
    return {
        "fix": sha,
        "fix_subject": msg.splitlines()[0],
        "fix_note": notes[0],
        "intro": intro,
        "intro_date": git(ROOT, "log", "-1", "--format=%cI", intro).strip(),
        "intro_code_files": [p for p, _, _ in intro_code],
        "intro_code_lines": sum(a + d for _, a, d in intro_code),
        "region": {f: sorted(set(v)) for f, v in region.items()},
        "blame_share": round(sum(1 for b in blamed if b[0] == intro) / len(blamed), 2),
    }


def patch_id(sha: str) -> str:
    import subprocess

    show = git(ROOT, "show", sha)
    proc = subprocess.run(["git", "-C", str(ROOT), "patch-id", "--stable"], input=show,
                          capture_output=True, text=True, check=True)
    return proc.stdout.split()[0] if proc.stdout.strip() else sha


def harvest_clean(blamed_by_fixes: set[str], case_intros: set[str]) -> tuple[list[dict], Counter]:
    """Known-clean ranges: code commits none of whose added code lines any later commit changed."""
    why: Counter = Counter()
    cutoff = datetime.now(timezone.utc) - timedelta(days=CLEAN_MIN_AGE_DAYS)
    out: list[dict] = []
    for ln in git(ROOT, "log", "--no-merges", "--format=%H %cI", "main").splitlines():
        if len(out) >= CLEAN_POOL:
            break
        sha, when = ln.split(" ", 1)
        if datetime.fromisoformat(when) > cutoff:
            continue
        if sha in blamed_by_fixes or sha in case_intros:
            continue
        if len(parents(sha)) != 1:  # before numstat, which diffs against sha^: a root has none
            continue
        code = [(p, a, d) for p, a, d in numstat(sha) if is_code(p)]
        size = sum(a + d for _, a, d in code)
        if not code or size < MIN_CLEAN_LINES or size > CLEAN_MAX_LINES:
            continue
        added = total = 0
        for path, a, _ in code:
            if not a:
                continue
            try:
                git(ROOT, "cat-file", "-e", f"main:{path}")
            except RuntimeError:
                total += a
                continue
            stand = sum(1 for s, _, _ in blame_file("main", path) if s == sha)
            added += min(stand, a)
            total += a
        if not total or added / total < CLEAN_SURVIVAL:
            why["added code lines did not survive to main unchanged"] += 1
            continue
        out.append({"sha": sha, "date": when, "code_files": [p for p, _, _ in code], "code_lines": size,
                    "survival": round(added / total, 2)})
    return out, why


def blame_file(rev: str, path: str) -> list[tuple[str, str, int]]:
    text = git(ROOT, "blame", "--line-porcelain", "-w", rev, "--", path)
    out, sha = [], None
    for ln in text.splitlines():
        head = re.match(r"^([0-9a-f]{40}) (\d+) \d+", ln)
        if head:
            sha, orig = head.group(1), int(head.group(2))
        elif ln.startswith("filename ") and sha:
            out.append((sha, ln[9:], orig))
            sha = None
    return out


def set_file(name: str) -> Path | None:
    """The case file of a named set, or None (said on stderr) when the name is not a plain set name."""
    if not SET_NAME.fullmatch(name):
        print(f"{RED}Bad set name {name!r}: lower-case letters, digits and hyphens, at most 64, "
              f"not starting with a hyphen.{RESET}", file=sys.stderr)
        return None
    return data_path("review-eval-cases") / f"{name}.json"


def publish_new(path: Path, text: str) -> None:
    """Publish a whole file under a name that must not exist yet, in one step.

    The text goes to a temporary file in the same directory, which is then
    hard-linked to `path`: the link fails with FileExistsError when the name is
    taken, so two writers can never overwrite each other's file, and a reader
    never sees a partial one. The temporary name is always removed.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.link(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            print(f"{YELLOW}temporary file {tmp} was already gone{RESET}", file=sys.stderr)


def cmd_harvest(args) -> int:
    target = set_file(args.set)
    if target is None:
        return 2
    if target.exists():
        # A set is a record: a run file names the set it ran on, so rewriting
        # one would change what an earlier run's numbers mean.
        print(f"{RED}Set {args.set!r} already exists at {target}; harvest under a new --set name.{RESET}",
              file=sys.stderr)
        return 2
    fixes = git(ROOT, "log", "--no-merges", "--grep=^Fix-Note:", "--format=%H", "main").split()
    all_with_merges = len(git(ROOT, "log", "--grep=^Fix-Note:", "--format=%H", "main").split())
    why: Counter = Counter()
    # Merge commits stay out, by choice: a merge's Fix-Note repeats the one on
    # the branch commit it brings in, which is harvested on its own, and the
    # merge's first-parent diff is the whole branch, not one fix. They are
    # counted as an exclusion so the report accounts for every Fix-Note commit.
    if all_with_merges > len(fixes):
        why["merge commit (its fix is harvested from the branch commit it merges)"] += all_with_merges - len(fixes)
    roots = set(git(ROOT, "rev-list", "--max-parents=0", "main").split())
    if roots & set(fixes):  # numstat diffs against sha^, which a root commit does not have
        why["root commit (no parent to diff against)"] += len(roots & set(fixes))
        fixes = [f for f in fixes if f not in roots]
    cur_file = data_path("review-eval-cases") / "curation.json"
    curation = {k: v for k, v in json.loads(cur_file.read_text()).items() if not k.startswith("_")} \
        if cur_file.exists() else {}
    cases, seen_patch = [], set()
    blamed_by_fixes: set[str] = set()
    for i, sha in enumerate(fixes, 1):
        pid = patch_id(sha)
        if pid in seen_patch:
            why["same patch as an earlier fix (cherry-pick or replay)"] += 1
            continue
        seen_patch.add(pid)
        case = harvest_one(sha, why)
        reason = next((r for k, r in curation.items() if case and sha.startswith(k)), None)
        if reason:
            why[f"curated out: {reason}"] += 1
            continue
        if case:
            cases.append(case)
            blamed_by_fixes.add(case["intro"])
        if i % 25 == 0:
            print(f"{GRAY}  {i}/{len(fixes)} fixes read, {len(cases)} kept{RESET}", file=sys.stderr)
    # Every commit any fix touched is excluded from the clean pool, kept case or not.
    for sha in fixes:
        for path, _, d in numstat(sha):
            if d and is_code(path):
                old = removed_old_lines(sha, path)
                if not old:
                    continue
                try:
                    blamed_by_fixes.update(s for s, _, _ in blame(f"{sha}^", path, old))
                except RuntimeError as e:
                    print(f"{GRAY}  blame skipped for {sha[:8]} {path}: {e}{RESET}", file=sys.stderr)
    clean, clean_why = harvest_clean(blamed_by_fixes, {c["intro"] for c in cases})
    out_dir = data_write_dir("review-eval-cases")
    head = git(ROOT, "rev-parse", "main").strip()
    doc = {
        "harvested": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "main": head,
        "fix_note_commits_with_merges": all_with_merges,
        "fix_note_commits_no_merges": len(fixes),
        "kept": len(cases),
        "excluded": dict(why.most_common()),
        "introducing_commits": len({c["intro"] for c in cases}),
        "clean_ranges": len(clean),
        "clean_skipped": dict(clean_why),
        "rules": {"tolerance": TOLERANCE, "max_fix_lines": MAX_FIX_LINES, "max_fix_files": MAX_FIX_FILES,
                  "max_intro_lines": MAX_INTRO_LINES, "clean_max_lines": CLEAN_MAX_LINES,
                  "clean_pool": CLEAN_POOL, "clean_min_age_days": CLEAN_MIN_AGE_DAYS,
                  "clean_survival": CLEAN_SURVIVAL},
        "set": args.set,
    }
    out = out_dir / target.name
    try:
        publish_new(out, json.dumps({"meta": doc, "cases": cases, "clean": clean}, indent=1) + "\n")
    except FileExistsError:
        # The check above ran before the harvest's minutes of git work; another
        # harvest under the same name may have published since.
        print(f"{RED}Set {args.set!r} already exists at {out}; harvest under a new --set name.{RESET}",
              file=sys.stderr)
        return 2
    print(f"{BOLD}Defect set{RESET}: {len(cases)} cases kept of {len(fixes)} Fix-Note commits "
          f"({all_with_merges} with merges), over {doc['introducing_commits']} introducing commits; "
          f"{len(clean)} known-clean ranges.")
    for reason, n in why.most_common():
        print(f"  excluded {n:>4}  {reason}")
    print(f"Written: {out}")
    return 0



# ============================================================
# Run
# ============================================================


def load_cases(name: str) -> dict:
    path = set_file(name)
    if path is None:
        raise SystemExit(2)
    if not path.exists():
        raise SystemExit(f"{RED}No defect set {name!r} at {path}; run `harvest --set {name}` first.{RESET}")
    return json.loads(path.read_text())


def code_diff(sha: str) -> tuple[str, bool]:
    files = [p for p, _, _ in numstat(sha) if is_code(p)]
    text, _, truncated = numbered(raw_diff(ROOT, f"{sha}^", sha, files))
    return text, truncated


def hits(defect_region: dict[str, list[int]], findings: list[dict]) -> list[dict]:
    out = []
    for f in findings:
        for path, lines in defect_region.items():
            if not (f["file"] == path or path.endswith("/" + f["file"]) or f["file"].endswith("/" + path)):
                continue
            lo, hi = f["line"] - TOLERANCE, f["end_line"] + TOLERANCE
            if any(lo <= n <= hi for n in lines):
                out.append(f)
                break
    return out


JUDGE_PROMPT = """A code reviewer reported a finding on a change. Later, a fix was made whose note says what was actually broken.
Does the finding describe the same defect the fix note describes (the same wrong behaviour, not merely the same lines)?
Answer with exactly one word: MATCH or NO.

Fix note: {note}

Finding: {title}. Failure: {failure}"""


def judge(note: str, f: dict) -> bool | None:
    try:
        ans = call(role_model(JUDGE_ROLE), JUDGE_PROMPT.format(note=note, title=f["title"], failure=f["failure"]),
                   max_tokens=4096, timeout=300.0)
    except RuntimeError as e:
        print(f"{YELLOW}judge failed: {e}{RESET}", file=sys.stderr)
        return None
    # The first word only, read strictly: a substring test counted "NO MATCH" as a match.
    # HOS-598 (F15): punctuation is stripped from both ends of the first word, so "«MATCH»" or
    # "MATCH—" is read too; review round 2 (I6): "_" counts as punctuation ("__MATCH__"), and
    # punctuation inside the word stays, so "MATCH/NO" is no verdict.
    words = ans.split()
    first = re.sub(r"^[\W_]+|[\W_]+$", "", words[0]).lower() if words else ""
    if first == "match":
        return True
    if first == "no":
        return False
    print(f"{YELLOW}judge answered off format: {ans[:80]!r}; no verdict{RESET}", file=sys.stderr)
    return None


def _model(cfg: Config) -> tuple[str, str | None]:
    """`cfg.model`, or `cfg.model_id` and the reason when the trust check refuses the resolved id.

    Reading `cfg.model` raised UntrustedModel uncaught when the proxy lists the
    pin under a non-openai owner, so a run gave a traceback (HOS-604 review
    round 5, B1);
    a role that names no model is caught the same way (HOS-609 final round, CR2).
    """
    try:
        return cfg.model, None
    except ModelUnavailable as e:
        return cfg.model_id, str(e)


def run_unit(cfg: Config, unit: dict, use_judge: bool) -> dict:
    diff_text, truncated = code_diff(unit["sha"])
    intent = git(ROOT, "log", "-1", "--format=%B", unit["sha"])
    if cfg.needs_tree:
        # HOS-590: a configuration with eyes, or with the prover, reads a throwaway copy of the commit.
        tree = Tree(ROOT, f"{unit['sha']}^", unit["sha"])
        try:
            with branch_copy(tree) as work:
                r = review(cfg, diff_text, intent, tree=work)
        except (RuntimeError, OSError) as e:
            r = Review([], "", 0.0, 0, 0, error=f"setup: the review copy could not be built ({type(e).__name__}: {e})")
    else:
        r = review(cfg, diff_text, intent)
    model, refused = _model(cfg)
    error = r.error or (f"refused: {refused}" if refused else None)
    row = {"kind": unit["kind"], "sha": unit["sha"], "config": cfg.name, "model": model,
           "seconds": round(r.seconds, 1), "prompt_chars": r.prompt_chars, "answer_chars": r.answer_chars,
           "error": error, "truncated": truncated, "findings": r.findings, "dropped_nits": r.dropped_nits,
           "models_called": r.extra.get("models_called") or [], "summary": r.summary[:500],
           "cost_usd": r.extra.get("cost_usd"), "cost_unknown": bool(r.extra.get("cost_unknown"))}
    if r.error and r.raw:
        row["raw_tail"] = r.raw[-2000:]  # HOS-590: what the reviewer said, when it could not be read
    if cfg.verify:
        row["prover"] = {k: r.extra.get(k, 0) for k in ("proved", "refuted", "no_verdict", "uncited")}
    if unit["kind"] == "defect":
        scored = []
        for case in unit["cases"]:
            located = hits(case["region"], r.findings)
            verdicts = [judge(case["fix_note"], f) for f in located] if located and use_judge else []
            entry = {"fix": case["fix"], "located": bool(located), "judged": _verdict(verdicts, located, use_judge)}
            if cfg.verify:
                # HOS-590 review round 3: the same score over the findings the prover's annotation would keep.
                kept = [(f, v) for f, v in zip(located, verdicts or [None] * len(located), strict=True)
                        if survives(f)]
                entry["located_after_prover"] = bool(kept)
                entry["judged_after_prover"] = _verdict([v for _, v in kept], [f for f, _ in kept], use_judge)
            scored.append(entry)
        row["defects"] = scored
    elif cfg.verify:
        row["flagged_after_prover"] = sum(1 for f in r.findings if blocks(f) and survives(f))
    return row


def _verdict(verdicts: list[bool | None], located: list[dict], use_judge: bool) -> bool | None:
    """True if any located finding matched; otherwise no verdict if any judge call gave none, so a failed
    call is not counted as a non-match; otherwise False. None when nothing was located or no judge ran."""
    if not located or not use_judge:
        return None
    return True if True in verdicts else (None if None in verdicts else False)


def survives(f: dict) -> bool:
    """Whether a finding counts in the after-prover columns: every finding except one the prover refuted
    with a citation that `_cited` found in the copy. For the eval score only; the finding itself, and
    every gate that reads it, is unchanged by the prover (HOS-590 review round 3)."""
    return not (f.get("prover_verdict") == "refuted" and f.get("prover_cited") is True)


def cmd_run(args) -> int:
    cfg = CONFIGS.get(args.config)
    if not cfg:
        print(f"{RED}Unknown config {args.config!r}; see `configs`.{RESET}", file=sys.stderr)
        return 2
    # Every role of the run is resolved here, once (A9): the panel's and, with
    # --judge, the judge's; the units then read the same ids.
    begin_run()
    try:
        models = cfg.models
        judge_model = role_model(JUDGE_ROLE) if args.judge else None
    except ModelUnavailable as e:  # a missing model too (HOS-609 final round, CR2)
        print(f"{RED}{e}{RESET}", file=sys.stderr)
        return 2
    if not all(is_trusted(m) for m in models) or (judge_model is not None and not is_trusted(judge_model)):
        print(f"{RED}Model outside the named trust list.{RESET}", file=sys.stderr)
        return 2
    data = load_cases(args.set)
    by_intro: dict[str, list[dict]] = defaultdict(list)
    for c in data["cases"]:
        by_intro[c["intro"]].append(c)
    rng = random.Random(args.seed)  # noqa: S311 - a reproducible sample, not a secret
    intros = sorted(by_intro)
    rng.shuffle(intros)
    clean = sorted(data["clean"], key=lambda c: c["sha"])
    rng.shuffle(clean)
    units = [{"kind": "defect", "sha": s, "cases": by_intro[s]} for s in intros[: args.sample or None]]
    units += [{"kind": "clean", "sha": c["sha"]} for c in clean[: args.clean if args.clean is not None else None]]
    if args.units:
        # HOS-590: only the units whose sha starts with one of the given prefixes, for a probe or a re-run.
        units = [u for u in units if any(u["sha"].startswith(p) for p in args.units)]
    if not units:
        print(f"{YELLOW}Nothing to run.{RESET}")
        return 1
    # HOS-598 (F10): read REVIEW.md before the run file exists; an unreadable one
    # raised inside pool.map and left a partial run file that `report` counted.
    try:
        if cfg.rules:
            review_rules()
        defect_classes()
    except ReviewRulesMissing as e:
        print(f"{RED}{e}{RESET}", file=sys.stderr)
        return 2
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}-{cfg.name}"
    out = data_write_dir("review-eval-runs") / f"{run_id}.jsonl"
    print(f"{CYAN}{cfg.name}{RESET} ({_model(cfg)[0]}): {len(units)} reviews, seed {args.seed}, {args.workers} at a time -> {out}")
    t0 = time.monotonic()
    # "x": exclusive creation, so a second run never writes into this one's file (HOS-598).
    created = [False]
    try:
        _run_units(cfg, units, args, run_id, data, out, created)
    except Exception as e:
        # Review round 9 (N7, M003): the file this run created is a record; it is kept and marked aborted,
        # never deleted. Before it existed (another run's file included) no file is touched.
        reason = f"{type(e).__name__}: {e}"
        if created[0]:
            with out.open("a") as fh:
                fh.write(json.dumps({"kind": "aborted", "reason": reason}) + "\n")
            print(f"{RED}Run aborted ({reason}); {out} ends with an aborted row, which report skips.{RESET}",
                  file=sys.stderr)
            if isinstance(e, ReviewRulesMissing):
                return 2
            raise
        print(f"{RED}Run not started ({reason}); no run file was written.{RESET}", file=sys.stderr)
        if isinstance(e, (ReviewRulesMissing, FileExistsError)):
            return 2
        raise
    print(f"Done in {time.monotonic() - t0:.0f}s. Written: {out}")
    return 0


def _run_units(cfg: Config, units: list[dict], args, run_id: str, data: dict, out: Path,
               created: list[bool] | None = None) -> None:
    """`cmd_run`'s pool: every unit reviewed, one row each, written to `out` as it arrives.

    `created[0]` turns True once `out` was created by this call, so `cmd_run`
    knows the file is this run's own (review round 9, N7).
    """
    with ThreadPoolExecutor(max_workers=args.workers) as pool, out.open("x") as fh:
        if created is not None:
            created[0] = True
        # Refused: the meta row names the declared id and the reason, and the run
        # goes on; each unit's review() returns its own refusal (round 5, B1).
        model, refused = _model(cfg)
        meta = {"error": f"refused: {refused}"} if refused else {}
        fh.write(json.dumps({"kind": "meta", "run": run_id, "config": cfg.name, "model": model, **meta,
                             "rules": cfg.rules, "seed": args.seed, "sample": args.sample, "clean": args.clean,
                             "judge": role_model(JUDGE_ROLE) if args.judge else None, "cases_main": data["meta"]["main"],
                             "set": args.set, "units": args.units}) + "\n")
        for row in pool.map(lambda u: run_unit(cfg, u, args.judge), units):
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            mark = RED + "error" + RESET if row["error"] else f"{len([f for f in row['findings'] if blocks(f)])} blocking"
            extra = ""
            if row["kind"] == "defect":
                extra = " found " + ",".join("Y" if d["located"] else "n" for d in row["defects"])
            print(f"  {row['kind']:<6} {row['sha'][:8]} {row['seconds']:>6.0f}s  {mark}{extra}")


# ============================================================
# Report
# ============================================================


def summarise(rows: list[dict]) -> dict:
    defects = [d for r in rows if r["kind"] == "defect" and not r["error"] for d in r["defects"]]
    clean = [r for r in rows if r["kind"] == "clean" and not r["error"]]
    reviews = [r for r in rows if r["kind"] in ("defect", "clean")]
    judged = [d for d in defects if d["judged"] is not None]
    false = sum(1 for r in clean for f in r["findings"] if blocks(f))
    return {
        "reviews": len(reviews),
        "errors": sum(1 for r in reviews if r["error"]),
        "defects": len(defects),
        "located": sum(d["located"] for d in defects),
        "judged_match": sum(1 for d in judged if d["judged"]),
        # HOS-598: a located defect the judge gave no verdict on is in neither count.
        "judgeable": sum(1 for d in defects if d["judged"] is not None or not d["located"]),
        "no_verdict": sum(1 for d in defects if d["judged"] is None and d["located"]),
        "judge_ran": any(r.get("defects") and any(d["judged"] is not None for d in r["defects"]) for r in rows),
        "defect_reviews": sum(1 for r in rows if r["kind"] == "defect" and not r["error"]),
        "blocking_on_defect_diffs": sum(1 for r in rows if r["kind"] == "defect" and not r["error"]
                                        for f in r["findings"] if blocks(f)),
        "clean": len(clean),
        "false_reports": false,
        "clean_flagged": sum(1 for r in clean if any(blocks(f) for f in r["findings"])),
        "seconds": sum(r["seconds"] for r in reviews),
        "tokens_in": sum(est_tokens(r["prompt_chars"]) for r in reviews),
        "tokens_out": sum(est_tokens(r["answer_chars"]) for r in reviews),
        # HOS-590: Claude Code's API price of the calls that report one (a configuration with eyes); None
        # when no row has one, which is every proxy and every plain `claude -p` configuration.
        "cost_usd": (sum(r.get("cost_usd") or 0.0 for r in reviews)
                     if any(r.get("cost_usd") is not None for r in reviews) else None),
        "cost_unknown": any(r.get("cost_unknown") for r in reviews),
        # HOS-590 review round 3: the after-prover score, from the annotations; present on `+verify` runs only.
        "prover_ran": any("judged_after_prover" in d for d in defects) or any("flagged_after_prover" in r for r in clean),
        "located_after": sum(1 for d in defects if d.get("located_after_prover")),
        "judged_after": sum(1 for d in defects if d.get("judged_after_prover")),
        "judgeable_after": sum(1 for d in defects
                               if d.get("judged_after_prover") is not None or not d.get("located_after_prover")),
        "clean_flagged_after": sum(1 for r in clean if r.get("flagged_after_prover")),
    }


def pct(a: int, b: int) -> str:
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "n/a"


def cmd_report(args) -> int:
    run_dir = data_path("review-eval-runs")
    files = sorted(run_dir.glob("*.jsonl")) if run_dir.exists() else []
    if args.runs:
        files = [f for f in files if any(r in f.name for r in args.runs)]
    if not files:
        print(f"{YELLOW}No runs under {run_dir}.{RESET}")
        return 1
    data = load_cases(args.set)
    meta = data["meta"]
    lines = [f"# Reviewer evaluation, {datetime.now(timezone.utc):%Y-%m-%d}", "",
             f"Defect set {args.set!r}: {meta['kept']} cases kept of {meta['fix_note_commits_no_merges']} Fix-Note commits "
             f"({meta['fix_note_commits_with_merges']} with merges) on main {meta['main'][:8]}, over "
             f"{meta['introducing_commits']} introducing commits; {meta['clean_ranges']} known-clean ranges.", "",
             "Excluded, by reason:"]
    lines += [f"- {n} {reason}" for reason, n in meta["excluded"].items()]
    lines += ["", "| run | set | config | model | reviews (errors) | located | judged match | blocking per defect diff | "
                  "false reports on clean | clean ranges flagged | after prover: located, judged, clean flagged | "
                  "review time | est. tokens in/out | API price |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for f in files:
        rows = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        if rows and rows[-1].get("kind") == "aborted":
            # Review round 9 (N7): an aborted run is kept on disk and left out of the comparison.
            print(f"{YELLOW}Skipped {f.name}: the run was aborted ({rows[-1].get('reason', '?')}).{RESET}")
            continue
        m = rows[0] if rows and rows[0].get("kind") == "meta" else {}
        s = summarise(rows[1:] if m else rows)
        per = f"{s['blocking_on_defect_diffs'] / s['defect_reviews']:.1f}" if s["defect_reviews"] else "n/a"
        if s["judge_ran"]:
            jm = pct(s["judged_match"], s["judgeable"]) + (f", {s['no_verdict']} no verdict"
                                                         if s["no_verdict"] else "")
        elif m.get("judge") and s["no_verdict"]:
            jm = f"no verdict ({s['no_verdict']})"
        elif m.get("judge"):
            jm = "nothing located to judge"
        else:
            jm = "not run"
        price = "n/a" if s["cost_usd"] is None else f"${s['cost_usd']:.2f}" + (" or more" if s["cost_unknown"] else "")
        after = (f"{pct(s['located_after'], s['defects'])}, "
                 f"{pct(s['judged_after'], s['judgeable_after']) if s['judge_ran'] else 'not judged'}, "
                 f"{pct(s['clean_flagged_after'], s['clean'])}") if s["prover_ran"] else "n/a"
        # A run from before named sets has no "set" in its meta row; it ran on `cases`.
        lines.append(f"| {f.stem} | {m.get('set', 'cases')} | {m.get('config', '?')} | {m.get('model', '?')} | {s['reviews']} ({s['errors']}) | "
                     f"{pct(s['located'], s['defects'])} | {jm} | {per} | {s['false_reports']} | "
                     f"{pct(s['clean_flagged'], s['clean'])} | {after} | {s['seconds'] / 60:.1f} min | "
                     f"{s['tokens_in']:,}/{s['tokens_out']:,} | {price} |")
    lines += ["", "Located: a finding names the defect's file and a line within "
              f"{TOLERANCE} lines of the lines the fix later changed. Judged match: the judge model (role {JUDGE_ROLE}) "
              "also says the finding describes the Fix-Note's defect. False reports: bug or security findings on "
              "known-clean ranges (an upper bound; an unchanged line can still be wrong). Tokens are estimated at "
              "four characters a token; the proxy reports no usage and its subscription has no per-call price. "
              "API price: the `total_cost_usd` Claude Code reports for a configuration with eyes, what the "
              "calls would cost at API prices; the subscription they ran on charges nothing per call; \"or more\" "
              "when a rejected call's price could not be read. After prover (a `+verify` configuration only): the "
              "same scores counting every finding except one the prover refuted with a citation found in the "
              "review copy. It is a score, not a filter: the prover changes no finding, and every gate reads the "
              "findings as raised.", ""]
    text = "\n".join(lines)
    out = data_write_dir("review-eval-runs") / f"report-{datetime.now(timezone.utc):%Y-%m-%d}.md"
    out.write_text(text)
    print(text)
    print(f"{GREEN}Written: {out}{RESET}")
    return 0


def cmd_configs(_args) -> int:
    for c in CONFIGS.values():
        how = f"hunters {'+'.join(c.hunters)}, verifiers {'+'.join(c.verifiers)}, quorum {c.quorum}" \
            if c.hunters else f"rules={'yes' if c.rules else 'no'}"
        how += (f", eyes {c.eyes}" if c.eyes else "") + (f", effort {c.effort}" if c.effort else "") \
            + (f", prover {c.verify}" if c.verify else "")
        model, refused = _model(c)
        if refused:
            print(f"  {c.name} REFUSED: {refused}")
            continue
        print(f"  {c.name:<24} {model:<20} {how}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("harvest", help="build a new named defect set and its clean ranges from main")
    h.add_argument("--set", default="cases", help="set name; refused if NAME.json exists (default cases)")
    r = sub.add_parser("run", help="review a sample of the set with one configuration")
    r.add_argument("--set", default="cases", help="the set to run on (default cases)")
    r.add_argument("--config", required=True)
    r.add_argument("--sample", type=int, default=0, help="introducing commits to review (0 = all)")
    r.add_argument("--clean", type=int, default=None, help="clean ranges to review (default all)")
    r.add_argument("--seed", type=int, default=20261018)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--units", nargs="+", metavar="SHA", help="only the sampled units whose sha starts with one of these")
    r.add_argument("--judge", action="store_true", help=f"confirm located hits with the model of role {JUDGE_ROLE}")
    rp = sub.add_parser("report", help="compare runs")
    rp.add_argument("runs", nargs="*", help="substrings of run ids to include (default all)")
    rp.add_argument("--set", default="cases", help="the set whose header the report shows (default cases)")
    sub.add_parser("configs", help="list reviewer configurations")
    args = ap.parse_args()
    return {"harvest": cmd_harvest, "run": cmd_run, "report": cmd_report, "configs": cmd_configs}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
