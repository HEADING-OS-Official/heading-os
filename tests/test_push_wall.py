"""GUARANTEE: the push-time content scan refuses a planted credential, and neither of the two bypasses an operator can reach by hand gets one past it.

FAILURE A: a private byte reaching this public repository. This is the last wall
before the wire, so it is the one whose silence is unrecoverable.

HOW IT IS DRIVEN. `content_scan` in `scripts/push-all.py` is the function
`push_repo` calls before any push, loaded here by path and run over a THROWAWAY
git repository built per test under pytest's `tmp_path`. Its `origin/main` is
created with `git update-ref`, which is a local ref write: nothing in this file
contacts a network remote or writes to either real repository. Every
`git push` here, the one `supervised_push` makes included, goes to a bare
repository under `tmp_path`. The observable consequence asserted is the exit code the wall raises through
`sys.exit`, never the wording of its complaint.

THE TWO BYPASSES, which is why the repositories here carry history rather than
only a working tree. `.claude/rules/security.md` names `git commit --no-verify`
and a redirected `core.hooksPath` as the two gates a person can switch off by
hand, the second having once silently bypassed every hook. Both are exercised
against a secret that was committed and then WIPED FROM DISK, because that is
the shape in which a disarmed commit gate actually reaches a push: the file is
gone, the blob is not. The scan is unbypassable precisely because it does not
run as a git hook, so neither switch is in its path.

NOT CLAIMED. This covers the CONTENT wall over the push delta and the unpushed
history, and one question of the engine-cleanliness wall beside it: which
history paths it excuses as already published, and which history hits the
content wall excuses as already published in the same path (the next two
tests), and that each ratchet in `RATCHETS` (`scripts/utils/push_ratchets.py`)
stops the push when its scanner refuses (HOS-156), and that a forced push through `supervised_push` replaces
the remote's history only under a current lease, all leased refs or none
(HOS-59), and that a PUBLIC remote is refused unless the caller names
exactly that remote, the engine's own never
(`test_public_remote_refused_unless_it_is_the_named_official_remote`). It says
nothing else about the routing walls, nothing about `scripts/publish-service.py`, which is a second
publication path with its own copy of this scan, and nothing about what happens
after the walls pass. Three functions added for HOS-548 (2026-12-08) drive more
than `content_scan`: `push_repo` itself, with its push replaced by a recorder (a
file that arrives after the scan); `main`, `pre_push_scan` and
`remote_objection` over invented roots (a data root naming the engine
checkout); and `content_scan` on a repository with no `origin/main`. Outside
those three it does not establish that `push_repo` calls `content_scan` before
pushing; it establishes only what `content_scan` does when called. No
fixture value was added to any allowlist: the planted credential is assembled at
run time from fragments, so no credential-shaped literal exists in this file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import time
import uuid
import sys
from pathlib import Path

from scripts.canopus_check import git_child_env

import pytest

ROOT = Path(__file__).resolve().parent.parent

# MEASURED 2026-09-21: scripts/utils/secret_patterns.py carries 17 patterns, each
# with a distinct description. The floor sits OUTSIDE every loop, because a loop
# over a pattern table that came back empty passes while checking nothing, and an
# emptied table is exactly what a weakened wall looks like.
PATTERN_FLOOR = 17

# The exit status `_refuse_on_scanner` raises. MEASURED 2026-09-21 on all three
# refusal cases below.
REFUSED = 2


def _planted_line() -> str:
    """One credential-shaped value, assembled here rather than written out.

    Deliberately not a literal. This workspace's own PreToolUse wall refused the
    writing of this file on 2026-09-21 when an earlier draft carried a token
    literal, and the wall was right: obligation 7 says change the fixture, never
    teach a gate that one particular thing looks private but is fine.
    """
    return "AWS_ACCESS_KEY_ID=" + "AKIA" + "ZZQX" + "3" * 12 + "\n"


@pytest.fixture(scope="module")
def push_all():
    """`scripts/push-all.py`, loaded by path because its name is not a module name.

    The interpreter is checked first. `push-all.py` calls `ensure_venv()` at
    import, which `os.execv`s the process under `.venv/bin/python` when it is run
    by any other interpreter; under pytest that would restart the whole run. A
    no-op is what is wanted here, and asserting it is cheaper than discovering it.
    """
    venv = ROOT / ".venv"
    # `sys.prefix`, not the resolved executable: `.venv/bin/python` is a symlink
    # onto the system interpreter, so resolving it lands outside the venv and the
    # check would fail against a correct interpreter. `ensure_venv` asks a
    # different question: it compares `interpreter_identity(sys.executable)`
    # with that of `.venv/bin/python`: the interpreter's resolved parent
    # directory paired with its resolved file. The two agree under a correct venv, and `conftest.py` sets the
    # relaunch sentinel so a disagreement still cannot re-exec pytest.
    if Path(sys.prefix) != venv:
        pytest.fail(
            f"this file must run under {venv}/bin/python; scripts/push-all.py "
            f"re-execs itself there at import and would restart pytest. "
            f"Current prefix: {sys.prefix}")
    target = ROOT / "scripts" / "push-all.py"
    if not target.is_file():
        pytest.fail(f"the push wall is not at {target}, so it cannot be driven")
    spec = importlib.util.spec_from_file_location("heading_push_all_under_test", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, check=False, timeout=120,
                          env=git_child_env() if env is None else env)


def _bang_env(tmp_path: Path, command: str, *, then_model: bool = False) -> dict:
    """A session whose newest entry is the operator's `! <command>`.

    His prompt before it asks for nothing. The record has the shape MEASURED
    2026-12-15 in a real transcript (see `scripts/utils/operator_word.py`).
    `then_model` adds a model message after it: the session acted since.
    """
    env = _claude_env(tmp_path, "fix the typo in the notes")
    sid = env["CLAUDE_CODE_SESSION_ID"]
    transcript = next(Path(env["CLAUDE_CONFIG_DIR"]).glob(f"projects/*/{sid}.jsonl"))
    records = [{"type": "user", "rowSource": "local", "isSidechain": False, "sessionId": sid,
                "message": {"role": "user", "content": f"<bash-input> {command}</bash-input>"}},
               {"type": "attachment", "sessionId": sid}]
    if then_model:
        records.append({"type": "assistant", "sessionId": sid,
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}})
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records))
    return env


def _claude_env(tmp_path: Path, prompt: str | None) -> dict:
    """A Claude Code session's environment whose latest operator prompt is `prompt`.

    The transcript is invented under `tmp_path`, in the shape the harness
    writes (a typed user record and its capped `last-prompt` record), and found
    through `CLAUDE_CONFIG_DIR` and the session id exactly as a real one is.
    `prompt=None` leaves no transcript at all: a session whose word cannot be
    read. Deterministic whether or not pytest itself runs inside a session.
    """
    sid = str(uuid.uuid4())
    home = tmp_path / f"claude-home-{sid}"
    if prompt is not None:
        folder = home / "projects" / "-zzqx-probe"
        folder.mkdir(parents=True, exist_ok=True)
        records = [{"type": "user", "promptSource": "typed", "sessionId": sid,
                    "message": {"role": "user", "content": prompt}},
                   {"type": "last-prompt", "lastPrompt": prompt, "sessionId": sid}]
        (folder / f"{sid}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return {**git_child_env(), "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": sid,
            "CLAUDE_CONFIG_DIR": str(home)}


def _arm_data_hook(work: Path) -> None:
    """The versioned data hook, stamped with this checkout as the engine."""
    body = (ROOT / ".githooks" / "pre-push-data").read_text(encoding="utf-8")
    hook = Path(_git(work, "rev-parse", "--git-path", "hooks").stdout.strip())
    hook = hook if hook.is_absolute() else work / hook
    hook.mkdir(parents=True, exist_ok=True)
    (hook / "pre-push").write_text(body.replace("@@ENGINE_ROOT@@", str(ROOT)), encoding="utf-8")
    (hook / "pre-push").chmod(0o755)


def _throwaway_repo(tmp_path: Path, name: str) -> Path:
    """A repository with one honest commit already behind `origin/main`.

    `update-ref` rather than a push: the wall's history pass reads
    `origin/main..HEAD`, and that ref has to exist for there to be a delta at
    all, but nothing here may contact a remote. Writing the ref locally gives the
    same starting state with no network and no push.
    """
    repo = tmp_path / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "ZZQX probe")
    (repo / "README.md").write_text("ZZQX baseline\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "baseline")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _commit_then_wipe(repo: Path, *extra: str) -> None:
    """Plant the credential, commit it, then delete the file from the tree."""
    (repo / "creds.env").write_text(_planted_line(), encoding="utf-8")
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "planted", *extra).returncode == 0
    (repo / "creds.env").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "wiped", *extra)
    assert not (repo / "creds.env").exists(), (
        "the fixture is meant to leave the credential in history and NOT on "
        "disk; a working-tree hit would let the weaker leg pass this test")


def _scan(push_all, repo: Path) -> int:
    """Drive the wall. Returns the exit status it raised, or 0 when it allowed."""
    try:
        push_all.content_scan(repo, will_commit=True)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_a_credential_in_the_push_delta_is_refused(push_all, tmp_path):
    """The working-tree leg: staged bytes about to become a commit."""
    repo = _throwaway_repo(tmp_path, "delta")
    (repo / "creds.env").write_text(_planted_line(), encoding="utf-8")
    _git(repo, "add", "-A")
    assert _scan(push_all, repo) == REFUSED


def test_a_credential_committed_with_no_verify_and_wiped_is_still_refused(
        push_all, tmp_path):
    """The first named bypass, with the commit gate skipped outright.

    MEASURED 2026-09-21: the file is absent from disk and the blob is carried by
    an unpushed commit, and the wall refuses on the history pass.
    """
    repo = _throwaway_repo(tmp_path, "noverify")
    _commit_then_wipe(repo, "--no-verify")
    assert _scan(push_all, repo) == REFUSED


def test_a_credential_committed_under_a_redirected_hooks_path_is_still_refused(
        push_all, tmp_path):
    """The second named bypass, and the one that once bypassed every hook.

    `core.hooksPath` is pointed at an empty directory, so the commit runs with no
    hook of any kind. The push wall is not a hook and does not notice.
    """
    repo = _throwaway_repo(tmp_path, "hookspath")
    empty = tmp_path / "no-hooks-here"
    empty.mkdir()
    _git(repo, "config", "core.hooksPath", str(empty))
    assert _git(repo, "config", "--get", "core.hooksPath").stdout.strip() == str(empty), (
        "the redirect did not take, so this test would pass against an ordinary "
        "commit and prove nothing about the bypass")
    _commit_then_wipe(repo)
    assert _scan(push_all, repo) == REFUSED


def test_an_honest_repository_still_passes(push_all, tmp_path):
    """The other direction, and it is not optional.

    A wall that refuses everything satisfies all three cases above and stops
    every backup. Without this, replacing `content_scan` with `sys.exit(2)`
    would leave this file green.
    """
    repo = _throwaway_repo(tmp_path, "honest")
    (repo / "notes.md").write_text("ZZQX ordinary content\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "honest")
    assert _scan(push_all, repo) == 0


def test_the_wall_names_a_scanner_that_exists_and_still_carries_its_patterns(push_all):
    """A wall pointed at nothing refuses nothing, whatever its code says.

    The pattern table is read from the gate at run time and never copied here:
    an enumeration of what a guard matches publishes, by the same act, what it
    does not, and this repository is public. Only the SIZE is asserted.
    """
    scanner = push_all.SCANNER
    if not Path(scanner).is_file():
        pytest.fail(f"scripts/push-all.py drives {scanner}, which does not exist, "
                    f"so every push would refuse or pass without reading anything")
    from scripts.utils.secret_patterns import SECRET_PATTERNS
    assert len(SECRET_PATTERNS) >= PATTERN_FLOOR, (
        f"the scanner carries {len(SECRET_PATTERNS)} patterns, below the "
        f"{PATTERN_FLOOR} measured 2026-09-21. The wall now refuses LESS than it "
        f"did, which is a weakening rather than a test to wave through.")


# Base tree for the published-engine case: a map whose `docs/` PREFIX says
# engine, and one file under it. The prefix is the trap: a wall trusting the
# base map alone would excuse every new path under `docs/` too.
_BASE_MAP = 'default: private\ndata_default: private\nrules:\n  "docs/": engine\n'


@pytest.mark.parametrize("case, expected", [
    # Edited in the range, then deleted: the remote holds it as engine and HEAD
    # no longer carries it. Refused before 2026-09-25, which is the defect.
    ("left-the-engine", 0),
    # Absent from the base tree, added then deleted inside the range. The base
    # map's prefix covers it; the base TREE does not, so it is judged by HEAD's.
    ("new-private-in-history", REFUSED),
    # Edited and still on disk: the working tree is judged by HEAD's map alone.
    ("still-on-disk", REFUSED),
])
def test_history_already_published_as_engine_is_excused_and_nothing_else(
        push_all, tmp_path, monkeypatch, case, expected):
    """FAILURE A, both directions of `published_engine_paths` through the real wall.

    Every `docs/zzqx-*` path is refused under this checkout's own lists,
    which is the one `engine_clean_scan` judges HEAD by, so the first case goes
    red against the wall as it was before 2026-09-25 and the other two go red if
    the excuse is widened to the base map alone or to files on disk.
    """
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)
    repo = tmp_path / case
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "ZZQX probe")
    (repo / "config").mkdir()
    (repo / "config" / "routing-map.yaml").write_text(_BASE_MAP, encoding="utf-8")
    (repo / "docs").mkdir()
    left = repo / "docs" / "zzqx-left.md"
    left.write_text("ZZQX published\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "baseline")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    target = left if case != "new-private-in-history" else repo / "docs" / "zzqx-new.md"
    target.write_text("ZZQX edited in the range\n", encoding="utf-8")
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "edit").returncode == 0
    if case != "still-on-disk":
        # Both files leave, so nothing private is left on disk and a refusal
        # can only come from the history path under test.
        for gone in {target, left}:
            gone.unlink()
        _git(repo, "add", "-A")
        assert _git(repo, "commit", "-q", "-m", "leave").returncode == 0

    from scripts.utils.workspace import routing_verdict
    assert routing_verdict(target.relative_to(repo).as_posix()) != "engine", (
        "the fixture path must not route engine under HEAD's lists, or no case "
        "here tests the excuse at all")
    if case != "still-on-disk":
        assert not (repo / "docs").exists() or not any((repo / "docs").iterdir())
    try:
        push_all.engine_clean_scan(repo)
        status = 0
    except SystemExit as exc:
        status = int(exc.code or 0)
    assert status == expected
    if expected == 0:
        # The excused blob must still reach the content wall's selection.
        published = push_all.published_engine_paths(repo)
        assert push_all.engine_text_rels(["docs/zzqx-left.md"], published) == [
            "docs/zzqx-left.md"]


_HIST_OLD, _HIST_NEW, _HIST_BIN = "config/zzqx-hist.txt", "scripts/zzqx_hist.py", "config/zzqx-hist.pdf"


def _history_allowlist(repo: Path, *paths: str, reason: str = " probe") -> None:
    """The temp repo's own allowlist, carrying only a `history:` section."""
    body = "".join(f"  - path: {p}\n    reason:{reason}\n" for p in paths)
    (repo / "config" / "engine-allowlist.yaml").write_text(
        "history:\n" + (body or "  []\n"), encoding="utf-8")


