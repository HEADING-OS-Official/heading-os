#!/usr/bin/env python3
"""Install machine-local git hooks for the engine (and ensure framework hooks).

.git/hooks is not shared by git, so re-run this after any fresh clone or
relocation. Installs:
  - the versioned pre-push gate (.githooks/pre-push) into the engine repo, and
    its sibling (.githooks/pre-push-data) into the data repository: each runs
    the push-path content scan of scripts/push-all.py, then the tests;
  - ensures the pre-commit framework hooks are active in each repo found.

Usage:
  python scripts/install-git-hooks.py           # install
  python scripts/install-git-hooks.py --check    # verify (exit non-zero if missing/stale)

`--check` verifies BOTH gates it claims to install: the pre-push test gate and
the pre-commit framework hook, in the engine and in the data overlay.

Coverage: none live since the 2026-09-21 test-suite split. The two gates this
installs are untouched and still fire; what went away is the check on this
installer, so `--check` is now trusted rather than verified.
"""
import argparse
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.colors import GREEN, RED, YELLOW, RESET
from scripts.utils.paths import get_workspace_root


def _hooks_dir(repo: Path) -> Path:
    """Where git will ACTUALLY look for hooks in `repo`.

    `.git` is a directory only in an ordinary clone; in a linked worktree it
    is a FILE, and a hand-spelled `<worktree>/.git/hooks` names nothing
    (MEASURED 2026-08-29: install died with NotADirectoryError). Ask git. Fall back to the literal layout only when there is no git to
    ask, which is the shape every other caller here already handles.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-path", "hooks"],
            capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return repo / ".git" / "hooks"
    if not out:
        return repo / ".git" / "hooks"
    return Path(out) if Path(out).is_absolute() else repo / out


def install_pre_push(repo: Path, src: Path) -> None:
    """Copy the versioned pre-push hook into repo/.git/hooks and mark executable."""
    dest = _hooks_dir(repo) / "pre-push"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    dest.chmod(0o755)


def pre_push_verdict(repo: Path, src: Path | None = None) -> tuple[bool, str]:
    """(ok, what this check actually established) for repo's pre-push hook.

    The verdict text is returned rather than printed because the caller owns the
    wording, and because a check whose message says more than its method
    established is the defect `.claude/rules/scope-claims.md` names. This one
    said "MISSING/stale" while asking only whether the file contained the string
    `run-tests.py`, which every version of the hook contains.

    MEASURED 2026-09-05 in HELM: the installed hook was the pre-2026-09-04
    shape, running `run-tests.py` with no `--pre-push` and no stdin replay, so
    every push from this clone ran all 24,805 tests and the narrowing shipped
    the day before had never once run. `--check` printed "engine pre-push hook
    present" and exited 0 over it. A gate one version behind is exactly the
    state this script exists to detect.

    `install_pre_push` is a plain `copyfile` with nothing stamped in, so a byte
    comparison against the versioned source is exact. When that source cannot be
    read -- a partial checkout, a package that drops dotfiles -- the comparison
    is IMPOSSIBLE rather than passed: fall back to the marker and say so, so the
    caller reports reduced coverage instead of a clean bill.
    """
    dest = _hooks_dir(repo) / "pre-push"
    if not dest.is_file():
        return False, "no pre-push hook installed"
    if not os.access(dest, os.X_OK):
        return False, "the installed pre-push hook is not executable, so git will not run it"
    try:
        installed = dest.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"the installed pre-push hook could not be read ({exc})"
    if "run-tests.py" not in installed:
        return False, "the installed pre-push hook does not run the test gate"
    if src is None:
        return True, "runs the test gate (not compared against the versioned source)"
    try:
        versioned = Path(src).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, (f"runs the test gate ({src} unreadable, so it was not "
                      f"compared against the versioned source)")
    if installed != versioned:
        return False, (f"STALE: the installed hook differs from {src}. "
                       f"Re-install:  python scripts/install-git-hooks.py")
    return True, "matches the versioned source"


DATA_GATE_MARKER = "heading-os-data-test-gate"


ENGINE_ROOT_PLACEHOLDER = "@@ENGINE_ROOT@@"


def install_pre_push_data(repo: Path, src: Path, engine: Path | None = None) -> None:
    """Install the DATA overlay's pre-push gate, replacing the stock git-lfs hook.

    The replacement is deliberate and safe only because the shipped hook delegates
    to `git lfs pre-push` itself. A run held it to that until the 2026-09-21
    test-suite split parked it, so the delegation is now maintained by whoever
    edits the template. A data overlay tracks LFS objects, so a hook that forgets
    the delegation silently stops uploading them, and that failure is silent on
    both ends now.

    The engine root is STAMPED IN here rather than guessed at run time. A data
    overlay has no interpreter of its own and borrows the engine's `.venv`; the
    hook used to find it as "the sibling named .heading-os", which is a layout
    this workspace does not promise and which fails toward a bare `python3`
    instead of toward an error. This function already knows the real path, so it
    writes it.
    """
    engine = Path(engine) if engine is not None else get_workspace_root()
    dest = _hooks_dir(repo) / "pre-push"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # shlex-quoted: the template line is `ENGINE=@@ENGINE_ROOT@@`, and a path
    # stamped inside double quotes ran any `$(...)` it held at every push
    # (MEASURED 2026-11-01 on a scratch data repository, HOS-301 review).
    body = src.read_text(encoding="utf-8").replace(
        ENGINE_ROOT_PLACEHOLDER, shlex.quote(str(Path(engine).resolve())))
    dest.write_text(body, encoding="utf-8")
    dest.chmod(0o755)


def check_pre_push_data(repo: Path, src: Path | None = None) -> bool:
    """True if the DATA overlay's pre-push gate is installed AND still resolves.

    The marker alone is not enough once the engine path is stamped in at install
    time. Relocate the workspace and the stamp goes stale while the marker stays
    put, so a check that reads only the marker would report a gate that has
    quietly fallen back to a bare `python3`. That is the shape
    `.claude/rules/scope-claims.md` names: a sentence asserting more than the
    method established. So the stamp is resolved here too.
    """
    dest = _hooks_dir(repo) / "pre-push"
    if not dest.is_file():
        return False
    if not os.access(dest, os.X_OK):
        # git does not run a hook without the executable bit (HOS-580).
        return False
    body = dest.read_text(encoding="utf-8")
    if DATA_GATE_MARKER not in body:
        return False
    if not _stamped_engine_exists(body):
        return False
    if src is None or not Path(src).is_file():
        return True
    # Compared like the engine hook, with the hook's OWN stamp written back in,
    # so a hook one version behind reads stale whichever checkout installed it.
    stamp = next((_stamp_value(ln.strip()[len("ENGINE="):])
                  for ln in body.splitlines() if ln.strip().startswith("ENGINE=")), None)
    if stamp is None:
        return False
    # Rebuilt QUOTED, so a hook stamped the old way (inside double quotes)
    # reads stale and is re-installed.
    want = Path(src).read_text(encoding="utf-8").replace(ENGINE_ROOT_PLACEHOLDER, shlex.quote(stamp))
    return body == want


def _stamp_value(text: str) -> "str | None":
    """The path an `ENGINE=` assignment holds, read the way the shell reads it."""
    try:
        words = shlex.split(text, comments=True)
    except ValueError as exc:
        print(f"{YELLOW}unreadable ENGINE= stamp in the data pre-push hook ({exc}){RESET}")
        return None
    return words[0] if len(words) == 1 else None


def _stamped_engine_exists(body: str) -> bool:
    """True if the installed hook's ENGINE= line points at a directory."""
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped.startswith("ENGINE="):
            continue
        value = _stamp_value(stripped[len("ENGINE="):])
        if value is None or value == ENGINE_ROOT_PLACEHOLDER:
            return False
        return Path(value).is_dir()
    # No ENGINE= line at all: an older hook that guessed the path at run time.
    # Nothing to resolve, so nothing to call stale.
    return True


