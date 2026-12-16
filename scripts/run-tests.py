#!/usr/bin/env python3
"""The single test-gate entry point. Both push-all.py and .githooks/pre-push call this.

Default mode runs the whole suite. Two modes run less than everything:
--pre-push, the tests THIS push can reach, and --staged, the tests the staged
change can reach (both below).

--pre-push, added 2026-09-04. It reads git's ref lines from stdin, hands the
range to `scripts/utils/prepush_gate.decide`, and runs the selection that comes
back. On any doubt at all the decision is the full suite, with the reason
printed. A bare `.venv/bin/python scripts/run-tests.py` is unchanged and still runs
everything, which is what CI, the night run and anyone typing the command by hand
get. Read `scripts/utils/prepush_gate.py` for the widening conditions and
`scripts/utils/day_mode.py` for what a selection can miss.

--staged, added 2026-12-11 (HOS-593). HELM's close sequence merges a yard with
`git merge --no-ff --no-commit`, and before the merge commit this runs the
tests the merged change can reach: the files staged against HEAD, selected by
`scripts/utils/prepush_gate.decide_staged` with day mode's own index and
selector. It is NARROWED and it NEVER widens. A full run at every merge is not
wanted: the full suite is kept for the end of a body of work. So what it leaves
out is named instead of covered (`.claude/rules/scope-claims.md` obligation 2;
its obligation 3, widen back to everything, deliberately does not apply here):
every test day mode cannot reach from the staged files, and every staged file
it could not decide or that git no longer tracks, which are printed before the
run under a line saying they are NOT covered by it.

HOS-598 (F6): the selection comes from the index but pytest runs on the
working tree, so --staged refuses a tracked file whose working copy differs
from the index (`git diff --name-only`, unstaged changes), naming each: what
would run is not what the merge commit records. Untracked files are not
checked.

Exit codes of --staged beyond pytest's own (pytest uses 0 to 5):
  6  nothing is staged against HEAD; nothing to select is not a pass
  7  the staged change is not empty but the selection holds no test file;
     checked BEFORE `build_command`, which reads an empty list as every file
  8  `git diff --cached` or `git diff` failed, or the selector raised; printed,
     never a fallback
  9  a tracked file has unstaged changes, so the tree tested is not the index;
     checked after 6, so an empty stage is never reported as 9
  10 a path is unmerged (a merge stopped on a conflict); checked before 9,
     because git lists an unmerged path as unstaged too

Usage:
  .venv/bin/python scripts/run-tests.py              # the whole suite
  .venv/bin/python scripts/run-tests.py --pre-push   # git's ref lines on stdin
  .venv/bin/python scripts/run-tests.py --staged     # the tests the staged change can reach

Neither mode measures coverage, and no coverage floor is enforced anywhere: the
unit-tests step of .github/workflows/ci.yml only REPORTS coverage (no floor
since the 2026-09-21 split). Set one again there, against a fresh measurement.
"""
import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.venv_guard import child_python, ensure_venv  # noqa: E402

ensure_venv()  # pytest/pytest-cov live only in .venv; re-exec if launched elsewhere

from scripts.utils.canopus_contract import pytest_child_env  # noqa: E402
from scripts.utils.colors import CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils.day_mode import DayModeError, _git_z  # noqa: E402
from scripts.utils.prepush_gate import decide, decide_staged  # noqa: E402

EXIT_NOTHING_STAGED = 6
EXIT_NO_TEST_SELECTED = 7
EXIT_SELECTOR_FAILED = 8
EXIT_UNSTAGED = 9
EXIT_UNMERGED = 10


def build_command(tests: list[str] | None = None) -> list[str]:
    """Return the pytest argv: the whole suite, or the `--pre-push` selection.

    No `--cov`: coverage belongs to the CI unit-tests step (see the module
    docstring), and keeping it out of pyproject addopts means single-file
    `pytest tests/x.py` runs are never blocked by partial coverage.

    `tests` is the narrowed selection from `--pre-push`. It NARROWS the same
    command rather than replacing it, so the only difference between a narrowed
    run and a full one is the file list. `None` (or any empty value) means every
    file, which is what a bare invocation gets.

    `-m "not acceptance"` stays in the argv: no test carries that marker any
    more, so it excludes nothing, and keeping it keeps the command the nightly
    and the pre-push hook run byte for byte what it was.

    `-n auto` stays whatever the selection size is. Measured 2026-09-04 and
    recorded in `scripts/utils/day_mode.py`: on the same ten files, `-n 16` took
    53.5 s, `-n 8` 57.6 s, `-n 4` 62.6 s and `-n 2` 86.6 s. Fewer workers is
    strictly worse, because the sixteen pay the startup in parallel. Do not tune
    the worker count by selection size.
    """
    # -n auto: distribute the suite across all CPU cores (pytest-xdist).
    base = [child_python(), "-m", "pytest", "-q"]
    return base + ["-n", "auto", "-m", "not acceptance"] + list(tests or [])