@pytest.mark.parametrize("case, expected", [
    # Added in the range, renamed before HEAD, listed in HEAD's `history`.
    ("renamed-and-listed", 0),
    # The same range, HEAD's `history` empty.
    ("renamed-not-listed", REFUSED),
    # The entry exists only inside the range: added with the file, removed with the rename.
    ("listed-only-inside-range", REFUSED),
    # A binary path the content wall cannot read, listed at HEAD.
    ("listed-binary", REFUSED),
    # Listed at HEAD but still in HEAD's tree and on disk: today's lists judge it.
    ("listed-but-on-disk", REFUSED),
    # Listed at HEAD with `reason:` left empty, which YAML reads as None.
    ("listed-null-reason", REFUSED),
])
def test_history_section_of_heads_allowlist_excuses_a_departed_path_and_nothing_else(
        push_all, tmp_path, monkeypatch, case, expected):
    """FAILURE A, both directions of `history_allowed_paths` through the real wall.

    Routing is judged by THIS checkout's lists; `history_allowed_paths` reads
    the temp repo's own allowlist at its HEAD. `renamed-and-listed` goes red
    against the wall before HOS-494; the other four go red if the excuse is
    taken from a commit inside the range, covers a binary or NEVER path, or
    reaches a file HEAD still carries.
    """
    from scripts.utils.workspace import routing_verdict
    assert routing_verdict(_HIST_OLD, tree="engine") != "engine"
    assert routing_verdict(_HIST_NEW, tree="engine") == "engine"
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)

    repo = _throwaway_repo(tmp_path, case)
    (repo / "config").mkdir()
    (repo / "scripts").mkdir()
    old = repo / (_HIST_BIN if case == "listed-binary" else _HIST_OLD)
    old.write_text("ZZQX empty template\n", encoding="utf-8")
    _history_allowlist(repo, *([old.relative_to(repo).as_posix()]
                               if case == "listed-only-inside-range" else []))
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "add").returncode == 0

    if case == "listed-binary":
        old.unlink()
    elif case != "listed-but-on-disk":
        old.rename(repo / _HIST_NEW)
    # HEAD's `history`: empty where the case says so, else the path the range carried.
    listed = {"listed-binary": [_HIST_BIN], "renamed-not-listed": [],
              "listed-only-inside-range": []}.get(case, [_HIST_OLD])
    _history_allowlist(repo, *listed, reason="" if case == "listed-null-reason" else " probe")
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "rename").returncode == 0

    try:
        push_all.engine_clean_scan(repo)
        status = 0
    except SystemExit as exc:
        status = int(exc.code or 0)
    assert status == expected
    if expected == 0:
        # The excused blob must still reach the content wall's selection.
        union = (push_all.published_engine_paths(repo)
                 | push_all.history_allowed_paths(repo))
        assert push_all.engine_text_rels([_HIST_OLD], union) == [_HIST_OLD]