def data_repo_to_gate(data_root: Path, engine: Path) -> Path | None:
    """The data overlay that should carry its own gate, or None.

    Returns None where gating it would be wrong rather than merely
    unnecessary: the single-repo mode, where data_root IS the engine and the
    engine gate already covers it; a data root that is not a repository; and a
    data root that is simply absent.
    """
    if data_root is None:
        return None
    data_root = Path(data_root)
    if not data_root.is_dir():
        return None
    if data_root.resolve() == Path(engine).resolve():
        return None
    if not (data_root / ".git").exists():
        return None
    return data_root


def ensure_pre_commit(repo: Path) -> None:
    """Best-effort: ensure the pre-commit framework hooks are installed."""
    if (repo / ".pre-commit-config.yaml").is_file():
        subprocess.run(["pre-commit", "install"], cwd=str(repo), check=False)


PRE_COMMIT_FRAMEWORK_MARKER = "File generated by pre-commit"


def check_pre_commit(repo: Path) -> "bool | None":
    """Is the pre-commit framework hook live in `repo`? None = out of scope.

    `--check` used to verify the pre-push gate and nothing else, while this
    file's docstring says the script ensures the framework hooks too. So a repo
    with the push gate installed and `pre-commit install` never run exited 0 --
    reporting healthy with every COMMIT-time gate absent, the secret scanner
    among them.

    None means the repo carries no `.pre-commit-config.yaml`, so there was
    never anything to install here; that is distinct from False, which means
    the config is there and the hook is not.
    """
    if not (repo / ".pre-commit-config.yaml").is_file():
        return None
    hook = _hooks_dir(repo) / "pre-commit"
    if not hook.is_file():
        return False
    return PRE_COMMIT_FRAMEWORK_MARKER in hook.read_text(encoding="utf-8", errors="replace")