def child_env() -> dict[str, str]:
    """The environment the pytest child gets: ours, minus everything PYTEST_.

    The scrub itself lives in canopus_contract.pytest_child_env, with the
    measurement behind it, because the contract child has to get the identical
    treatment: the two runs are read against each other, so a discipline applied
    to one of them alone makes the reading a photograph of the shell the operator
    happened to be standing in.

    CANOPUS_LAUNCHER is stamped so a reader of a child's environment can tell
    which launcher produced it. It is provenance and not a verdict.
    """
    return pytest_child_env(CANOPUS_LAUNCHER="run-tests")


def read_ref_lines() -> str:
    """Git's pre-push ref lines from stdin, or "" when there is no push to read.

    A TTY is checked FIRST and never read. `python scripts/run-tests.py
    --pre-push` typed at a prompt would otherwise block on a terminal that is
    never going to produce a ref line, and a gate that hangs is a gate that gets
    bypassed. An empty string is not a failure here; `decide` reads it as "the
    range is unknown" and returns the full suite.

    Safe across the venv re-exec. `ensure_venv()` runs at import, before argparse
    and before anything here reads, and `os.execv` carries file descriptor 0 into
    the new process image. So a hook that falls back to a bare `python3` still
    hands git's ref lines to the gate that relaunches under `.venv`. Anything that
    reads stdin EARLIER than this function would break that, which is why nothing
    does.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        return sys.stdin.read()
    except (OSError, ValueError, UnicodeDecodeError):
        # A closed, unreadable or non-UTF-8 stdin is exactly the "invoked by
        # something that is not git" case, and it widens rather than crashing.
        return ""


def pre_push_selection(root: Path) -> list[str] | None:
    """The tests this push can reach, or None for the whole suite. Prints why.

    The reason is printed on BOTH branches, deliberately. A gate that announced
    only its widenings would be indistinguishable, on a narrowed push, from one
    that had quietly stopped narrowing months ago.

    `flush=True`, because during a push stdout is a PIPE and not a terminal, so
    these lines are block-buffered and land when this process exits. MEASURED
    2026-09-05 on the first end-to-end run of the reinstalled hook: the gate line
    arrived at line 568 of 569, after 307 seconds of pytest output, because the
    CHILD writing to the same pipe flushes as it goes and the parent does not.
    Nothing was lost, and the ordering is the whole value: a human waiting on a
    push needs to know at second zero whether this is the full suite or a
    selection. `main()` flushes again before it spawns the child, which is the
    fix at the root — a print added here tomorrow inherits it.
    """
    decision = decide(root, read_ref_lines())
    if decision.full:
        print(f"{YELLOW}pre-push gate: FULL SUITE, because {decision.reason}{RESET}",
              flush=True)
        return None
    print(f"{CYAN}pre-push gate: narrowed to {decision.reason}{RESET}", flush=True)
    print(f"{GRAY}  routes: {', '.join(decision.notes)}{RESET}", flush=True)
    print(f"{GRAY}  the full suite still runs in CI on this push, and nightly "
          f"(python scripts/day-mode.py nightly){RESET}", flush=True)
    return decision.tests


def staged_selection(root: Path) -> tuple[list[str] | None, int]:
    """The tests the staged change can reach, or (None, exit code) to stop.

    Never returns an empty list as a selection: `build_command` reads an empty
    value as every file, so a run of nothing would become the whole suite while
    the gate reported a narrowed one. That case returns exit 7 here, before
    `build_command` is ever called.
    """
    try:
        decision = decide_staged(root)
    except Exception as exc:  # noqa: BLE001 - printed and turned into exit 8, never a fallback
        print(f"{RED}staged gate: the selector failed, {type(exc).__name__}: "
              f"{exc}{RESET}", flush=True)
        return None, EXIT_SELECTOR_FAILED
    if not decision.changed:
        # Review round 2 (I5): before the unstaged check, so nothing staged is never reported as exit 9.
        print(f"{YELLOW}staged gate: {decision.reason}; nothing to select, and "
              f"that is not a pass{RESET}", flush=True)
        return None, EXIT_NOTHING_STAGED
    try:
        # Review round 2 (N5): bytes, as prepush_gate reads git, so an odd path never raises a decode error.
        conflicted = _git_z(root, "diff", "--name-only", "--diff-filter=U", "-z")
        dirty = _git_z(root, "diff", "--name-only", "-z")
    except (OSError, DayModeError) as exc:
        print(f"{RED}staged gate: git diff failed, {type(exc).__name__}: {exc}{RESET}", flush=True)
        return None, EXIT_SELECTOR_FAILED
    if conflicted:
        # Review round 4 (M1): a conflict is the branch's to resolve, not HELM's unstaged work.
        print(f"{RED}staged gate: {len(conflicted)} path(s) are unmerged: the merge stopped on a conflict. "
              f"In HELM, run git merge --abort and send the paths to the yard, which merges main into its "
              f"branch and resolves them:{RESET}", flush=True)
        for rel in conflicted:
            print(f"{RED}  {rel}{RESET}", flush=True)
        return None, EXIT_UNMERGED
    if dirty:
        print(f"{RED}staged gate: {len(dirty)} tracked file(s) differ from the index, so the tree pytest "
              f"would run is not the one staged. In a yard, stage or undo them. In HELM after a merge, "
              f"run git merge --abort and stop: staging them would put unapproved edits into the merge "
              f"commit, and undoing them would discard HELM's own work:{RESET}", flush=True)
        for rel in dirty:
            print(f"{RED}  {rel}{RESET}", flush=True)
        return None, EXIT_UNSTAGED
    if decision.uncovered:
        print(f"{YELLOW}staged gate: {len(decision.uncovered)} staged file(s) are "
              f"NOT covered by this run (day mode could not decide them, or git "
              f"no longer tracks them):{RESET}", flush=True)
        for rel in decision.uncovered:
            print(f"{YELLOW}  {rel}{RESET}", flush=True)
    if not decision.tests:
        print(f"{RED}staged gate: {len(decision.changed)} staged file(s), and the "
              f"selection holds no test file; nothing was run{RESET}", flush=True)
        return None, EXIT_NO_TEST_SELECTED
    print(f"{CYAN}staged gate: narrowed to {decision.reason}{RESET}", flush=True)
    print(f"{GRAY}  routes: {', '.join(decision.notes)}{RESET}", flush=True)
    print(f"{GRAY}  the full suite is not run here; it runs at the end of a body "
          f"of work and nightly{RESET}", flush=True)
    return decision.tests, 0


def main() -> int:
    # Review round 8 (N25): a path that is not UTF-8 arrives surrogateescaped from _git_z; printing it raised
    # UnicodeEncodeError and the gate died with a traceback instead of naming the path.
    if hasattr(sys.stdout, "reconfigure"):  # a replaced stdout (a capture) has no encoding of its own to set
        sys.stdout.reconfigure(errors="backslashreplace")
    ap = argparse.ArgumentParser(description="HEADING OS test gate.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--pre-push", action="store_true",
                      help="narrow to the tests this push can reach; reads git's "
                           "ref lines from stdin and widens to everything on any doubt")
    mode.add_argument("--staged", action="store_true",
                      help="run the tests the change staged against HEAD can reach "
                           "(HELM's merged tree); never widens, exits 6 when nothing "
                           "is staged, 7 when no test is selected, 8 when the "
                           "selector fails, 9 when a tracked file has unstaged changes, 10 when a path is unmerged")
    args = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    if args.staged:
        selected, stop = staged_selection(root)
        if selected is None:
            return stop
    else:
        selected = pre_push_selection(root) if args.pre_push else None
    cmd = build_command(selected)
    # THE ROOT FIX for the ordering above. Everything printed so far belongs
    # ahead of the child's output, and into a pipe it is block-buffered and does
    # not. One flush here covers every line printed before this point, including
    # ones nobody has written yet; per-print `flush=True` covers only the prints
    # that carry it, which is the shape that decays.
    sys.stdout.flush()
    proc = subprocess.run(cmd, cwd=str(root), env=child_env())
    if proc.returncode == 0:
        print(f"{GREEN}test gate: PASS{RESET}")
    else:
        print(f"{RED}test gate: FAIL (pytest exit {proc.returncode}){RESET}")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