# The content-wall excuse below is driven with an INVENTED denylist: the wall's
# own `build_denylist` is swapped for one holding two made-up tokens, so no real
# entity reaches this public file. The probe path routes `engine` under this
# checkout's map, which the test asserts rather than assumes.
_PROBE = "scripts/zzqx_probe.py"
_OTHER = "scripts/zzqx_second.py"  # sorts after _PROBE: judged second
_OLD, _NEW = "zzqxpublishedtoken", "zzqxunpublishedtoken"


@pytest.mark.parametrize("case, expected", [
    # The base carries the token in this path; an unpushed version edits the
    # file and keeps it, a later commit drops it. Refused before 2026-09-25.
    ("already-published", 0),
    # A token the base version of the path never carried, added then removed.
    ("new-to-path", REFUSED),
    # The published token, but in a path whose base version never carried it.
    ("published-elsewhere", REFUSED),
    # The published token still on disk in the push delta: judged as always.
    ("still-on-disk", REFUSED),
])
def test_history_token_already_published_in_the_same_path_is_excused_and_nothing_else(
        push_all, tmp_path, monkeypatch, case, expected):
    """FAILURE A, both directions of the content wall's history excuse.

    The first case goes red against the wall as it was before 2026-09-25; the
    other three go red if the excuse is widened to any token of a published
    path, to a token published in any path, or to files on disk.
    """
    from scripts.utils.content_denylist import Denylist
    from scripts.utils.workspace import get_routing_destination

    for rel in (_PROBE, _OTHER):
        assert get_routing_destination(rel) == "engine", (
            f"{rel} must route engine, or the content wall never reads it")
    dl = Denylist(tokens={_OLD: "handle", _NEW: "handle"})
    dl._compile()
    monkeypatch.setattr(push_all, "build_denylist", lambda *_a, **_k: dl)
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)
    repo = _throwaway_repo(tmp_path, case)
    probe = repo / _PROBE
    probe.parent.mkdir()
    probe.write_text(f"ALLOW = ['{_OLD}']\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "published")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    target, token = {"already-published": (probe, _OLD),
                     "new-to-path": (probe, _NEW),
                     "published-elsewhere": (repo / _OTHER, _OLD),
                     "still-on-disk": (probe, _OLD)}[case]
    if case == "published-elsewhere":
        # The published path is also edited in the range, so its own excuse is
        # already computed when the second path is judged.
        probe.write_text(f"# edited\nALLOW = ['{_OLD}']\n", encoding="utf-8")
    target.write_text(f"# edited\nALLOW = ['{token}']\n", encoding="utf-8")
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-q", "-m", "range").returncode == 0
    if case != "still-on-disk":
        probe.write_text("ALLOW = []\n", encoding="utf-8")
        if target != probe:
            target.unlink()
        _git(repo, "add", "-A")
        assert _git(repo, "commit", "-q", "-m", "dropped").returncode == 0
        on_disk = "".join(p.read_text(encoding="utf-8")
                          for p in (repo / "scripts").iterdir())
        assert _OLD not in on_disk and _NEW not in on_disk, (
            "a token left on disk would let the disk sweep answer for history")
    try:
        push_all.engine_content_scan(repo, tmp_path, will_commit=True)
        status = 0
    except SystemExit as exc:
        status = int(exc.code or 0)
    assert status == expected


def _ratchet_ids():
    from scripts.utils.push_ratchets import RATCHETS
    assert len(RATCHETS) >= 6, "the ratchet table came back short; a loop over it would check nothing"
    return [r.name for r in RATCHETS]


@pytest.mark.parametrize("name", _ratchet_ids())
@pytest.mark.parametrize("scanner_exit, expected", [(1, REFUSED), (0, 0)])
def test_every_push_ratchet_stops_the_push_when_its_scanner_refuses(
        push_all, monkeypatch, name, scanner_exit, expected):
    """FAILURE A: a ratchet that PRINTS its refusal must also STOP the push.

    HOS-156, MEASURED 2026-09-28: `outside_workspace_writes_ratchet` printed
    "REFUSING TO PUSH" and returned, and push-all pushed the engine anyway. The
    `engine-only` ratchet in this table is the one that keeps a non-engine file
    out of this public repository. The scanner is replaced by its verdict, so
    no scanner runs; the exit code is what is asserted, never the wording. The
    refusing half goes red against the code before HOS-156 for
    `outside-workspace-writes`; the passing half goes red if any ratchet
    refuses a clean scan.
    """
    from scripts.utils.push_ratchets import RATCHETS
    ratchet = next(r for r in RATCHETS if r.name == name)
    gate = getattr(push_all, name.replace("-", "_") + "_ratchet", None)
    if gate is None:
        pytest.fail(f"ratchet {name} is in the table but push-all has no function for it")
    monkeypatch.setattr(push_all, "run_ratchet", lambda _repo, r: (
        subprocess.CompletedProcess([r.script], scanner_exit, "ZZQX\n", "")
        if r is ratchet else pytest.fail(f"{name} ran {r.name}")))
    try:
        gate(ROOT)
        status = 0
    except SystemExit as exc:
        status = int(exc.code or 0)
    assert status == expected