def _report_pre_commit(repo: Path, label: str) -> bool:
    """Print `check_pre_commit`'s verdict for one repo; True when nothing is wrong."""
    state = check_pre_commit(repo)
    if state is None:
        print(f"{YELLOW}{label}: no .pre-commit-config.yaml; no commit-time gate to verify{RESET}")
        return True
    if state:
        print(f"{GREEN}{label} pre-commit framework hook present{RESET}")
        return True
    print(f"{RED}{label} pre-commit framework hook MISSING -- run `pre-commit install` "
          f"in {repo}{RESET}")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Install/verify HEADING OS git hooks.")
    ap.add_argument("--check", action="store_true", help="verify only; exit non-zero if missing/stale")
    args = ap.parse_args()

    engine = get_workspace_root()
    src = engine / ".githooks" / "pre-push"
    data_src = engine / ".githooks" / "pre-push-data"

    from scripts.utils.paths import get_data_root
    data = data_repo_to_gate(Path(get_data_root()), engine)

    if args.check:
        ok, why = pre_push_verdict(engine, src)
        print(f"{GREEN}engine pre-push hook: {why}{RESET}" if ok
              else f"{RED}engine pre-push hook: {why}{RESET}")
        ok = _report_pre_commit(engine, "engine") and ok
        if data is not None:
            data_ok = check_pre_push_data(data, data_src)
            print(f"{GREEN}data overlay pre-push hook present{RESET}" if data_ok
                  else f"{RED}data overlay pre-push hook MISSING/stale{RESET}")
            ok = _report_pre_commit(data, "data overlay") and data_ok and ok
        else:
            print(f"{YELLOW}no separate data overlay repo; nothing to gate there{RESET}")
        return 0 if ok else 1

    # The hook sources are versioned in the engine tree, and `--check` above
    # needs neither. A fresh clone that is missing one -- a partial checkout, a
    # renamed .githooks, a package that drops dotfiles -- is exactly the case
    # this script's docstring tells you to run it for, and it died there with a
    # `shutil.copyfile` traceback instead of saying what was absent.
    missing = [p for p in [src] + ([data_src] if data is not None else [])
               if not p.is_file()]
    if missing:
        for p in missing:
            print(f"{RED}missing hook source: {p}{RESET}", file=sys.stderr)
        print(f"{RED}The hooks are versioned under {engine / '.githooks'}. Restore them "
              f"(`git checkout -- .githooks`) and re-run.{RESET}", file=sys.stderr)
        return 2

    install_pre_push(engine, src)
    ensure_pre_commit(engine)
    print(f"{GREEN}installed engine pre-push test gate + ensured pre-commit hooks{RESET}")
    if data is not None:
        install_pre_push_data(data, data_src, engine)
        ensure_pre_commit(data)
        print(f"{GREEN}installed data overlay pre-push test gate at {data}{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