def _published_then_rewritten(tmp_path: Path) -> tuple[Path, Path, dict]:
    """A repository whose main and annotated tag were pushed, then rewritten.

    The remote is a bare repository under `tmp_path`; nothing leaves the
    machine. The rewrite keeps the tree and replaces the commit, which is the
    shape a history cleanup leaves: every id differs, nothing on disk does.
    Returns (work, remote, the ids the remote holds before the forced push).
    """
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "probe@example.invalid")
    _git(work, "config", "user.name", "ZZQX probe")
    (work / "README.md").write_text("ZZQX baseline\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "baseline")
    _git(work, "tag", "-a", "zzqx-v0", "-m", "ZZQX tag")
    _git(work, "remote", "add", "origin", str(remote))
    assert _git(work, "push", "-q", "origin", "main", "refs/tags/zzqx-v0").returncode == 0
    before = {ref: _git(remote, "rev-parse", ref).stdout.strip()
              for ref in ("refs/heads/main", "refs/tags/zzqx-v0")}
    new = _git(work, "commit-tree", "HEAD^{tree}", "-m", "rewritten").stdout.strip()
    _git(work, "update-ref", "refs/heads/main", new)
    _git(work, "tag", "-f", "-a", "zzqx-v0", "-m", "ZZQX tag", new)
    return work, remote, before


@pytest.mark.parametrize("lease", ["current", "stale", "missing-id"])
def test_a_forced_push_replaces_only_the_history_the_caller_saw(tmp_path, lease):
    """HOS-59: `force_with_lease` rewrites the remote, and only under a current lease.

    Both directions, through `supervised_push` itself against a local bare
    remote, asserting the ids the remote holds afterwards. "current" replaces
    main and the tag and is verified; "stale" (the remote holds something else
    than the caller saw) and "missing-id" (no explicit expected id) must leave
    the remote exactly as it was. Red against the code before 2026-10-04, which
    had no such parameter and could push one branch fast-forward only.
    """
    from scripts.utils.git_push import supervised_push

    work, remote, before = _published_then_rewritten(tmp_path)
    leases = {"current": dict(before),
              "stale": {**before, "refs/heads/main": "0" * 39 + "1"},
              "missing-id": {**before, "refs/heads/main": ""}}[lease]
    verdict = supervised_push(work, stall_window=60, log_dir=str(tmp_path),
                              force_with_lease=leases)
    after = {ref: _git(remote, "rev-parse", ref).stdout.strip() for ref in before}
    if lease == "current":
        assert verdict["state"] == "ok", verdict
        assert after == {ref: _git(work, "rev-parse", ref).stdout.strip() for ref in before}
        assert after != before
    else:
        assert verdict["state"] != "ok", verdict
        assert after == before


def _pushable_pair(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """A work repository with one pushed baseline commit and its bare remote.

    `origin/main` is real here, because the pre-push scan reads
    `origin/main..HEAD` exactly as `push_repo` does. Nothing leaves `tmp_path`.
    """
    remote = tmp_path / f"{name}-remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    work = _throwaway_repo(tmp_path, name)
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")
    assert _git(work, "push", "-q", "--no-verify", "origin", "main").returncode == 0
    return work, remote


def _remote_main(remote: Path) -> str:
    return _git(remote, "rev-parse", "--verify", "-q", "refs/heads/main").stdout.strip()


def test_a_plain_git_push_of_the_data_repository_runs_the_content_scan(tmp_path):
    """A-1.1: a push that never entered push-all.py still meets the content wall.

    The versioned data hook is installed as `install-git-hooks.py` installs it,
    with this checkout stamped in as the engine, and driven by a real
    `git push` to a bare remote. A credential committed and wiped is refused and
    the remote does not move; an honest commit is pushed. MEASURED 2026-10-16
    against the hook before the fix: the planted commit reached the remote,
    because the hook ran the overlay's tests and git-lfs and nothing else.
    """
    # The push word is given, so the content scan is what this test sees refuse
    # (HOS-619 put the operator's word in front of it).
    word = _claude_env(tmp_path, "push it")
    planted, planted_remote = _pushable_pair(tmp_path, "plain-planted")
    _arm_data_hook(planted)
    before = _remote_main(planted_remote)
    _commit_then_wipe(planted, "--no-verify")
    refused = _git(planted, "push", "-q", "origin", "main", env=word)
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert _remote_main(planted_remote) == before

    honest, honest_remote = _pushable_pair(tmp_path, "plain-honest")
    _arm_data_hook(honest)
    (honest / "notes.md").write_text("ZZQX ordinary content\n", encoding="utf-8")
    _git(honest, "add", "-A")
    _git(honest, "commit", "-q", "-m", "honest")
    allowed = _git(honest, "push", "-q", "origin", "main", env=word)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert _remote_main(honest_remote) == _git(honest, "rev-parse", "HEAD").stdout.strip()


def test_the_engine_hook_runs_the_content_scan_before_the_suite(tmp_path):
    """A-1.1, the engine half: the versioned engine hook hands git's ref lines
    to `push-all.py --pre-push-scan engine` first, and a refusal there stops the
    push before the suite or git-lfs runs.

    Driven by a real `git push` with the real hook text. The two scripts it
    calls are stand-ins in the throwaway repository, because the hook resolves
    them under its own checkout: the scan stand-in records what it was handed
    and refuses, the suite stand-in records that it ran. Before the fix the hook
    never called the scan, so the push reached the remote.
    """
    work, remote = _pushable_pair(tmp_path, "engine-hook")
    record = tmp_path / "scan-call.txt"
    suite = tmp_path / "suite-ran.txt"
    scripts = work / "scripts"
    scripts.mkdir()
    (scripts / "push-all.py").write_text(
        "import sys\n"
        f"open({str(record)!r}, 'w').write(' '.join(sys.argv[1:]) + '\\n' + sys.stdin.read())\n"
        "sys.exit(2)\n", encoding="utf-8")
    (scripts / "run-tests.py").write_text(
        f"open({str(suite)!r}, 'w').write('ran')\n", encoding="utf-8")
    _stand_in_operator_word(work)
    hook = Path(_git(work, "rev-parse", "--git-path", "hooks").stdout.strip())
    hook = hook if hook.is_absolute() else work / hook
    hook.mkdir(parents=True, exist_ok=True)
    (hook / "pre-push").write_text(
        (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8"), encoding="utf-8")
    (hook / "pre-push").chmod(0o755)
    before = _remote_main(remote)
    (work / "notes.md").write_text("ZZQX ordinary content\n", encoding="utf-8")
    _git(work, "add", "notes.md")
    _git(work, "commit", "-q", "-m", "next")
    head = _git(work, "rev-parse", "HEAD").stdout.strip()

    pushed = _git(work, "push", "-q", "origin", "main",
                  env=_claude_env(tmp_path, "push it"))
    assert pushed.returncode != 0, pushed.stdout + pushed.stderr
    assert _remote_main(remote) == before
    assert record.is_file(), "the engine hook never called the content scan"
    argv, _, stdin = record.read_text(encoding="utf-8").partition("\n")
    assert argv.split()[:2] == ["--pre-push-scan", "engine"]
    assert head in stdin, "the scan was not handed git's ref lines"
    assert not suite.exists(), "the suite ran although the scan refused"


def test_the_pre_push_scan_refuses_a_ref_it_did_not_scan(push_all, tmp_path):
    """The scan reads `origin/main..HEAD`, so a pushed commit that is not HEAD
    is refused, and push-all's marker excuses only the commit it names."""
    repo = _throwaway_repo(tmp_path, "other-ref")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    other = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "elsewhere").stdout.strip()
    zero = "0" * 40

    def scan(sha: str, env: dict) -> int:
        try:
            push_all.pre_push_scan("data", repo,
                                   f"refs/heads/x {sha} refs/heads/x {zero}\n", env)
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0

    assert scan(other, {}) == REFUSED
    assert scan(other, {push_all.PUSH_SCANNED_ENV: head}) == REFUSED
    assert scan(other, {push_all.PUSH_SCANNED_ENV: other}) == 0
    assert scan(head, {}) == 0


def test_public_remote_refused_unless_it_is_the_named_official_remote(tmp_path, monkeypatch):
    """A PUBLIC remote is refused unless the caller names exactly that remote; the engine's never.

    `publish` of HEADING OS Official must reach its two remotes once they are
    public, and nothing else may gain that. Driven through `remote_objection`
    over throwaway repositories under `tmp_path`; GitHub's visibility answer is
    replaced by "public" and the workspace roots by invented ones, so no network
    and no real repository is reached. Red before 2026-10-28: the "equal" case
    raised TypeError, the parameter did not exist (MEASURED 2026-10-28).
    """
    from scripts.utils import git_push

    official = "https://github.com/zzqx-org/zzqx-official.git"  # invented
    engine_url = "https://github.com/zzqx-org/zzqx-engine.git"   # invented
    engine, data = tmp_path / "engine", tmp_path / "data"
    for repo, url in ((engine, engine_url), (tmp_path / "work", official)):
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "remote", "add", "origin", url)
    data.mkdir()
    monkeypatch.setattr(git_push, "get_workspace_root", lambda: engine)
    monkeypatch.setattr(git_push, "get_data_root", lambda: data)
    monkeypatch.setattr(git_push, "_gh_visibility", lambda normalized, token=None: "public")
    monkeypatch.setattr(git_push, "_VIS_CACHE", {})
    work = tmp_path / "work"

    assert "PUBLIC" in (git_push.remote_objection(work, token="x") or "")
    assert "PUBLIC" in (git_push.remote_objection(
        work, token="x", public_ok="https://github.com/zzqx-org/zzqx-other.git") or "")
    assert git_push.remote_objection(work, token="x", public_ok=official) is None
    # `git push origin` sends to EVERY pushurl, so a second one is a second
    # destination the wall must judge. Red before 2026-11-01: only the first
    # was read, and both refusals below came back None (MEASURED 2026-11-01).
    _git(work, "config", "--add", "remote.origin.pushurl", official)
    _git(work, "config", "--add", "remote.origin.pushurl", "https://github.com/zzqx-org/zzqx-other.git")
    assert "PUBLIC" in (git_push.remote_objection(work, token="x", public_ok=official) or "")
    _git(work, "config", "--replace-all", "remote.origin.pushurl", engine_url, "zzqx-other")
    assert "ENGINE remote" in (git_push.remote_objection(work, token="x", public_ok=official) or "")
    _git(work, "config", "--unset-all", "remote.origin.pushurl")
    _git(work, "remote", "set-url", "origin", engine_url)
    assert "ENGINE remote" in (git_push.remote_objection(work, token="x", public_ok=engine_url) or "")


@pytest.mark.parametrize("late, expected", [
    # Written into the working tree after the content scan has returned and
    # before `git add -A`: committed unread until HOS-548.
    ("credential", REFUSED),
    # The same moment, ordinary content: still committed and still pushed.
    ("ordinary", 0),
    # Nothing arrives: the ordinary backup.
    ("nothing", 0),
])
def test_a_file_that_arrives_after_the_scan_is_scanned_before_it_is_pushed(
        push_all, tmp_path, monkeypatch, late, expected):
    """FAILURE A (HOS-548): `push_repo` scans, then commits whatever the tree holds by then.

    Driven through `push_repo` itself over a throwaway repository. The late
    writer is the data-config ratchet's slot, which `push_repo` calls after its
    content scan and before its commit; the push is a recorder, so nothing is
    sent. MEASURED 2026-12-08 against the code before the fix: the credential
    case returned normally, the recorder was called, and the commit holding the
    credential was named as already scanned, so the hook would have skipped it
    too. The other two cases go red if the wall starts refusing an honest
    commit, or stops naming the commit it scanned.
    """
    repo = _throwaway_repo(tmp_path, f"late-{late}")
    (repo / "notes.md").write_text("ZZQX ordinary content\n", encoding="utf-8")
    pushed: list[str | None] = []

    def arrive(_engine):
        if late == "credential":
            (repo / "late.txt").write_text(_planted_line(), encoding="utf-8")
        elif late == "ordinary":
            (repo / "late.txt").write_text("ZZQX arrived late\n", encoding="utf-8")

    def record(_repo, *, env, **_kw):
        pushed.append(env.get(push_all.PUSH_SCANNED_ENV))
        return {"state": "ok", "elapsed_s": 0}

    monkeypatch.setattr(push_all, "refresh_lific_archive", lambda _repo: None)
    monkeypatch.setattr(push_all, "data_config_paths_ratchet", arrive)
    monkeypatch.setattr(push_all, "remote_objection", lambda *_a, **_k: None)
    monkeypatch.setattr(push_all, "ahead_behind", lambda *_a, **_k: (1, 0))
    monkeypatch.setattr(push_all, "data_write_dir", lambda _name: tmp_path)
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)
    monkeypatch.setattr(push_all, "supervised_push", record)
    try:
        push_all.push_repo("DATA", repo, "ZZQX backup", True, False, {})
        status = 0
    except SystemExit as exc:
        status = int(exc.code or 0)
    assert status == expected
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    committed = _git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
    assert ("late.txt" in committed) == (late != "nothing"), (
        "the late file must be inside the commit, or no case here tests the window")
    if expected == REFUSED:
        assert pushed == [], "a commit holding an unread credential reached the push"
    else:
        assert pushed == [head], "the push must name exactly the commit it sends as scanned"


def test_a_data_root_naming_the_engine_checkout_switches_no_wall_off(
        push_all, tmp_path, monkeypatch):
    """FAILURE A (HOS-548): `HEADING_OS_DATA` naming the engine must not unwall its push.

    Three places took "data root equals engine" as the single-repository mode
    and stepped aside: `main`, the hook entry `pre_push_scan`, and the remote
    wall. Each is driven here in both directions over invented roots; the push
    and the two engine walls are recorders. MEASURED 2026-12-08 against the code
    before the fix: `main` attempted one push with the engine walls off,
    `pre_push_scan` returned 0 without running either engine wall, and
    `remote_objection` had no objection to another repository pushing to the
    engine's remote.
    """
    from scripts.utils import git_push

    engine = _throwaway_repo(tmp_path, "zzqx-engine")
    for rel in ("config/engine-allowlist.yaml", "scripts/utils/engine_guard.py"):
        (engine / rel).parent.mkdir(parents=True, exist_ok=True)
        (engine / rel).write_text("# ZZQX invented marker\n", encoding="utf-8")
    _git(engine, "add", "-A")
    assert _git(engine, "commit", "-q", "-m", "markers").returncode == 0
    elsewhere = tmp_path / "zzqx-data"
    elsewhere.mkdir()
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)

    def status_of(call) -> int:
        try:
            call()
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0

    # 1. `main`: refused before any push is attempted; honest roots still reach both.
    attempts: list[tuple[str, bool]] = []
    monkeypatch.setattr(push_all, "require_main_clone", lambda _file: None)
    monkeypatch.setattr(push_all, "gh_token", lambda: None)
    monkeypatch.setattr(push_all, "get_workspace_root", lambda: engine)
    monkeypatch.setattr(push_all, "push_repo", lambda name, *_a, **kw: attempts.append(
        (name, bool(kw.get("is_engine")))))
    monkeypatch.setattr(sys, "argv", ["push-all.py", "--dry-run", "--no-commit", "--no-notify"])
    monkeypatch.setattr(push_all, "get_data_root", lambda: engine)
    assert status_of(push_all.main) == REFUSED
    assert attempts == []
    monkeypatch.setattr(push_all, "get_data_root", lambda: elsewhere)
    assert status_of(push_all.main) == 0
    assert attempts == [("DATA", False), ("ENGINE", True)]

    # 2. The hook entry: refused, and with honest roots both engine walls run.
    walls: list[str] = []
    monkeypatch.setattr(push_all, "engine_clean_scan", lambda _repo: walls.append("routing"))
    monkeypatch.setattr(push_all, "engine_content_scan",
                        lambda *_a, **_k: walls.append("real-names"))
    head = _git(engine, "rev-parse", "HEAD").stdout.strip()
    line = f"refs/heads/main {head} refs/heads/main {'0' * 40}\n"
    monkeypatch.setattr(push_all, "get_data_root", lambda: engine)
    assert status_of(lambda: push_all.pre_push_scan("engine", engine, line, {})) == REFUSED
    assert walls == []
    monkeypatch.setattr(push_all, "get_data_root", lambda: elsewhere)
    assert status_of(lambda: push_all.pre_push_scan("engine", engine, line, {})) == 0
    assert walls == ["routing", "real-names"]

    # 3. The remote wall: another repository is judged against the engine's remote.
    engine_url = "https://example.invalid/zzqx-org/zzqx-engine.git"  # invented
    _git(engine, "remote", "add", "origin", engine_url)
    other = tmp_path / "zzqx-other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "remote", "add", "origin", engine_url)
    monkeypatch.setattr(git_push, "get_workspace_root", lambda: engine)
    monkeypatch.setattr(git_push, "get_data_root", lambda: engine)
    monkeypatch.setattr(git_push, "_gh_visibility", lambda normalized, token=None: None)
    monkeypatch.setattr(git_push, "_VIS_CACHE", {})
    assert "ENGINE remote" in (git_push.remote_objection(other) or "")
    _git(other, "remote", "set-url", "origin", "https://example.invalid/zzqx-org/zzqx-private.git")
    assert git_push.remote_objection(other) is None


def test_a_push_with_no_origin_main_scans_the_whole_history(push_all, tmp_path):
    """FAILURE A (HOS-548): with no `origin/main` the push carries every commit.

    The history pass returned an empty list for that state, so a credential
    committed and then wiped from disk left unread on a first push. MEASURED
    2026-12-08 against the code before the fix: the planted repository below was
    allowed (status 0). The honest repository goes red if the wall starts
    refusing every first push.
    """
    planted = _throwaway_repo(tmp_path, "first-push-planted")
    _git(planted, "update-ref", "-d", "refs/remotes/origin/main")
    assert _git(planted, "rev-parse", "--verify", "-q", "origin/main").returncode != 0
    _commit_then_wipe(planted)
    assert _scan(push_all, planted) == REFUSED

    honest = _throwaway_repo(tmp_path, "first-push-honest")
    _git(honest, "update-ref", "-d", "refs/remotes/origin/main")
    (honest / "notes.md").write_text("ZZQX ordinary content\n", encoding="utf-8")
    _git(honest, "add", "-A")
    assert _git(honest, "commit", "-q", "-m", "honest").returncode == 0
    assert _scan(push_all, honest) == 0


# ---------------------------------------------------------------------------
# HOS-619: the operator's word, checked where the push happens
# ---------------------------------------------------------------------------

#: The spellings the release gate cannot read with certainty, each run by bash
#: from the throwaway work repository. git runs the pre-push hook for all four.
_PUSH_SPELLINGS = (
    "git push -q origin main",
    "G=git; $G push -q origin main",
    "bash <<'ZZQX'\ngit push -q origin main\nZZQX",
    "eval 'git push -q origin main'",
)


def _stand_in_operator_word(work: Path) -> None:
    """`scripts/utils/operator_word.py` in a throwaway checkout, running the real one.

    The engine hook resolves it under the pushed checkout, like the scan.
    """
    utils = work / "scripts" / "utils"
    utils.mkdir(parents=True, exist_ok=True)
    real = ROOT / "scripts" / "utils" / "operator_word.py"
    (utils / "operator_word.py").write_text(
        f"import runpy\nrunpy.run_path({str(real)!r}, run_name='__main__')\n", encoding="utf-8")


def _commit_note(work: Path, text: str) -> str:
    (work / "notes.md").write_text(text, encoding="utf-8")
    _git(work, "add", "notes.md")
    _git(work, "commit", "-q", "-m", "note")
    return _git(work, "rev-parse", "HEAD").stdout.strip()


def _detached_push(work: Path, env: dict, tmp_path: Path) -> int:
    """A push with the session variables gone and no Claude Code ancestor.

    `setsid -f` forks and its parent exits, so the push is reparented away from
    this process tree (MEASURED 2026-12-15: to `systemd`), which is what a push
    from the operator's own terminal looks like to the hook.

    The detached shell is a session leader, so its pid is its process group.
    It writes that pid and then waits for a go file; the push starts only once
    the test has read the group back, and a `finally` kills the group and
    waits for it to be gone, so nothing outlives the test. A group that cannot
    be recorded fails the setup and the push never starts: the shell gives up
    on its own after 30 s without the go file (HOS-619 review rounds 1 and 2).
    """
    tag = uuid.uuid4()
    rc, pidfile, go = (tmp_path / f"detached-{tag}.{ext}" for ext in ("rc", "pid", "go"))
    clean = {k: v for k, v in env.items()
             if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR")}
    script = ('echo $$ > "$2"; i=0; while [ ! -e "$3" ]; do i=$((i+1)); '
              '[ "$i" -gt 600 ] && exit 99; sleep 0.05; done; '
              + _PUSH_SPELLINGS[0] + ' >/dev/null 2>&1; echo $? > "$1"')
    subprocess.run(["setsid", "-f", "sh", "-c", script, "sh", str(rc), str(pidfile), str(go)],
                   cwd=str(work), env=clean, check=True, timeout=30)
    deadline = time.monotonic() + 30
    while not pidfile.is_file() or not pidfile.read_text().strip().isdigit():
        if time.monotonic() > deadline:
            pytest.fail("setup: the detached shell's process group was not recorded; "
                        "the push was not started")
        time.sleep(0.05)
    group = int(pidfile.read_text().strip())
    try:
        go.touch()
        deadline = time.monotonic() + 120
        while not rc.is_file() or not rc.read_text().strip():
            if time.monotonic() > deadline:
                pytest.fail("the detached push did not finish in 120 s")
            time.sleep(0.1)
        return int(rc.read_text().strip())
    finally:
        _signal_group(group, signal.SIGKILL)
        deadline = time.monotonic() + 30
        while _signal_group(group, 0):
            if time.monotonic() > deadline:
                pytest.fail(f"the detached push group {group} outlived the test")
            time.sleep(0.05)


def _signal_group(group: int, sig: int) -> bool:
    """Signal a process group; False when the group no longer exists."""
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return False
    return True


def test_a_push_from_a_claude_session_needs_the_operators_word_whatever_its_spelling(tmp_path):
    """FAILURE A (HOS-619): the last wall before the wire reads the operator's word.

    Driven by real pushes to bare remotes under `tmp_path`, through the real
    data hook and the real engine hook. From a Claude Code session whose latest
    operator prompt does not ask for a push, every spelling in
    `_PUSH_SPELLINGS` is refused and the remote does not move; so is a push
    from a session whose transcript cannot be read. The same push passes with
    the word in the prompt, and outside a session. MEASURED 2026-12-15 against
    main (128c72ac) hooks: the first no-word push reached its remote, exit 0,
    because neither hook read the operator's word.
    """
    no_word = _claude_env(tmp_path, "fix the typo in the notes")
    unreadable = _claude_env(tmp_path, None)
    assert len(_PUSH_SPELLINGS) == 4
    for n, spelling in enumerate(_PUSH_SPELLINGS):
        for label, env in (("no word", no_word), ("no transcript", unreadable)):
            work, remote = _pushable_pair(tmp_path, f"word-{n}-{label.replace(' ', '-')}")
            _arm_data_hook(work)
            before = _remote_main(remote)
            _commit_note(work, f"ZZQX {n}\n")
            run = subprocess.run(["bash", "-c", spelling], cwd=str(work), env=env,
                                 capture_output=True, text=True, timeout=120)
            assert run.returncode != 0, f"{spelling!r} ({label}) was not refused"
            assert _remote_main(remote) == before, f"{spelling!r} ({label}) moved the remote"

    engine, engine_remote = _pushable_pair(tmp_path, "word-engine")
    _stand_in_operator_word(engine)
    scan = tmp_path / "engine-scan-ran.txt"
    (engine / "scripts" / "push-all.py").write_text(
        f"open({str(scan)!r}, 'w').write('ran')\n", encoding="utf-8")
    (engine / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    hook = engine / ".git" / "hooks"
    hook.mkdir(parents=True, exist_ok=True)
    (hook / "pre-push").write_text(
        (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8"), encoding="utf-8")
    (hook / "pre-push").chmod(0o755)
    before = _remote_main(engine_remote)
    head = _commit_note(engine, "ZZQX engine\n")
    assert _git(engine, "push", "-q", "origin", "main", env=no_word).returncode != 0
    assert _remote_main(engine_remote) == before and not scan.exists()
    assert _git(engine, "push", "-q", "origin", "main",
                env=_claude_env(tmp_path, "push it")).returncode == 0
    assert _remote_main(engine_remote) == head

    worded, worded_remote = _pushable_pair(tmp_path, "word-given")
    _arm_data_hook(worded)
    head = _commit_note(worded, "ZZQX worded\n")
    run = subprocess.run(["bash", "-c", _PUSH_SPELLINGS[1]], cwd=str(worded),
                         env=_claude_env(tmp_path, "запушь это"), capture_output=True,
                         text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    assert _remote_main(worded_remote) == head

    outside, outside_remote = _pushable_pair(tmp_path, "word-outside")
    _arm_data_hook(outside)
    head = _commit_note(outside, "ZZQX outside\n")
    assert _detached_push(outside, no_word, tmp_path) == 0
    assert _remote_main(outside_remote) == head


def test_an_operators_own_bang_push_is_his_word_and_nothing_else_is(tmp_path):
    """FAILURE A (HOS-619): `! <push>` typed by the operator releases that push.

    Real pushes through the real data hook to bare remotes under `tmp_path`.
    The session's typed prompt asks for nothing. Its newest entry being his
    `! .venv/bin/python scripts/push-all.py` lets the push through; a newest
    `! ls` does not, and neither does a push entry the model has acted after.
    MEASURED 2026-12-15 on this branch before the `!` reader: the bang push was
    refused like the others.
    """
    cases = (("bang push", _bang_env(tmp_path, ".venv/bin/python scripts/push-all.py"), True),
             ("bang ls", _bang_env(tmp_path, "ls"), False),
             ("model after", _bang_env(tmp_path, "git push", then_model=True), False))
    for label, env, passes in cases:
        work, remote = _pushable_pair(tmp_path, f"bang-{label.replace(' ', '-')}")
        _arm_data_hook(work)
        before = _remote_main(remote)
        head = _commit_note(work, f"ZZQX {label}\n")
        run = _git(work, "push", "-q", "origin", "main", env=env)
        if passes:
            assert run.returncode == 0, run.stdout + run.stderr
            assert _remote_main(remote) == head
        else:
            assert run.returncode != 0, f"{label} was not refused"
            assert _remote_main(remote) == before, f"{label} moved the remote"


def test_an_older_word_never_answers_for_a_newer_prompt(tmp_path):
    """FAILURE A (HOS-619 review rounds 1 and 2): the reader the gate and the hooks share.

    Through `authorise`, the call the hooks and the send scripts make. Refused:
    a newer, complete `last-prompt` ("fix the typo") whose typed record is not
    on file yet, after an older pair that asked for a push; a newest prompt
    record that cannot be read, after the same pair; and a session id with
    `CLAUDECODE` unset and no ancestor, whose transcript cannot be found.
    Still allowed: a cut `last-prompt` confirming its longer typed record.
    MEASURED 2026-12-15 on 7032a6c4: all three refusals were allowed.

    Round 2, one rule for every line after the pair: a line torn anywhere and
    a `last-prompt` that cannot be read refuse, while a complete line after
    the pair still lets it answer; and `CLAUDECODE` or the session id set to
    the empty string still marks a session. MEASURED 2026-12-15 on 8d344815:
    the torn line, the unreadable `last-prompt` and both empty variables were
    allowed.
    """
    spec = importlib.util.spec_from_file_location(
        "_operator_word_probe", ROOT / "scripts" / "utils" / "operator_word.py")
    word = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(word)
    pair = [{"type": "user", "promptSource": "typed",
             "message": {"role": "user", "content": "fix the typo and push it"}},
            {"type": "last-prompt", "lastPrompt": "fix the typo and push it"}]
    long_prompt = "x " * 120 + "and push it"
    cases = (
        ("newer complete prompt", pair + [{"type": "last-prompt", "lastPrompt": "fix the typo"}], False),
        ("torn newest prompt", pair + ['{"type": "user", "promptSource": "typ'], False),
        ("malformed newest prompt", pair + [{"type": "user", "promptSource": 5,
                                             "message": {"role": "user", "content": "x"}}], False),
        ("cut confirms its record", [{"type": "user", "promptSource": "typed",
                                      "message": {"role": "user", "content": long_prompt}},
                                     {"type": "last-prompt", "lastPrompt": long_prompt[:200] + "…"}], True),
        ("torn line after the pair", pair + ['{"type": "assistant", "mess',
                                             {"type": "assistant", "message": {}}], False),
        ("unreadable last-prompt", pair + [{"type": "last-prompt", "lastPrompt": 7}], False),
        ("complete line after the pair", pair + [{"type": "assistant", "message": {}}], True),
    )
    for label, records, allowed in cases:
        env = _claude_env(tmp_path, "unused")
        transcript = next(Path(env["CLAUDE_CONFIG_DIR"]).glob("projects/*/*.jsonl"))
        transcript.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n"
                                      for r in records), encoding="utf-8")
        ok, why = word.authorise("push", env=env, ancestor=None)
        assert ok is allowed, f"{label}: {why}"
    stray = {"CLAUDE_CODE_SESSION_ID": str(uuid.uuid4()),
             "CLAUDE_CONFIG_DIR": str(tmp_path / "no-such-home")}
    ok, why = word.authorise("push", env=stray, ancestor=None)
    assert ok is False, why
    for empty in ({"CLAUDECODE": ""}, {"CLAUDE_CODE_SESSION_ID": ""}):
        ok, why = word.authorise("push", env=empty, ancestor=None)
        assert ok is False, f"{empty}: {why}"


def test_send_email_from_a_claude_session_needs_the_operators_word(tmp_path):
    """FAILURE A (HOS-619): the send paths refuse a send nobody asked for.

    `send-email.py` checks the word before it reads its input or connects, and
    exits 4 when refused. With the word it goes on to the next check, the
    guard that refuses any send from inside a test (exit 3), so no message can
    leave in either half. MEASURED 2026-12-15 against main (128c72ac): the
    no-word run exited 3 at the test guard, with no check of the word first.

    `gmail-send.py send` exits 4 without the word before its `.env`, its
    selector check or any Gmail call; with the word, and with no selector, it
    reaches the selector check (exit 2), which is still before authentication.
    MEASURED 2026-12-15 before the check: the no-word run exited 2.
    """
    gmail = [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "gmail-send.py"), "send"]
    for extra in ((), ("--draft-id", "r-zzqx-probe")):
        refused = subprocess.run([*gmail, *extra], env=_claude_env(tmp_path, "fix the typo"),
                                 cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        assert refused.returncode == 4, refused.stdout + refused.stderr
    worded = subprocess.run(gmail, env=_claude_env(tmp_path, "send it"), cwd=str(ROOT),
                            capture_output=True, text=True, timeout=120)
    assert worded.returncode == 2, worded.stdout + worded.stderr
    argv = [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "send-email.py"),
            "--to", "probe@example.invalid", "--subject", "ZZQX", "--body", "ZZQX"]
    refused = subprocess.run(argv, env=_claude_env(tmp_path, "fix the typo"), cwd=str(ROOT),
                             capture_output=True, text=True, timeout=120)
    assert refused.returncode == 4, refused.stdout + refused.stderr
    worded = subprocess.run(argv, env=_claude_env(tmp_path, "send it"), cwd=str(ROOT),
                            capture_output=True, text=True, timeout=120)
    assert worded.returncode == 3, worded.stdout + worded.stderr


def test_a_tag_is_pushed_only_when_its_commit_is_on_main_and_its_message_is_clean(
        push_all, tmp_path, monkeypatch, capsys):
    """FAILURE A (HOS-624): a tag push is judged by its commit and its own bytes.

    A tag sends no new commit when the commit it names is already on the
    remote's main, so it is accepted then, and an annotated tag's message, the
    only new content it carries, meets the same walls. Driven by real
    `git push` through the versioned data hook to a scratch bare remote, and
    by the engine entry for the real-entity wall. MEASURED 2026-12-15 against
    main (93966f18): all three accept rows were refused, "the pre-push content
    scan covers the checked-out branch only".
    """
    word = _claude_env(tmp_path, "push it")
    work, remote = _pushable_pair(tmp_path, "tags")
    _arm_data_hook(work)

    def send(*refs: str) -> subprocess.CompletedProcess:
        return _git(work, "push", "-q", "origin", *refs, env=word)

    def on_remote(ref: str) -> bool:
        return _git(remote, "rev-parse", "-q", "--verify", ref).returncode == 0

    _git(work, "tag", "-a", "v1.0.0", "-m", "ZZQX release one")
    _git(work, "tag", "v1.0.1")
    _git(work, "tag", "-a", "v2.0.0", "-m", "ZZQX release two")
    _git(work, "tag", "-a", "v3.0.0", "-m", "ZZQX release three")
    for refs in (("v1.0.0",), ("v1.0.1",), ("v2.0.0", "v3.0.0")):
        sent = send(*refs)
        assert sent.returncode == 0, sent.stdout + sent.stderr
        assert all(on_remote(f"refs/tags/{r}") for r in refs), refs

    _git(work, "tag", "-a", "v9.0.1", "-m", _planted_line())
    _git(work, "tag", "-a", "v9.0.2", "v1.0.0", "-m", "ZZQX tag of a tag")
    (work / "notes.md").write_text("ZZQX not on the remote\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "ahead of the remote")
    _git(work, "tag", "v9.0.3")
    _git(work, "tag", "zzqx-name", "HEAD~1")
    _git(work, "branch", "side", "HEAD~1")
    # A replace ref must not let the check read other bytes than the wire carries.
    _git(work, "tag", "-a", "v9.0.4", "HEAD~1", "-m", _planted_line())
    _git(work, "replace", _git(work, "rev-parse", "v9.0.4").stdout.strip(),
         _git(work, "rev-parse", "v1.0.0").stdout.strip())
    # A hand-built tag object with a repeated header is refused, not interpreted.
    base = _git(work, "rev-parse", "HEAD~1").stdout.strip()
    body = (f"object {base}\ntype commit\ntag v9.0.5\ntagger ZZQX <probe@example.invalid> 0 +0000\n"
            f"object {base}\ntype commit\n\nZZQX repeated header\n")
    twice = subprocess.run(["git", "hash-object", "-t", "tag", "-w", "--literally", "--stdin"],
                           cwd=str(work), input=body, capture_output=True, text=True,
                           env=git_child_env()).stdout.strip()
    _git(work, "update-ref", "refs/tags/v9.0.5", twice)
    for refs in (("v9.0.3",), ("v9.0.1",), ("v9.0.2",), ("side",), ("v9.0.4",), ("v9.0.5",),
                 ("v9.0.3:refs/heads/mixed",), ("main:refs/tags/mixed",), ("zzqx-name",),
                 ("v1.0.0:refs/tags/v8.0.0",)):
        refused = send(*refs)
        assert refused.returncode != 0, (refs, refused.stdout + refused.stderr)
        assert not any(on_remote(r) for r in (f"refs/tags/{refs[0]}", "refs/heads/side",
                                              "refs/heads/mixed", "refs/tags/mixed",
                                              "refs/tags/v8.0.0"))

    # The engine's real-entity wall reads the message too, in both directions.
    elsewhere = tmp_path / "zzqx-data"
    elsewhere.mkdir()
    monkeypatch.setattr(push_all, "get_data_root", lambda: elsewhere)
    monkeypatch.setattr(push_all, "log_denial", lambda **_: None)

    class _Denylist:
        degraded, tokens = False, {"zzqx-realname": "people"}

        @staticmethod
        def scan_text(text):
            return [(1, "zzqx-realname", "people")] if "zzqx-realname" in text else []

    monkeypatch.setattr(push_all, "build_denylist", lambda _root: _Denylist())
    _git(work, "tag", "-a", "v9.0.6", "HEAD~1", "-m", "ZZQX for zzqx-realname")

    def engine_scan(tag: str, remote_name: str = "origin") -> int:
        sha = _git(work, "rev-parse", f"refs/tags/{tag}").stdout.strip()
        line = f"refs/tags/{tag} {sha} refs/tags/{tag} {'0' * 40}\n"
        try:
            push_all.pre_push_scan("engine", work, line, {}, remote=remote_name)
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0

    assert engine_scan("v1.0.0") == 0
    assert engine_scan("v9.0.6") == REFUSED
    assert engine_scan("v1.0.0", remote_name="") == REFUSED
    # A remote given as a URL is never printed, as it can carry a token.
    capsys.readouterr()
    assert engine_scan("v1.0.0", remote_name="https://zzqx-token@example.invalid/r") == REFUSED
    assert "zzqx-token" not in "".join(capsys.readouterr())
    # A denylist that cannot be built refuses a tag rather than passing it unread.
    monkeypatch.setattr(_Denylist, "degraded", True)
    assert engine_scan("v1.0.0") == REFUSED
    monkeypatch.setattr(_Denylist, "degraded", False)
    # A graft that makes an unscanned commit look like an ancestor of main refuses.
    orphan = _git(work, "commit-tree", "HEAD^{tree}", "-m", "ZZQX unscanned").stdout.strip()
    _git(work, "tag", "v9.0.7", orphan)
    grafts = work / ".git" / "info" / "grafts"
    grafts.parent.mkdir(exist_ok=True)
    grafts.write_text(_git(work, "rev-parse", "origin/main").stdout.strip() + f" {orphan}\n")
    assert engine_scan("v9.0.7") == REFUSED
    grafts.unlink()
    # A missing tracking ref refuses, even with another ref of that spelling.
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")
    assert engine_scan("v1.0.0") == REFUSED
    _git(work, "tag", "refs/remotes/origin/main", "HEAD")
    assert engine_scan("v1.0.0") == REFUSED
