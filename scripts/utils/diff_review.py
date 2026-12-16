"""diff_review - one reviewer pass over a git diff, shared by two CLIs.

`scripts/review-eval.py` scores reviewer configurations against the defect set
harvested from Fix-Note commits; `scripts/review-branch.py` reviews a yard
branch before HELM merges it. Both send the same prompt through the same seam,
so a configuration that scores well in the eval is the one the branch review
runs, not a sibling of it.

The review rules live in one file, the `## Review rules` section of `REVIEW.md`
at the engine root, and travel IN the prompt: `review_rules()` reads them, and a
rules configuration with no such file or section raises `ReviewRulesMissing`
rather than reviewing without them. The same file is review instruction for
Claude Code's local `/code-review`, which follows the root `REVIEW.md` since
v2.1.333, read from the `origin` remote's default branch as of the last fetch
(code.claude.com/docs/en/code-review-local, read 2026-12-11; the finding of
2026-10-12 that no local session read it predates that release).

A Claude model is called directly, through Claude Code itself (`claude -p`,
the operator's subscription); every other model through
`scripts/utils/proxy_transport.call_model` and CLIProxyAPI (M045.1). Operator
instruction 2026-10-31: Anthropic models are always called directly, and every
other model always goes through the CLI proxy. Which models a
configuration may name is the named trust list (M009.1, `is_trusted`), and
anything else is refused before a byte leaves the machine.

The diff the model sees carries the NEW-side line number of every line, so a
finding's `line` is read off the page rather than computed from hunk headers,
which is where a reviewer's line numbers usually go wrong.

A finding's `class` comes from one fixed list, the `## Defect classes` section of
the same `REVIEW.md` (HOS-592), one line per class in the form
``- `name`: meaning``; `defect_classes()` reads it. With the list, the reviewer
is asked for a `class` from it and for its own words in an optional `detail`;
`_clean` keeps a listed class and the reviewer's `detail` (empty when it gave
none), and turns a class outside the list into `other`, with `detail` the
original class text followed by ` | ` and the reviewer's `detail` when it gave
one. Without the list (the section missing or holding no valid line), the
reviewer is asked for free text as before, `_clean` keeps that text in `class`
unchanged with `detail` empty, and one line on stderr, once per process, says
the section is missing. A missing list never stops a review.

Eyes and the prover (HOS-590). A configuration with `eyes` reads more than the
prompt: `branch_copy` makes a throwaway, read-only git copy of the change in
the runtime scratch store (only the object store and refs of the
reviewed repository are read), and `call_eyes` runs `claude -p` in it under
`--restricted` and `dontAsk`, with read-only tools only (Read, Grep, Glob; the
built-in /code-review also git commands that only read), no MCP server, no hook
and none of the parent's Claude or Anthropic variables. A model the child
reports having used outside the trust list fails the call (M009.1). A `+verify`
configuration puts each blocking finding of its own review to the prover,
which proves or refutes it from the copy (`prove_findings`); its verdict is
an annotation for the eval and the reader and never removes or clears a
finding (review round 3).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from scripts.utils.branch_review_store import BLOCKING, MAX_SPAN, blocks, git_env  # noqa: E402,F401  re-exported for callers
from scripts.utils import remote_models  # noqa: E402
from scripts.utils.remote_models import ModelUnavailable, UntrustedModel  # noqa: E402,F401  re-exported for callers

# ============================================================
# Configuration
# ============================================================

# Every configuration names a ROLE of the remote models file (registry name
# `remote-models`, HOS-609), never a model id; which ids may receive the diff is
# `remote_models.assert_trusted` (M009.1), the one trust check, which replaced
# the TRUSTED_EXACT and TRUSTED_PREFIXES lists of this file in HOS-609 yard 2.
# A role is resolved ONCE per run (`role_model`, HOS-604 deferral A9): every
# hunter, verifier and record of one review or eval run uses the same id.
_RUN_MODELS: dict[str, str] = {}
_RUN_LOCK = threading.Lock()


def begin_run() -> None:
    """Start a review or eval run: forget the ids an earlier run of this
    process resolved, so each run makes its own once-per-run choice (review
    round 1, 1:14). Called at the entry of review-branch.py and of
    review-eval.py's run."""
    with _RUN_LOCK:
        _RUN_MODELS.clear()


def role_model(role: str) -> str:
    """The id `role` resolves to, the same for the rest of this run (A9).
    Raises ModelUnavailable (UntrustedModel on a refused id); a failure is not
    kept, so the next read asks the file again."""
    with _RUN_LOCK:
        if role not in _RUN_MODELS:
            _RUN_MODELS[role] = remote_models.model(role)
        return _RUN_MODELS[role]


def _is_claude(model: str) -> bool:
    fam = remote_models.family_of(model)
    return fam is not None and fam.name == "claude"


SEVERITIES = ("bug", "security", "nit")
NIT_CAP = 3

# Files a code review has nothing to say about; skipped in every diff.
SKIP_SUFFIXES = (".lock", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".ico", ".woff", ".woff2")
#: Review round 9 (I4): the one test of a skipped name, ASCII case folding only. `str.lower()` folds
#: U+212A KELVIN SIGN to "k", so `x.loc<U+212A>` was skipped as a lock file and never shown.
SKIP_RE = re.compile("(?:" + "|".join(re.escape(s) for s in SKIP_SUFFIXES) + r")\Z", re.A | re.I)

# The review rules live in REVIEW.md at the engine root, under "## Review rules".
REVIEW_FILE = Path(__file__).resolve().parents[2] / "REVIEW.md"
_SECTION_CACHE: dict[str, str] = {}
OTHER_CLASS = "other"
_CLASS_LINE = re.compile(r"^- `([a-z0-9]+(?:-[a-z0-9]+)*)`: \S.*$")
_missing_classes_said = False


class ReviewRulesMissing(Exception):
    """REVIEW.md, or its "## Review rules" section, is absent or empty.

    Deliberately not a RuntimeError: `review()` turns a RuntimeError from the
    transport into a recorded error, and a review run without its rules must
    stop instead.
    """


def review_section(name: str, path: Path | None = None) -> str | None:
    """The `## <name>` section of REVIEW.md, verbatim, or None when the file or the section is missing or empty.

    The lines after the line that is exactly `## <name>`, up to the next line
    starting `## ` or the end of the file, stripped of leading and trailing
    newlines. A successful read of `REVIEW_FILE` (`path` None) is cached for
    the process, keyed on the section name; a failure is not, and an explicit
    `path` is always read afresh.
    """
    if path is None and name in _SECTION_CACHE:
        return _SECTION_CACHE[name]
    target = path or REVIEW_FILE
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        # HOS-598 (F10): an unreadable REVIEW.md is not "missing"; it stops the
        # review as ReviewRulesMissing, which every caller turns into "the review
        # did not happen", never a traceback from inside the review.
        raise ReviewRulesMissing(f"{target} cannot be read: {type(e).__name__}: {e}") from e
    header = f"## {name}"
    if header not in lines:
        return None
    body: list[str] = []
    for line in lines[lines.index(header) + 1:]:
        if line.startswith("## "):
            break
        body.append(line)
    text = "\n".join(body).strip("\n")
    if not text.strip():
        return None
    if path is None:
        _SECTION_CACHE[name] = text
    return text


def review_rules(path: Path | None = None) -> str:
    """The "## Review rules" section of REVIEW.md, verbatim; raises ReviewRulesMissing when absent or empty."""
    text = review_section("Review rules", path)
    if text is None:
        raise ReviewRulesMissing(f"no review rules: {path or REVIEW_FILE} has no non-empty '## Review rules' section")
    return text


def defect_classes(path: Path | None = None) -> list[str] | None:
    """The class names of the "## Defect classes" section, in file order; None when it is missing or has no valid line."""
    text = review_section("Defect classes", path)
    if text is None:
        return None
    names = [m.group(1) for m in (_CLASS_LINE.match(ln) for ln in text.splitlines()) if m]
    return names or None


def _say_classes_missing() -> None:
    """One stderr line per process: the class list is missing, classes stay free text."""
    global _missing_classes_said
    if not _missing_classes_said:
        _missing_classes_said = True
        print(f"diff_review: {REVIEW_FILE.name} has no '## Defect classes' list; "
              f"finding classes stay free text.", file=sys.stderr)

PLAIN = """Review this change for bugs."""

OUTPUT = """Answer with ONE JSON object and nothing else:
{"count": <number of bug and security findings>,
 "summary": "<one sentence; starts with the count; says plainly when nothing needs fixing>",
 "findings": [{"file": "<path as in the diff>", "line": <new-file line>, "end_line": <new-file line>,
               "severity": "bug|security|nit", "class": "<defect class>",
               "pre_existing": false, "title": "<one line>", "failure": "<input or state -> wrong outcome>"}]}"""

OUTPUT_CLASSED = """Answer with ONE JSON object and nothing else:
{"count": <number of bug and security findings>,
 "summary": "<one sentence; starts with the count; says plainly when nothing needs fixing>",
 "findings": [{"file": "<path as in the diff>", "line": <new-file line>, "end_line": <new-file line>,
               "severity": "bug|security|nit", "class": "<exactly one of: CLASSES>",
               "detail": "<optional: the defect class in your own words>",
               "pre_existing": false, "title": "<one line>", "failure": "<input or state -> wrong outcome>"}]}"""


def output_instruction() -> str:
    """The answer format: `class` from the defect-class list when REVIEW.md has one, free text when not."""
    names = defect_classes()
    if names is None:
        _say_classes_missing()
        return OUTPUT
    listed = names if OTHER_CLASS in names else [*names, OTHER_CLASS]
    return OUTPUT_CLASSED.replace("CLASSES", ", ".join(listed))


@dataclass(frozen=True)
class Config:
    """One reviewer configuration: a model and a prompt shape, or a panel.

    A panel (`hunters` set) runs each hunter configuration on the same diff in
    parallel, merges what they found, and keeps a bug or security finding only
    when at least `quorum` of the `verifiers` judge it real (the vote of
    Anthropic's Code Review, claude.dev blog 2026-10-15). Its `model` is only a
    label; `models` lists what it actually calls.

    `model_id` is the declared ROLE of the remote models file ("panel" for a
    panel); `model` is the id called, resolved by `role_model` when `model` is
    READ, never at import (HOS-604), and once per run (A9), so importing this
    module makes no network call.
    """

    name: str
    model_id: str
    rules: bool = True
    max_tokens: int = 16384
    timeout: float = 600.0
    hunters: tuple[str, ...] = ()
    verifiers: tuple[str, ...] = ()
    quorum: int = 0
    # HOS-590. `eyes`: "" reads only the prompt; EYES_READ also reads the branch
    # tree, read-only, from a throwaway copy; EYES_CODE_REVIEW runs Claude Code's
    # built-in /code-review in a throwaway git copy. Both need a Claude role.
    eyes: str = ""
    # The `claude -p` effort; "" is CLAUDE_EFFORT. A proxy model has none.
    effort: str = ""
    # The configuration (in CONFIGS, eyes EYES_READ) that proves or refutes each
    # blocking finding from the code (`prove_findings`); "" keeps every finding.
    verify: str = ""

    @property
    def model(self) -> str:
        # A panel's model_id is the label "panel", never a role (round 1, 1:13).
        if self.hunters:
            return self.model_id
        return role_model(self.model_id)

    @property
    def needs_tree(self) -> bool:
        """True when a review by this configuration reads a copy of the branch tree (HOS-590)."""
        return bool(self.eyes or self.verify)

    @property
    def sends_rules(self) -> bool:
        """True when every hunting call of this configuration carries the review rules: a single one by its
        own `rules`, a panel only when every hunter does (review round 8, N26: panel-vote's sonnet-plain
        hunter does not). A verifier's prompt is the candidate vote, never the hunting prompt."""
        if not self.hunters:
            return self.rules
        return all(CONFIGS[n].sends_rules for n in self.hunters)

    @property
    def models(self) -> list[str]:
        if not self.hunters:
            own = [self.model]
            return own + ([m for m in CONFIGS[self.verify].models if m not in own] if self.verify else [])
        return [CONFIGS[n].model for n in (*self.hunters, *self.verifiers)]


EYES_READ = "read"
EYES_CODE_REVIEW = "code-review"
#: The suffix of a configuration that runs its own review, then the per-finding prover (HOS-590).
VERIFY_SUFFIX = "+verify"
#: The configuration that proves or refutes each blocking finding of a `+verify` configuration.
PROVER = "opus-eyes"

# The configurations the eval compares. Add one here; the eval and the branch
# review both read this table.
_SINGLE = (
    Config("sonnet-rules", "review-sonnet"),
    Config("sonnet-plain", "review-sonnet", rules=False),
    Config("opus-rules", "review-opus"),
    Config("astra-rules", "review-astra"),
    Config("k3-rules", "review-k3", max_tokens=32768, timeout=900.0),
    # HOS-590: Opus that reads the branch tree, read-only, at high effort.
    Config("opus-eyes", "review-opus", eyes=EYES_READ, effort="high", timeout=1800.0),
    # HOS-590: Claude Code's built-in /code-review at its high level, in a throwaway git copy of the
    # change. It is given no review rules in the prompt; it reads REVIEW.md itself where it finds one.
    Config("code-review-high", "review-opus", rules=False, eyes=EYES_CODE_REVIEW, effort="high", timeout=2400.0),
)
CONFIGS = {
    c.name: c
    for c in (
        *_SINGLE,
        # HOS-590: each single configuration followed by the prover, selected by name
        # (`--config astra-rules+verify`), so no default changes until the eval says so. None for
        # Sonnet, which reviews nothing (HOS-590 #4476).
        *(Config(c.name + VERIFY_SUFFIX, c.model_id, rules=c.rules, max_tokens=c.max_tokens, timeout=c.timeout,
                 eyes=c.eyes, effort=c.effort, verify=PROVER) for c in _SINGLE if c.model_id != "review-sonnet"),
        # The three single configurations that located the most defects on
        # 2026-10-18 hunt; three different models vote, two of three keep. HOS-590: the
        # sonnet-plain hunter is k3-rules now (the operator, 2026-12-11, HOS-590 #4476: Sonnet reviews nothing).
        Config("panel-vote", "panel", hunters=("astra-rules", "opus-rules", "k3-rules"),
               verifiers=("astra-rules", "opus-rules", "k3-rules"), quorum=2),
        # The same vote on the two non-Claude models of the trust list: what still
        # runs when the proxy's Claude provider is down; both must agree.
        Config("panel-astra-k3", "panel", hunters=("astra-rules", "k3-rules"),
               verifiers=("astra-rules", "k3-rules"), quorum=2),
    )
}


def _route(model: str) -> str:
    """How `call` sends `model`: a Claude id through `claude -p` (anthropic),
    every other id through the proxy."""
    return "anthropic" if _is_claude(model) else "proxy"


def refusal(model: str) -> str | None:
    """Why `model` may not be called, or None: `remote_models.assert_trusted`
    on the route `call` would use, so an id outside the named trust list, or
    one the proxy lists under a foreign owner, is refused here before a byte is
    sent (HOS-604 review round 3, A6; HOS-609)."""
    try:
        remote_models.assert_trusted(model, route=_route(model))
    except UntrustedModel as e:
        return e.reason
    return None


def is_trusted(model: str) -> bool:
    return refusal(model) is None


# The parent session's own variables would point the child at this checkout.
CHILD_ENV_DROP = ("CLAUDE_PROJECT_DIR", "WORKSPACE_ROOT", "HEADING_OS_YARD")
# `claude -p` thinks at length by default; the proxy calls the configurations were
# scored with did not. MEASURED 2026-10-31, opus-rules on the d7d6b812 review
# prompt (75,024 diff chars): default effort timed out at 600 s, medium took
# 1,009 s and 129,046 output tokens for a 188-char answer, low took 19 s and
# 1,397 tokens with a well-formed answer.
CLAUDE_EFFORT = "low"


def call(model: str, prompt: str, *, max_tokens: int, timeout: float) -> str:
    """The answer text; a Claude model through `claude -p`, any other through the proxy.

    Raises RuntimeError on any failure, as `proxy_transport.call_model` does. The
    `claude -p` child runs in an empty directory with project settings only, no
    tools, no MCP servers and no hooks, so it answers one prompt and reads nothing. It has
    no temperature setting; `max_tokens` is the proxy's alone.
    """
    # HOS-615 (HOS-608 index 4): a ValueError is a RuntimeError too, as promised above. A stored title holding a
    # lone surrogate makes the prompt unencodable (UnicodeEncodeError, writing the child's stdin or in the proxy
    # client), and the callers catch only RuntimeError, so it escaped as a traceback and exit 1.
    if not _is_claude(model):
        from scripts.utils.proxy_transport import call_model

        try:
            return call_model(model, prompt, temperature=0.0, max_tokens=max_tokens, timeout=timeout)
        except ValueError as e:
            raise RuntimeError(f"{model}: {type(e).__name__}: {e}") from e
    from scripts.utils.data_path import data_write_dir

    from scripts.utils.claude_child import claude_child_env

    # `--setting-sources project` keeps user settings, and the no-telemetry
    # switches in them, away from the child: the helper sets them (HOS-410).
    env = claude_child_env(drop=CHILD_ENV_DROP)
    argv = ["claude", "-p", "--model", model, "--output-format", "json", "--max-turns", "1",
            "--tools", "", "--strict-mcp-config", "--setting-sources", "project", "--effort", CLAUDE_EFFORT,
            "--settings", json.dumps({"disableAllHooks": True})]
    # HOS-615 review round 1 (1:3): the child's scratch directory is made, and removed, inside the handler, so
    # an OSError there (a directory that cannot be created or cleaned up) is a RuntimeError as well.
    try:
        with tempfile.TemporaryDirectory(prefix="diff-review-", dir=data_write_dir("runtime:scratch/tmp")) as d:
            r = subprocess.run(argv, input=prompt, cwd=d, capture_output=True, text=True,
                               timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        raise RuntimeError(f"claude -p {model}: {type(e).__name__}: {e}") from e
    try:
        obj = json.loads(r.stdout)
    except json.JSONDecodeError:
        obj = {}
    except ValueError as e:
        # HOS-617 (#5430, 2:1): a JSON integer longer than Python converts (4,301 digits and up) raises a
        # plain ValueError, not JSONDecodeError, and escaped as a traceback; it is no answer either.
        raise RuntimeError(f"claude -p {model} answered JSON this cannot read ({e}), exit {r.returncode}") from e
    # HOS-615 review round 1 (1:4): valid JSON that is not an object (null, a list, a number) is no answer,
    # named by its type, and so is a `result` that is not text; every exit here is a str or a RuntimeError.
    if not isinstance(obj, dict):
        raise RuntimeError(f"claude -p {model} answered JSON that is not an object ({type(obj).__name__}, "
                           f"exit {r.returncode}): {(r.stdout + r.stderr)[-300:]}")
    if r.returncode != 0 or obj.get("is_error") or not isinstance(obj.get("result"), str) or not obj["result"]:
        raise RuntimeError(f"claude -p {model} returned no answer (exit {r.returncode}): "
                           f"{(r.stdout + r.stderr)[-300:]}")
    return obj["result"]


# ============================================================
# Eyes: a throwaway copy of the branch, read by a read-only child (HOS-590)
# ============================================================

class Tree(NamedTuple):
    """What a configuration with eyes reads: the change `base`..`head` of the git repository `repo`."""

    repo: Path
    base: str
    head: str


#: Variables a child with eyes never inherits: the parent session's own (its messaging socket and token,
#: its session id) and anything that could route a Claude Code child to another model or endpoint, so
#: the only model ids it calls are its `--model` and Claude Code's own Claude defaults (M009.1).
_EYES_ENV_PREFIXES = ("CLAUDE", "ANTHROPIC_")
_EYES_ENV_KEEP = ("CLAUDE_CONFIG_DIR",)
#: The read-only tools of a child that reads the copy.
READ_TOOLS = "Read,Grep,Glob"
#: The built-in /code-review's tools: the read-only file tools, its own subagents, and Bash limited by
#: `CODE_REVIEW_ALLOWED` under `dontAsk`, which denies every command no rule allows.
#: No `Skill`: a user-level skill can grant Bash through its `allowed-tools`, so a branch that adds the
#: file such a grant names could have it run (HOS-590 security review, 2026-12-14). The typed
#: `/code-review` is expanded by Claude Code itself and needs no Skill tool.
CODE_REVIEW_TOOLS = "Read,Grep,Glob,Bash,Agent"
CODE_REVIEW_ALLOWED = ("Bash(git diff:*)", "Bash(git status:*)", "Bash(git log:*)", "Bash(git show:*)",
                       "Bash(git ls-files:*)", "Bash(git blame:*)", "Bash(git rev-parse:*)")
#: `--output=<file>` makes git diff, log and show write a file; denied wherever it stands. MEASURED
#: 2026-12-14 on claude 2.1.345 under `dontAsk`: `git diff --stat` ran, `git diff --output=/dev/null` and
#: `git diff HEAD --output=/dev/null` were both denied.
CODE_REVIEW_DENIED = ("Bash(git *--output*)",)
EYES_MAX_TURNS = 80


#: Variables that point git at another repository, index or object store; inherited, they would make a
#: git call in the copy read or write the parent's repository instead (HOS-590 security review, 2026-12-14).
_GIT_REPO_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE")


def _copy_git_env(ceiling: Path) -> dict[str, str]:
    """git's environment inside a copy: no user or system config (no hook path, alias, signing or
    external diff), none of `_GIT_REPO_VARS`, and never a discovery past `ceiling`, so no git call
    finds a checkout above it."""
    env = {k: v for k, v in git_env().items() if k not in _GIT_REPO_VARS}
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(ceiling),
                "GIT_AUTHOR_NAME": "review", "GIT_AUTHOR_EMAIL": "review@invalid",
                "GIT_COMMITTER_NAME": "review", "GIT_COMMITTER_EMAIL": "review@invalid"})
    return env


def _checkout_head(work: Path, env: dict[str, str], head: str, index: Path) -> None:
    """The tree of commit `head` (an object the copy borrows) written into `work`, every path `_kept`
    allows, by `read-tree` into a separate index and `checkout-index` from it.

    Not `git archive`, which drops what export-ignore names and rewrites what export-subst marks
    (review round 1, finding 1:1). `read-tree` refuses a `.git` path; the copy's `core.symlinks`
    is false, so a tracked link, absolute or not, is a plain file holding its target and never a
    link out of the copy (finding 1:2).
    """
    own = {**env, "GIT_INDEX_FILE": str(index)}
    _copy_git(work, own, "read-tree", head)
    names = [n for n in _copy_git(work, own, "ls-files", "-z").split("\0") if n and _kept(n)]
    if names:
        _copy_git(work, own, "checkout-index", "-z", "--stdin", stdin="\0".join(names) + "\0")
    index.unlink()


_LINK_MODE = "120000"


def _type_changes(raw: str) -> list[str]:
    """The paths of `git diff --raw --no-renames -z` output whose status is T or whose mode on either
    side is a symbolic link's (round 2, finding 2:5)."""
    words = raw.split("\0")
    out = []
    for i in range(0, len(words) - 1, 2):
        head = words[i].lstrip(":").split()
        if len(head) < 5:
            continue
        if head[4].startswith("T") or _LINK_MODE in (head[0], head[1]):
            out.append(words[i + 1])
    return out


def _name_status(text: str) -> set[tuple[str, str]]:
    """The (status, path) pairs of `git diff --name-status --no-renames -z` output."""
    words = text.split("\0")
    return {(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2) if words[i]}


#: Left out of the copy (HOS-590 security review, 2026-12-14). A project skill, agent or command can grant
#: Bash through its `allowed-tools`, and the branch under review writes them, so a reviewed branch could
#: hand the child a shell; a `.git` entry in the tree would replace the copy's own git config.
_COPY_SKIPPED = ((".claude", "skills"), (".claude", "agents"), (".claude", "commands"))


def _kept(name: str) -> bool:
    parts = tuple(p.casefold() for p in Path(name).parts)
    if ".git" in parts:
        return False
    return not any(parts[: len(skip)] == skip for skip in _COPY_SKIPPED)


def _copy_git(work: Path, env: dict[str, str], *args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(["git", "-C", str(work), *args], capture_output=True, text=True, env=env, timeout=300,
                          input=stdin)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} in the review copy exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _read_only(root: Path) -> None:
    """Every file and directory under `root` made read-only, so nothing a child runs can write into the copy."""
    for p in sorted(root.rglob("*"), key=lambda q: len(q.parts), reverse=True):
        if not p.is_symlink():
            p.chmod(p.stat().st_mode & ~0o222)
    root.chmod(root.stat().st_mode & ~0o222)


def _writable(root: Path) -> None:
    """Undo `_read_only`, so the copy can be removed."""
    root.chmod(root.stat().st_mode | 0o700)
    for p in root.rglob("*"):
        if not p.is_symlink():
            p.chmod(p.stat().st_mode | (0o700 if p.is_dir() else 0o600))


@contextlib.contextmanager
def branch_copy(tree: Tree):
    """A throwaway, read-only copy of the change, removed on exit; yields the directory a child runs in.

    A fresh repository whose one commit is the tree at `tree.base`, with the
    tree at `tree.head` as its uncommitted working tree and every new file
    marked intent-to-add, so `git diff` shows exactly `base`..`head` (what the
    built-in /code-review reviews) and the files are the head's (what a
    reader with eyes reads). Its own `.git` also ends git's search for a
    repository there, so no child sees a checkout above it. Every git call that writes runs
    in the copy alone; `tree.repo` is only read (rev-parse, diff, its objects). The copy is
    in the runtime scratch store, the place `call` already runs its child,
    outside every engine checkout. Raises RuntimeError or OSError when it
    cannot be built.
    """
    from scripts.utils.data_path import data_write_dir

    root = Path(tempfile.mkdtemp(prefix="diff-review-tree-", dir=data_write_dir("runtime:scratch/tmp")))
    work = root / "tree"
    try:
        work.mkdir()
        env = _copy_git_env(root)
        base = git(tree.repo, "rev-parse", "--verify", f"{tree.base}^{{commit}}").strip()
        head = git(tree.repo, "rev-parse", "--verify", f"{tree.head}^{{commit}}").strip()
        # Review round 2, finding 2:5, a named limit: a change that alters a path's type, or touches a
        # symbolic link on either side, is not copied (the copy holds every link as a plain file, so
        # its diff would not be the branch's); the configurations with eyes report a setup error instead.
        odd = _type_changes(git(tree.repo, "diff", "--raw", "--no-renames", "-z", base, head))
        if odd:
            raise RuntimeError(f"setup: {base[:12]}..{head[:12]} changes a path's type or a symbolic link, which "
                               f"the review copy does not model: {odd[:5]}")
        objects = Path(git(tree.repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()) / "objects"
        _copy_git(work, env, "init", "-q", "-b", "main")
        _copy_git(work, env, "config", "core.symlinks", "false")
        # The copy borrows `tree.repo`'s objects read-only (git never writes to an alternate), so its one
        # commit, the base tree with no parent, costs no object copy and no file of the base on disk.
        (work / ".git" / "objects" / "info" / "alternates").write_text(f"{objects}\n")
        _copy_git(work, env, "read-tree", base)
        commit = _copy_git(work, env, "commit-tree", f"{base}^{{tree}}", "-m", f"base {base[:12]}").strip()
        _copy_git(work, env, "update-ref", "refs/heads/main", commit)
        _checkout_head(work, env, head, root / "head.index")
        # What `_kept` left out of the working tree is marked skip-worktree, so `git diff` does not show
        # it deleted; a change under those paths is not in the copy's diff.
        left = [n for n in _copy_git(work, env, "ls-files", "-z", "--deleted").split("\0") if n and not _kept(n)]
        if left:
            _copy_git(work, env, "update-index", "--skip-worktree", "--", *left)
        new = [n for n in _copy_git(work, env, "ls-files", "-z", "--others").split("\0") if n]
        if new:
            # --force: a tracked file a .gitignore matches is still part of the change (finding 1:4).
            _copy_git(work, env, "add", "-N", "--force", "--", *(f":(literal){n}" for n in new))
        # Review round 1, finding 1:3: the copy's diff is the branch's, path for path and status for
        # status, outside what `_kept` leaves out; any difference and no review runs on the copy.
        want = {(s, p) for s, p in _name_status(git(tree.repo, "diff", "--name-status", "--no-renames", "-z",
                                                    base, head)) if _kept(p)}
        got = _name_status(_copy_git(work, env, "diff", "--name-status", "--no-renames", "-z", "HEAD"))
        if got != want:
            odd = sorted(want ^ got)[:5]
            raise RuntimeError(f"the review copy's diff is not {base[:12]}..{head[:12]}: {len(want ^ got)} "
                               f"path(s) differ, first {odd}")
        _read_only(root)
        yield work
    finally:
        try:
            _writable(root)
            shutil.rmtree(root)
        except OSError as e:
            print(f"diff_review: the review copy {root} could not be removed ({type(e).__name__}: {e})",
                  file=sys.stderr)


def _eyes_base(ceiling: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """(the base environment of a child with eyes, the names it drops): the parent's with the copy's git
    variables, minus the parent's Claude and Anthropic variables; `claude_child_env` then sets the
    telemetry switches again."""
    drop = tuple(k for k in os.environ if k.startswith(_EYES_ENV_PREFIXES) and k not in _EYES_ENV_KEEP)
    git_vars = {k: v for k, v in _copy_git_env(ceiling).items() if k.startswith("GIT_")}
    return {**os.environ, **git_vars}, (*CHILD_ENV_DROP, *drop, *_GIT_REPO_VARS)


#: What an error Review records for a model id or a price a rejected response did not let us read.
UNKNOWN = "unknown"


class EyesError(RuntimeError):
    """A child with eyes whose response was rejected, or that gave none.

    `used` and `cost_usd` are what the response reported, as far as they could be read: `used` is
    [UNKNOWN] and `cost_usd` None when they could not (review round 3, accounting). Accounting only: an
    EyesError never makes a review pass."""

    def __init__(self, message: str, used: list[str] | None = None, cost_usd: float | None = None) -> None:
        super().__init__(message)
        self.used = list(used) if used else [UNKNOWN]
        self.cost_usd = cost_usd


class EyesUntrusted(EyesError):
    """A child with eyes used a model outside the trust list, did not say which models it used, or gave a
    response that is not a JSON object, so its models cannot be checked (M009.1). Never a missing verdict:
    the whole review fails (review round 1, finding 1:8; round 3)."""


def _reported(result: object) -> tuple[list[str], float | None]:
    """(the model ids, the price) a response reports, as far as they can be read; accounting only.

    Ids: every non-empty string key of `modelUsage` and every non-empty string `canonicalModel` in it,
    else [UNKNOWN]. Price: `total_cost_usd` when `_price` accepts it, else None (unknown)."""
    if not isinstance(result, dict):
        return [UNKNOWN], None
    usage = result.get("modelUsage")
    ids: list[str] = []
    if isinstance(usage, dict):
        for m, rec in usage.items():
            if isinstance(m, str) and m:
                ids.append(m)
            canon = rec.get("canonicalModel") if isinstance(rec, dict) else None
            if isinstance(canon, str) and canon:
                ids.append(canon)
    return (sorted(set(ids)) or [UNKNOWN]), _price(result.get("total_cost_usd"))


#: The fields of one `modelUsage` record this module requires, each a number. MEASURED 2026-12-14 on
#: claude 2.1.345 (`claude -p --output-format json`): a record per model id holds inputTokens,
#: outputTokens, costUSD and canonicalModel, among others.
_USAGE_FIELDS = ("inputTokens", "outputTokens", "costUSD")


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


#: The largest API price, in USD, one call may report and still be counted; above it the price is unknown.
_MAX_PRICE = 1e6


def _price(v: object) -> float | None:
    """A reported price as a float, or None (unknown) unless it is a finite number from 0 to `_MAX_PRICE`.

    Review round 4: an infinity, a NaN, a negative or absurd value, or anything that is not a number is
    unknown; it never raises and never enters a total. Accounting only. Review round 5: an integer too
    large for a float (10**400 in the JSON) is unknown too, not an OverflowError."""
    if not _number(v):
        return None
    try:
        f = float(v)
    except (OverflowError, ValueError, TypeError):
        return None  # unknown: the caller records cost_unknown, the review's outcome is unchanged
    return f if math.isfinite(f) and 0.0 <= f <= _MAX_PRICE else None


def _usage_models(model: str, result: dict) -> list[str]:
    """Every model id one child response reports, each trusted; raises EyesUntrusted otherwise.

    Review round 2, findings 2:1 and 2:2: run on every response before its exit status or `is_error` is
    read, so a failed call that reached an untrusted model fails the review too; a usage record that is
    not an object holding `_USAGE_FIELDS` as numbers, or whose `canonicalModel` is not a trusted id,
    proves nothing and fails the same way. Every EyesUntrusted carries what `_reported` reads."""
    seen = _reported(result)
    usage = result.get("modelUsage")
    if not isinstance(usage, dict) or not usage:
        raise EyesUntrusted(f"claude -p {model} (eyes) reported no model usage, so the models it used are unknown",
                            *seen)
    named: list[str] = []
    for m, rec in usage.items():
        if not isinstance(m, str) or not m or not isinstance(rec, dict) \
                or not all(_number(rec.get(k)) for k in _USAGE_FIELDS):
            raise EyesUntrusted(f"claude -p {model} (eyes) reported a malformed usage record for {m!r:.80}", *seen)
        canon = rec.get("canonicalModel", m)
        if not isinstance(canon, str) or not canon:
            raise EyesUntrusted(f"claude -p {model} (eyes) reported a malformed canonicalModel for {m!r:.80}",
                                *seen)
        named += [m, canon]
    used = sorted(set(named))
    bad = [m for m in used if refusal(m)]
    if bad:
        raise EyesUntrusted(f"claude -p {model} (eyes) used a model outside the trust list: {', '.join(bad)}",
                            *seen)
    return used


def _account(extra: dict, used: list[str], cost: float | None) -> dict:
    """`extra` with `used` added to its `models_called` and `cost` to its `cost_usd`; a None cost sets
    `cost_unknown`, so the recorded price reads as a floor. Accounting only (review round 3). The raw
    values are summed; only the report rounds, where it prints (review round 4)."""
    cost = _price(cost)
    out = {**extra, "models_called": _dedup([*(extra.get("models_called") or []), *used]),
           "cost_usd": (extra.get("cost_usd") or 0.0) + (cost or 0.0)}
    if cost is None or extra.get("cost_unknown"):
        out["cost_unknown"] = True
    return out


class EyesAnswer(NamedTuple):
    text: str
    used: list[str]  # every model id the child reports having used
    session: str  # the child's session id, for a `resume` turn
    # Claude Code's `total_cost_usd`: the API price of the call, not a charge on the subscription; None when
    # `_price` does not accept it (unknown).
    cost_usd: float | None


def call_eyes(model: str, prompt: str, cwd: Path, *, tools: str, allowed: tuple[str, ...] = (),
              denied: tuple[str, ...] = (), effort: str, timeout: float, resume: str = "") -> EyesAnswer:
    """The child's final answer text, the model ids it used and its session id.

    A Claude model only, through `claude -p` run in `cwd`, a copy from
    `branch_copy`: `--restricted` (no user, project or local settings, file
    tools confined to `cwd`), no MCP server, no hook, only `tools`, and under
    `dontAsk` every Bash command but the `allowed` rules is denied, and so
    is every one a `denied` rule names. `resume`
    continues that session of the same `cwd` with one more prompt. Raises
    RuntimeError on any failure, a model outside the trust list among the
    ones the child reports having used included (M009.1).
    """
    if not _is_claude(model):
        raise RuntimeError(f"{model}: a configuration with eyes runs Claude Code, so it takes a Claude role")
    argv = ["claude", "-p", "--model", model, "--output-format", "json",
            "--max-turns", str(EYES_MAX_TURNS), "--tools", tools, "--restricted", "--strict-mcp-config",
            "--permission-mode", "dontAsk", "--effort", effort or CLAUDE_EFFORT,
            "--settings", json.dumps({"disableAllHooks": True})]
    if allowed:
        argv += ["--allowedTools", *allowed]
    if denied:
        argv += ["--disallowedTools", *denied]
    if resume:
        argv += ["--resume", resume]
    from scripts.utils.claude_child import claude_child_env

    base, drop = _eyes_base(cwd.parent)
    try:
        r = subprocess.run(argv, input=prompt, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env=claude_child_env(base, drop=drop))
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        # No response to read: which models ran and what they cost are unknown.
        raise EyesError(f"claude -p {model} (eyes): {type(e).__name__}: {e}") from e
    try:
        result = json.loads(r.stdout)
    except ValueError as e:
        raise EyesError(f"claude -p {model} (eyes) returned no JSON (exit {r.returncode}): "
                        f"{(r.stdout + r.stderr)[-300:]}") from e
    # Review round 3: a response that parses but is not an object cannot be trust-checked, so it fails the
    # whole review; the trust check then runs on every object, failed or not (round 2, finding 2:1).
    if not isinstance(result, dict):
        raise EyesUntrusted(f"claude -p {model} (eyes) returned JSON that is not an object "
                            f"({type(result).__name__}), so the models it used cannot be checked")
    used = _usage_models(model, result)
    if r.returncode != 0 or result.get("is_error") or not isinstance(result.get("result"), str) \
            or not result["result"]:
        raise EyesError(f"claude -p {model} (eyes) returned no answer (exit {r.returncode}, "
                        f"{result.get('subtype', '?')}): {(r.stdout + r.stderr)[-300:]}", *_reported(result))
    return EyesAnswer(result["result"], used, str(result.get("session_id") or ""),
                      _price(result.get("total_cost_usd")))


EYES_READ_NOTE = """You are in a read-only copy of the change's NEW side: the branch at the head under review, paths as in the diff. Use Read, Grep and Glob to check what the diff alone cannot show (the callers of a changed function, the definition of a name it uses, a contract a caller relies on) before you raise a finding, and raise none you could not trace in the code. A defect you find only outside the change is pre_existing. Your final message is the JSON object and nothing else."""

CODE_REVIEW_PROMPT = "/code-review high"
#: The second turn of the built-in /code-review: its findings, as it gave them, in this module's format.
#: MEASURED 2026-12-14 on claude 2.1.345: a `claude -p` child has no ReportFindings tool, even when
#: `--tools` names it, so the built-in answers in prose.
CODE_REVIEW_RESTATE = """Restate every finding of the review you just gave, and nothing else, as data. severity is "security" for a security defect, "bug" for any other defect that makes the code do the wrong thing (whatever level you gave it), "nit" for style or taste; pre_existing is true for a problem the change did not introduce or make reachable. file and line are the path and the new-file line you named."""


# ============================================================
# Diff rendering
# ============================================================

#: Contract (M039, review round 9, N8): git 2.56.1, read 2026-12-12 in its source, `xdl_format_hunk_hdr`
#: of xdiff/xutils.c at tag v2.56.1: "@@ -", the old start, ",<count>" unless the count is 1, " +", the new
#: start, ",<count>" unless 1, " @@", then optional function context; an empty side (count 0) prints its
#: start as the line before the gap. Both starts are read here; a missing count means 1.
_HUNK = re.compile(r"^@@ -(?P<a>\d+)(?:,\d+)? \+(?P<c>\d+)(?:,\d+)? @@")


def git(repo: Path, *args: str) -> str:
    """Run git in `repo` and return stdout; a failure raises with git's stderr."""
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=git_env())
    if proc.returncode != 0:
        # HOS-608 (index 2): an argument can carry a stored reviewer path, so the text is `label`led and no
        # control character in it reaches a prompt or HELM's terminal.
        raise RuntimeError(label(f"git {' '.join(args)} failed: {proc.stderr.strip()}"))
    return proc.stdout


def git_bytes(repo: Path, *args: str) -> bytes:
    """Run git in `repo` and return stdout as bytes, no newline translation; a failure raises with stderr.

    Review round 9 (I7): `text=True` turns a lone CR into a line end, and
    `str.splitlines()` also ends a line at U+2028, U+2029, \\x0b, \\x0c, \\x1c
    to \\x1e and \\x85, while git counts only LF; every text whose line
    numbers are compared with git's is read here, decoded strictly as UTF-8
    and split by `split_lf`.
    """
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=git_env())
    if proc.returncode != 0:
        # HOS-608 (index 2): labelled, as in `git`.
        raise RuntimeError(label(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace').strip()}"))
    return proc.stdout


def split_lf(text: str) -> list[str]:
    """`text` split at LF only, as git counts lines; the empty piece after a final LF is dropped."""
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


_SURROGATE_NOT_ESCAPE = re.compile("[\ud800-\udc7f\udd00-\udfff]")
#: Review round 11 (finding 4), HOS-608 nit 18: the categories `label` never lets through. Cc: C0 controls,
#: DEL and C1 controls, which a prompt or a terminal reads as line breaks and escape sequences; Cf: format
#: controls (bidi overrides and isolates, zero-width marks, the BOM, tag characters); Zl and Zp: the line and
#: paragraph separators, which a line-breaking reader reads as a line end. Judged by `unicodedata.category`,
#: so no code point of these categories in any plane is left out of a hand-written range.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _escape_unsafe(s: str) -> str:
    """`s` with every character of `_UNSAFE_CATEGORIES` shown as `\\xNN` (Cc) or `\\uNNNN` / `\\UNNNNNNNN`."""
    out = []
    for c in s:
        if unicodedata.category(c) not in _UNSAFE_CATEGORIES:
            out.append(c)
            continue
        o = ord(c)
        out.append(f"\\x{o:02x}" if o < 0x100 else f"\\u{o:04x}" if o < 0x10000 else f"\\U{o:08x}")
    return "".join(out)


def label(path: object) -> str:
    """A path as text any prompt or terminal can carry (review round 9, I9, HELM's choice).

    A path that is not UTF-8 is stored in its surrogateescape form, which is
    what git's `:(literal)` arguments and all matching use; its label shows
    each such byte as `\\xNN`. A surrogate surrogateescape never makes is
    shown as `\\uNNNN` first, so building a label never raises.

    Review round 11 (finding 4): a C0 control, DEL or a C1 control is shown as
    `\\xNN` too, so a name holding LF or ESC can neither forge a numbered line
    in the prompt nor rewrite HELM's terminal.
    """
    s = _SURROGATE_NOT_ESCAPE.sub(lambda m: f"\\u{ord(m.group()):04x}", str(path))
    s = s.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    # Branch review round 1 (1:3): filtered LAST, on the decoded text. Escape surrogates are bytes, and the
    # round trip can join them into a character (U+DCE2 U+DC80 U+DCA8 is U+2028), so a filter before it
    # let that character through.
    return _escape_unsafe(s)


#: HOS-598 review round 7 (I6): git's own diff, whatever the configuration or environment says. An
#: external diff (`diff.external`, `GIT_EXTERNAL_DIFF`) printed no `diff --git` section, so every round
#: recorded "no reviewable change"; a textconv filter shows text that is not the file; a prefix setting
#: (`diff.noprefix`) changes the labels the renderer reads paths from.
DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")


def raw_diff(repo: Path, base: str, head: str, paths: list[str] | None = None, context: int = 12,
             *, prose_context: int | None = None) -> str:
    """`git diff base head`, rename-aware, restricted to `paths` when given.

    With `prose_context` set to a value other than `context`, and no `paths`,
    git runs twice over the same range: every file except `*.md` with
    `-U{context}`, then the `*.md` files with `-U{prose_context}`, the second
    output after the first. A file renamed between a `.md` and a non-`.md` name
    then shows as a delete in one pass and an add in the other.

    HOS-598 review round 7. Git's own diff, always (`DIFF_FLAGS`, I6), and
    output that is not empty but holds no `diff --git` line raises
    RuntimeError: it is a diff this cannot read, never an empty change. Text
    the rename-aware diff never shows is added after it (`_unseen`, I5, I7).
    """
    args = ["diff", f"-U{context}", "-M", *DIFF_FLAGS, base, head]
    if paths is not None:
        if not paths:
            return ""
        args += ["--", *paths]
    # Review round 9 (I7): bytes, decoded strictly, so a non-UTF-8 diff still raises ValueError.
    if paths is not None or prose_context is None or prose_context == context:
        text = git_bytes(repo, *args).decode("utf-8")
    else:
        text = (git_bytes(repo, *args, "--", ":(exclude)*.md").decode("utf-8")
                + git_bytes(repo, "diff", f"-U{prose_context}", "-M", *DIFF_FLAGS, base, head, "--",
                            "*.md").decode("utf-8"))
    text += _unseen(repo, base, head, text, context)
    # Review round 11 (finding 0): LF only, as `_blocks` reads the lines.
    if text.strip() and not any(ln.startswith("diff --git ") for ln in split_lf(text)):
        raise RuntimeError(f"git diff {base[:12]} {head[:12]} printed {len(text)} characters and no `diff --git` "
                           f"line, a diff this cannot read")
    return text


def _skipped(path: str) -> bool:
    return SKIP_RE.search(path) is not None


def _unseen(repo: Path, base: str, head: str, diff: str, context: int) -> str:
    """The sections that show what `diff` changes but never displays, to be put after it (review round 7).

    I5: a file renamed from a reviewed name to a skipped one (`x.py` to
    `x.py.lock`) left no block, and the change read as having no reviewable
    file; its old path is diffed again without rename detection, so it shows
    as deleted, every line removed. I7: text that arrived while the file was
    skipped or binary was never shown (a rename from a skipped name to a
    reviewed one shows only the notice; a binary-to-text edit only "binary
    content changed"); such a file is shown whole at `head`, diffed against
    the empty tree, unless it is binary there too.
    """
    gone: list[str] = []
    whole: list[str] = []
    old = new = None
    binary = deleted = False

    def close() -> None:
        renamed = bool(old and new)
        if renamed and not _skipped(old) and _skipped(new):
            gone.append(old)
        elif new and not _skipped(new) and ((renamed and _skipped(old)) or (binary and not deleted)):
            whole.append(new)

    header = False
    for line in split_lf(diff):
        if line.startswith("diff --git "):
            close()
            old = new = None
            binary = deleted = False
            header = True
            pair = _git_paths(line[len("diff --git "):])
            new = pair[1] if pair else None
        elif header and line.startswith("rename from "):
            old = _unquote(line[len("rename from "):])
        elif header and line.startswith("rename to "):
            new = _unquote(line[len("rename to "):])
        elif header and line.startswith("+++ ") and line[4:].strip() != "/dev/null":
            new = _strip_side(line[4:])
        elif header and line.startswith("deleted file"):
            deleted = True
        elif header and line.startswith("Binary files "):
            binary = True
            if new is None:
                # A path git quoted differently on each side: the label after " and " names the new side.
                # Contract (M039, review round 9, N8): git 2.56.1, read 2026-12-12 in `builtin_diff` of diff.c
                # at tag v2.56.1, "%sBinary files %s and %s differ\n", each label `quote_two(prefix, name)`
                # or "/dev/null". An old label that itself holds " and " is split wrongly here; such a
                # section still opens a block in `_blocks` from its diff --git line.
                tail = line[len("Binary files "):].rsplit(" differ", 1)[0]
                new = _strip_side(tail.split(" and ", 1)[1]) if " and " in tail else None
        elif _HUNK.match(line):
            header = False
    close()
    out = ""
    if gone:
        out += git_bytes(repo, "diff", f"-U{context}", "--no-renames", *DIFF_FLAGS, base, head, "--",
                         *(f":(literal){x}" for x in gone)).decode("utf-8")
    if whole:
        empty = git(repo, "hash-object", "-t", "tree", "/dev/null").strip()
        text = git_bytes(repo, "diff", f"-U{context}", "--no-renames", *DIFF_FLAGS, empty, head, "--",
                         *(f":(literal){x}" for x in whole)).decode("utf-8")
        out += "".join(sec for sec in _sections(text) if "\nBinary files " not in sec)
    return out


def _sections(diff: str) -> list[str]:
    """`diff` cut before each `diff --git` line, at LF only, the pieces joined back byte for byte.

    Review round 11 (finding 0): `str.splitlines` also broke at a form feed and
    the other separators `split_lf` names, and a newline was added to each
    piece, so `x = 1<FF>diff --git a/x.lock b/x.lock` inside a file shown whole
    became a header `_blocks` obeyed, and the text after it was never shown.
    """
    pieces: list[list[str]] = []
    lines = diff.split("\n")
    for i, line in enumerate(lines):
        if i == len(lines) - 1 and not line:
            break
        if line.startswith("diff --git ") or not pieces:
            pieces.append([])
        pieces[-1].append(line + ("\n" if i < len(lines) - 1 else ""))
    return ["".join(x) for x in pieces]


def numbered(diff: str, max_chars: int = 120_000) -> tuple[str, list[str], bool]:
    """Render a unified diff with the new-file line number at the left of each line.

    Returns (text, files, truncated). A file whose suffix is in SKIP_SUFFIXES
    is dropped. A deleted file is kept under its old path, marked "(deleted)":
    removing a module its callers still import is a change to review. HOS-598
    review round 2 (I3): a renamed file is kept under its new path, marked
    "(renamed from <old>)", even when its content did not change, and a binary
    file outside SKIP_SUFFIXES is kept, marked "(binary)", with a line saying
    its content is not shown: a rename-only or binary-only change was a change
    with no reviewable file, recorded as reviewed with no model call. A change
    of mode alone is still dropped.

    The `---`/`+++` file headers are read only between `diff --git` and the
    first hunk; inside a hunk a removed line reading "-- x" arrives as "--- x"
    and is content, not a header.
    """
    blocks = _blocks(diff)
    files = list(dict.fromkeys(path for path, _ in blocks))
    text = "\n".join(ln for _, block in blocks for ln in block)
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "\n" + TRUNCATED_MARK
    return text, files, truncated


TRUNCATED_MARK = "[... diff truncated here; nothing below this line was reviewed ...]"
#: HOS-598 review round 2 (N7): what `_split_block` puts after the one line it cuts.
LINE_CUT_MARK = "[... the diff line above was cut here; the rest of that line was not reviewed ...]"
_NUMBERED = re.compile(r"^ *(\d+) ([ +]) ")
_REMOVED = re.compile(r"^ {6} - ")
_ESCAPES = {"n": 10, "t": 9, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
#: Header lines of a section that only changes a file's mode; such a section is the one kind dropped
#: unseen. Review round 7 (N12): every other header line is recorded by its own first two words, so a
#: section holding anything else (a copy, a header this does not know) opens a block.
#: Contract (M039, HOS-608 nit 20; HOS-615 read in the source): git 2.56.1's diff.c, read 2026-12-14. The
#: header lines after `diff --git` are written by `builtin_diff` ("new file mode %06o", "deleted file mode
#: %06o", "old mode %06o" then "new mode %06o") and by `fill_metainfo` ("similarity index %d%%", "copy
#: from "/"copy to ", "rename from "/"rename to ", "dissimilarity index %d%%", and "index %s..%s" with
#: " %06o" appended only when both modes are equal); each line's first two words, or "index" alone, are
#: what is compared.
_MODE_ONLY = {"old mode", "new mode", "index"}


def _unquote(s: str) -> str:
    """A path as git prints it, C-quoted when it holds unusual bytes (`core.quotePath`), back to its text.

    Contract (M039, review round 9, N8): git 2.56.1, read 2026-12-12 in git-config(1), `core.quotePath`:
    the path in double quotes, control characters, double quote and backslash escaped as C does (\\t,
    \\n, \\\\) and each byte above 0x80 as a three-digit octal escape (\\302\\265); a plain space unquoted.
    """
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return s
    body, out, i = s[1:-1], bytearray(), 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            if re.fullmatch(r"[0-7]{3}", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8))
                i += 4
                continue
            out.append(_ESCAPES.get(body[i + 1], ord(body[i + 1]) if body[i + 1].isascii() else 63))
            i += 2
            continue
        out += body[i].encode("utf-8")
        i += 1
    # Review round 8 (N24): surrogateescape, so a name that is not UTF-8 keeps its bytes and matches git's.
    return out.decode("utf-8", "surrogateescape")


def _strip_side(p: str) -> str:
    """A `a/<path>` or `b/<path>` diff label, unquoted, as the path; `/dev/null` as it is.

    Review round 11 (finding 1): only the one TAB git puts after a `---`/`+++`
    name holding a space is removed, never other whitespace: `x.py ` is
    another file than `x.py`.
    """
    p = _unquote(p.removesuffix("\t"))
    return p[2:] if p.startswith(("a/", "b/")) else p


def _git_paths(rest: str) -> tuple[str, str] | None:
    """The two paths of a `diff --git <a> <b>` line (its text after `diff --git `), or None.

    Read only where both sides name the same file, quoted or not, which is the
    only case that needs it: a section whose paths differ is a rename, and its
    `rename from`/`rename to` lines open its block.

    Contract (M039, HOS-608 nit 20; HOS-615 read in the source): git 2.56.1's
    diff.c, read 2026-12-14. `builtin_diff` writes "diff --git %s %s" from
    `quote_two(a_prefix, name_a)` and `quote_two(b_prefix, name_b)`, which
    C-quote the prefix and path together in one pair of double quotes when
    either needs quoting; `run_diff` passes `other` only when the two paths
    differ (a rename or copy), so otherwise both sides carry one name; and for
    a creation or deletion `builtin_diff` puts "/dev/null" only in the
    `---`/`+++` labels, while the `diff --git` line keeps the valid side's name.
    """
    half = (len(rest) - 1) // 2
    if len(rest) % 2 and rest[half] == " " and rest[2:half] == rest[half + 3:]:
        return _strip_side(rest[:half]), _strip_side(rest[half + 1:])
    return None


def _blocks(diff: str) -> list[tuple[str, list[str]]]:
    """Each kept file of a unified diff as (path, its `=== <label>` line and rendered lines), in diff order.

    HOS-598 review round 4 (C4, C5): every `diff --git` section becomes a
    block unless its file ends in SKIP_SUFFIXES or the section only changes a
    mode. A section the header lines do not open (an empty file added or
    deleted, a binary file however git quotes its name) opens one from the
    paths of its own `diff --git` line, with a line saying what changed, so a
    change is never recorded as having no reviewable file. Quoted paths
    (`core.quotePath`) are unquoted everywhere.
    """
    blocks: list[tuple[str, list[str]]] = []
    out: list[str] = []
    new_no = 0
    path = old = renamed_from = None
    skipping = header = opened = binary = added = removed = False
    heads: set[str] = set()
    pair: tuple[str, str] | None = None

    def close() -> None:
        # A section no header line opened: open it from the diff --git paths, unless it only changed a mode.
        if pair is None or opened or (heads <= _MODE_ONLY and not (binary or added or removed)):
            return
        where = pair[0] if removed else pair[1]
        if _skipped(where):
            return
        what = ("binary content changed; not shown" if binary else "new empty file" if added
                else "empty file deleted" if removed else "changed; git printed no content lines")
        blocks.append((where, [f"=== {label(where)}" + (" (deleted)" if removed else "")
                               + (" (binary)" if binary else ""), f"{'':>6}   ({what})"]))

    # Review round 9 (I7): LF only, as git numbers the lines.
    for line in split_lf(diff):
        if line.startswith("diff --git "):
            close()
            path = old = renamed_from = None
            skipping, header, opened, binary, added, removed = False, True, False, False, False, False
            heads = set()
            pair = _git_paths(line[len("diff --git "):])
            continue
        if header and line.startswith("rename from "):
            renamed_from = _unquote(line[len("rename from "):])
            continue
        if header and line.startswith("rename to "):
            # HOS-598 review round 2 (I3): a rename with no content change prints no ---/+++ lines.
            path = _unquote(line[len("rename to "):])
            skipping = _skipped(path)
            if not skipping:
                out = [f"=== {label(path)} (renamed from {label(renamed_from)})",
                       f"{'':>6}   (file renamed from {label(renamed_from)}; any change to its content follows)"]
                blocks.append((path, out))
            opened = True
            continue
        if header and line.startswith("--- "):
            old = _strip_side(line[4:])
            continue
        if header and line.startswith("+++ "):
            path = _strip_side(line[4:])
            shown = label(path)
            if path == "/dev/null":
                path, shown = old, f"{label(old)} (deleted)"
            skipping = path in (None, "/dev/null") or _skipped(path)
            if not skipping and not opened:
                out = [f"=== {shown}"]
                blocks.append((path, out))
            opened = True
            continue
        if header and line.startswith("Binary files "):
            # HOS-598 review rounds 2 and 4 (I3, C4): a binary file outside SKIP_SUFFIXES is a change to see.
            binary = True
            if opened and not skipping:
                out.append(f"{'':>6}   (binary content changed; not shown)")
            continue
        if header and line.startswith(("new file", "deleted file")):
            added, removed = added or line.startswith("new file"), removed or line.startswith("deleted file")
            continue
        m = _HUNK.match(line)
        if header and not m:
            heads.add("index" if line.startswith("index ") else " ".join(line.split()[:2]))
            continue
        if m:
            header = False
        if skipping or path is None:
            continue
        if m:
            # Review round 9 (N8): the new start of the hunk header, by the contract beside `_HUNK`.
            new_no = int(m.group("c"))
            out.append(line)
            continue
        if line.startswith("+"):
            out.append(f"{new_no:>6} + {line[1:]}")
            new_no += 1
        elif line.startswith("-"):
            out.append(f"{'':>6} - {line[1:]}")
        elif line.startswith("\\"):
            continue
        else:
            out.append(f"{new_no:>6}   {line[1:]}")
            new_no += 1
    close()
    return blocks


def order_key(path: str) -> tuple[int, str]:
    """Review order: code under `scripts/` and `.claude/hooks/` first, prose (`*.md`) last, the rest between."""
    if path.endswith(".md"):
        return (2, path)
    if path.startswith(("scripts/", ".claude/hooks/")):
        return (0, path)
    return (1, path)


def shows(line: str, where: tuple[int, int]) -> tuple[int | tuple[str, int] | None, tuple[int, int]]:
    """What one rendered diff line shows (None for nothing), and the (old, new) line numbers the next line carries.

    HOS-598 review round 5 (D1, B1, N3): a context or added line shows its
    new-file number; a removed line shows `("-", n)`, its number on the old
    side of the diff, so each removed line is told apart even inside a run of
    them and whatever the hunk's new side holds (`+c,0` included). A hunk
    header shows nothing and sets both numbers. `review-branch.py`'s
    `vouch_points` maps a finding onto the same two kinds of point.
    """
    old, new = where
    h = _HUNK.match(line)
    if h:
        return None, (int(h.group("a")), int(h.group("c")))
    m = _NUMBERED.match(line)
    if m:
        n = int(m.group(1))
        return n, (old + (m.group(2) == " "), n + 1)
    if _REMOVED.match(line):
        return ("-", old), (old + 1, new)
    return None, where


def shown_lines(lines: list[str]) -> frozenset:
    """The set of points that rendered block lines show, by `shows`."""
    out: set = set()
    where = (0, 0)
    for line in lines:
        at, where = shows(line, where)
        if at is not None:
            out.add(at)
    return frozenset(out)


class Cut(NamedTuple):
    """HOS-617: which kinds of diff line a rendering cut with LINE_CUT_MARK.

    `added`: an added line was cut, so part of the change itself went unreviewed.
    `context`: a removed or context line (or a header or note line) was cut;
    the two are independent, and both can be true. Truthy when either is, so a
    caller reading it as the old one `truncated` bool sees what it saw before.
    """

    added: bool = False
    context: bool = False

    def __bool__(self) -> bool:
        return self.added or self.context

    def __or__(self, other: "Cut") -> "Cut":
        return Cut(self.added or other.added, self.context or other.context)


def _split_block(block: list[str], max_chars: int) -> tuple[list[str], Cut, list[frozenset[int]]]:
    """One oversized file block as parts of at most `max_chars`, cut at line boundaries.

    Returns (parts, cut, shown): `cut` says which kinds of line were cut (HOS-617, `Cut`), and
    `shown[k]` is the set of new-file lines part k shows, by `shows` (review
    round 5, D1: the set, never the hull, so the unchanged lines between two
    hunks of one part are not shown). Each part opens with the block's `=== <label>` line, then a
    line of its own, `(continued, part k of n)` (review round 2, N4: on the
    `===` line a reviewer copied it into `file`). The marker's width is
    reserved for up to 9,999 parts. A line longer than a part can hold is cut
    with LINE_CUT_MARK, the only case reported as cut.

    Review round 8 (I4): a run of removed lines and the run of added lines
    right after it are never cut apart, so no part shows a change's removal
    without its replacement, or the reverse. Such a pair starts a new part when
    it does not fit in the current one, and a pair longer than a whole part
    stays whole in a part of its own, longer than `max_chars`.

    Review round 9 (I8): a removed run with no added run right after it (a
    deletion, a cut block) is split at the budget like any other run, and the
    lines before the block's first diff line (its first hunk header, a note)
    stay with the first unit, so no part holds only a header.
    """
    head, body = block[0], block[1:]
    room = max_chars - len(head) - len("\n(continued, part 9999 of 9999)") - 1
    cut = Cut()
    lines: list[str] = []
    for line in body:
        if len(line) > room:
            # HOS-617: an added line is told from every other kind before it is cut.
            m = _NUMBERED.match(line)
            cut = cut | (Cut(added=True) if m and m.group(2) == "+" else Cut(context=True))
            line = line[:max(0, room - len("\n" + LINE_CUT_MARK))] + "\n" + LINE_CUT_MARK
        lines.append(line)

    def kind(line: str) -> str:
        m = _NUMBERED.match(line)
        return "-" if _REMOVED.match(line) else (m.group(2) if m else "")

    units: list[list[str]] = []
    i = 0
    while i < len(lines):
        if kind(lines[i]) != "-":
            units.append([lines[i]])
            i += 1
            continue
        j = i
        while j < len(lines) and kind(lines[j]) == "-":
            j += 1
        k = j
        while k < len(lines) and kind(lines[k]) == "+":
            k += 1
        if k > j:
            units.append(lines[i:k])
        else:
            units.extend([x] for x in lines[i:j])
        i = k
    lead = next((n for n, u in enumerate(units) if any(kind(x) for x in u)), 0)
    if lead:
        units[:lead + 1] = [[x for u in units[:lead + 1] for x in u]]
    chunks: list[list[str]] = []
    nums: list[set] = []
    current: list[str] = []
    seen: set = set()
    size = 0
    where = (0, 0)
    for unit in units:
        if current and size + 1 + sum(len(x) + 1 for x in unit) - 1 > room:
            chunks.append(current)
            nums.append(seen)
            current, seen, size = [], set(), 0
        for line in unit:
            # Review rounds 4 and 5 (C8, B1): a hunk header shows no line; see `shows`.
            at, where = shows(line, where)
            current.append(line)
            if at is not None:
                seen.add(at)
            size += len(line) + (1 if size else 0)
    if current or not chunks:
        chunks.append(current)
        nums.append(seen)
    n = len(chunks)
    return ([f"{head}\n(continued, part {k} of {n})\n" + "\n".join(c) for k, c in enumerate(chunks, 1)],
            cut, [frozenset(x) for x in nums])


def numbered_parts(diff: str, max_chars: int = 120_000) -> tuple[list[str], list[str], Cut,
                                                                  list[dict[str, frozenset[int]]]]:
    """Render a unified diff as `numbered()` does, split at file boundaries into parts.

    Returns (parts, files, truncated, part_files). Files are sorted by `order_key` and
    packed greedily, in that order, into parts joined with a newline, each part
    at most `max_chars` long. A single file longer than `max_chars` is split at
    line boundaries into parts of its own, each opening with the file's `===`
    line and a `(continued, part k of n)` line (HOS-598: cutting it made
    every round of such a branch partial, and the merge gate refused it
    forever). `truncated` is truthy only when one rendered line is itself longer
    than a part can hold and was cut with LINE_CUT_MARK; it is a `Cut`, which
    records separately whether an added line was cut (`added`) and whether a
    removed or context line was (`context`), HOS-617: a cut removed line left
    every added line reviewed, and the merge gate refused such a branch for
    ever. `files` is in the
    sorted order; `part_files[k]` maps each path rendered in `parts[k]`, in
    order, to the set of new-file lines the part shows of it, by `shows`, split
    or not (review rounds 2 and 5, I2, D1: a part may vouch only for lines it
    showed, and a diff never shows a whole file unless every line changed).
    """
    blocks = sorted(_blocks(diff), key=lambda b: order_key(b[0]))
    files = list(dict.fromkeys(path for path, _ in blocks))
    parts: list[str] = []
    part_files: list[dict[str, frozenset[int]]] = []
    current = ""
    current_files: dict[str, frozenset[int]] = {}
    truncated = Cut()
    for path, block in blocks:
        text = "\n".join(block)
        if len(text) > max_chars:
            if current:
                parts.append(current)
                part_files.append(current_files)
                current, current_files = "", {}
            chunks, cut, spans = _split_block(block, max_chars)
            truncated = truncated | cut
            parts.extend(chunks)
            part_files.extend({path: span} for span in spans)
        elif not current:
            current, current_files = text, {path: shown_lines(block[1:])}
        elif len(current) + 1 + len(text) <= max_chars:
            current += "\n" + text
            # Review round 7 (N10): a second block of one path (`_unseen`) adds to what the part showed.
            current_files[path] = current_files.get(path, frozenset()) | shown_lines(block[1:])
        else:
            parts.append(current)
            part_files.append(current_files)
            current, current_files = text, {path: shown_lines(block[1:])}
    if current:
        parts.append(current)
        part_files.append(current_files)
    return parts, files, truncated, part_files


# ============================================================
# The review call
# ============================================================


@dataclass
class Review:
    findings: list[dict]
    summary: str
    seconds: float
    prompt_chars: int
    answer_chars: int
    error: str | None = None
    dropped_nits: int = 0
    raw: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def blocking(self) -> list[dict]:
        return [f for f in self.findings if blocks(f)]


def build_prompt(cfg: Config, diff_text: str, intent: str, already: list[dict] | None = None) -> str:
    parts = [review_rules() if cfg.rules else PLAIN, "", output_instruction(), "", "Stated intent of the change:", intent.strip() or "(none given)"]
    if already:
        parts += ["", "Already reported (do not repeat). Add to your JSON object a key \"resolved\": the list "
                  "of the ids below that this diff visibly fixes, and leave out any it does not:"]
        # HOS-608 (index 4): a title stored before `_clean` labelled it can hold a lone surrogate, which made the
        # prompt unencodable on every later round, or a control character; `label` carries both.
        parts += [f"- R{i} {label(f.get('file'))}:{f.get('line')} {label(f.get('title'))}"
                  for i, f in enumerate(already, 1)]
    parts += ["", "The diff, new-file line numbers at the left:", diff_text]
    return "\n".join(parts)


def parse_answer(text: str) -> dict:
    """The JSON object in a model answer, fences and prose around it tolerated.

    The `findings` key is required: an object without it (an error message, an
    unrelated JSON) is off contract, never a review that found nothing.
    """
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the answer")
    obj = json.loads(text[start:end + 1])
    if not isinstance(obj, dict) or not isinstance(obj.get("findings"), list):
        raise ValueError("answer is not the findings object")
    return obj


_LABEL_SUFFIX = re.compile(r"\s*\((?:deleted|binary|renamed from .*|continued, part \d+ of \d+)\)$")
_PART_SUFFIX = re.compile(r"\s*\(continued, part \d+ of \d+\)$")


def shown_labels(diff_text: str, paths: list[str] | None) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Each `=== ` label text of the part, and each shown path's label, mapped to the stored path; and the
    labels that name more than one stored path.

    Review round 9 (I9, N3): the reviewer copies a label, never the stored
    path; a label line names its path and, for a rename, the old path the
    block was opened with, so `x (renamed from a (1).md)` maps back whole,
    parentheses included. The longest path label a line starts with wins.

    Review round 10 (bug 2, HELM's design): two shown paths can share a label
    (a raw byte 0xff and the literal text `\\xff` both read `\\xff`). Such a
    label is left out of the mapping and goes into the second dict, with
    every stored path that has it, and so does a suffixed `=== ` line whose
    label prefix is one; `_clean` then refuses to pick one of the paths.
    """
    if not paths:
        return {}, {}
    by_label: dict[str, list[str]] = {}
    for p in paths:
        same = by_label.setdefault(label(p), [])
        if p not in same:
            same.append(p)
    exact = {lab: ps[0] for lab, ps in by_label.items() if len(ps) == 1}
    ambiguous = {lab: ps for lab, ps in by_label.items() if len(ps) > 1}
    out = dict(exact)
    for ln in split_lf(diff_text):
        text = ln[4:]
        if ln.startswith("=== ") and text not in by_label:
            hits = [lab for lab in by_label if text.startswith(lab + " (")]
            if hits:
                best = max(hits, key=len)
                if best in ambiguous:
                    ambiguous[text] = ambiguous[best]
                else:
                    out[text] = exact[best]
    return out, ambiguous


def _clean(f: dict, shown: dict[str, str] | None = None,
           ambiguous: dict[str, list[str]] | None = None) -> dict | None:
    """One finding normalised, or None when it names no file and line (rule 2).

    `shown` (from `shown_labels`) maps what the part displayed back to the
    stored path, the surrogateescape form of a name that is not UTF-8
    included (review round 9, I9); without it the label suffixes are stripped.

    Review round 10 (bug 2): a finding whose label is in `ambiguous` names
    two or more stored paths and none is picked. It keeps the label text as
    `file`, carries `ambiguous_paths`, and is a `bug` that is not
    pre-existing, so it blocks, no nit cap drops it, and it is never None
    (a line it does not give reads 0). No line mapping, later round or fixed
    record clears it once stored; only HELM's dismissing verdict does. A
    rename ending the collision only keeps later rounds from raising another.

    Review round 11: only a trailing TAB is dropped from the reviewer's path,
    never other whitespace (finding 1); a NUL or a surrogate surrogateescape
    never makes is escaped as `label` shows it, so no such path reaches git as
    an argument (finding 7); and the path left after stripping the label
    suffixes and `b/` is looked up in `shown` again (finding 6).
    """
    file = str(f.get("file") or "").removesuffix("\t")
    file = _SURROGATE_NOT_ESCAPE.sub(lambda m: f"\\u{ord(m.group()):04x}", file).replace("\0", "\\x00")
    stored = (shown or {}).get(_PART_SUFFIX.sub("", file))
    both = (ambiguous or {}).get(_PART_SUFFIX.sub("", file))
    if stored is not None:
        file = stored
    else:
        # Review round 2 (N4): a label suffix of the === line copied into `file` is not part of the path.
        while True:
            bare = _LABEL_SUFFIX.sub("", file)
            if bare == file:
                break
            file = bare
        file = file.removeprefix("b/")
        both = both or (ambiguous or {}).get(file)
        if not both:
            file = (shown or {}).get(file, file)
    try:
        line = int(f.get("line"))
    except (TypeError, ValueError, OverflowError):  # OverflowError: a line of 1e400 reads as infinity (P9)
        if not both:
            return None
        # HOS-608 nit 23: said, never silent.
        print(f"diff_review: finding {label(file)} has no usable line ({label(repr(f.get('line')))}); kept "
              f"at line 0 because its file is ambiguous", file=sys.stderr)
        line = 0
    if not file:
        return None
    try:
        end = int(f.get("end_line") or line)
    except (TypeError, ValueError, OverflowError):
        # HOS-608 nit 23: said, never silent.
        print(f"diff_review: finding {label(file)}:{line} has no usable end_line "
              f"({label(repr(f.get('end_line')))}); its span is that one line", file=sys.stderr)
        end = line
    # Review round 7 (I8): an unbounded end_line made every later round build a set of that many lines.
    end = min(max(end, line), line + MAX_SPAN)
    sev = str(f.get("severity") or "bug").lower()
    # HOS-608 (index 4): the reviewer's own text is stored through `label`, so a lone surrogate (valid JSON) can
    # never make a later prompt unencodable, and no control character reaches a prompt or HELM's terminal.
    cls = label(str(f.get("class") or "").strip())
    detail = label(str(f.get("detail") or "").strip())
    names = defect_classes()
    if names is None:
        _say_classes_missing()
        detail = ""
    elif cls not in names and cls != OTHER_CLASS:
        detail = cls + (f" | {detail}" if detail else "")
        cls = OTHER_CLASS
    out = {
        "file": file,
        "line": line,
        "end_line": end,
        "severity": sev if sev in SEVERITIES else "bug",
        "class": cls,
        "detail": detail,
        "pre_existing": f.get("pre_existing") is True,
        "title": label(str(f.get("title") or "").strip()),
        "failure": label(str(f.get("failure") or "").strip()),
    }
    if both:
        out.update({"severity": "bug", "pre_existing": False, "ambiguous_paths": list(both)})
    return out


def review(cfg: Config, diff_text: str, intent: str, already: list[dict] | None = None,
           paths: list[str] | None = None, tree: Path | None = None) -> Review:
    """One reviewer pass, or a panel's. A transport or parse failure is returned, never raised.

    `paths` are the stored paths the part shows; a finding's `file` copied
    from a label is stored as that path (review round 9, I9).

    `tree` is the copy `branch_copy` made for a configuration that
    `needs_tree` (HOS-590); such a configuration given none returns an error. The built-in /code-review
    reviews the copy's whole diff, so it is neither told `already` nor
    shown `diff_text`. With `verify`, every blocking finding is then put to
    the prover (`prove_findings`).
    """
    if cfg.needs_tree and tree is None:
        return Review([], "", 0.0, 0, 0, error=f"setup: {cfg.name} reads the branch tree and was given no copy",
                      extra={"models_called": []})
    r = _hunt(cfg, diff_text, intent, already, paths, tree)
    if cfg.verify and not r.error:
        return prove_findings(CONFIGS[cfg.verify], r, diff_text, intent, tree)
    return r


def _hunt(cfg: Config, diff_text: str, intent: str, already: list[dict] | None,
          paths: list[str] | None, tree: Path | None) -> Review:
    """`review` before the prover: one configuration's own pass, or a panel's."""
    # One read of the resolved id for a single configuration, so the id the
    # trust check passed is the id called, even across the catalog cache expiry.
    # A refused id is a Review error, never a raise: review-branch exits 3 and
    # records the round as an error rather than exiting 1 (HOS-604 review round 3, A6).
    #
    # Every return carries extra["models_called"], the ids call() was entered
    # with: a transport failure still counts, since the request may have left;
    # a refusal before call() adds nothing (HOS-604 review round 5, B1).
    try:
        models = cfg.models
    except ModelUnavailable as e:  # a missing model too (HOS-609 final round, CR2)
        kind = "refused" if isinstance(e, UntrustedModel) else "unavailable"
        return Review([], "", 0.0, 0, 0, error=f"{kind}: {e}", extra={"models_called": []})
    for m in models:
        why = refusal(m)
        if why:
            return Review([], "", 0.0, 0, 0, error=f"refused: {why}", extra={"models_called": []})
    if cfg.hunters:
        return panel_review(cfg, diff_text, intent, already, paths)
    model = models[0]
    sent = {"models_called": [model]}
    if cfg.eyes == EYES_CODE_REVIEW:
        prompt = CODE_REVIEW_PROMPT
    else:
        prompt = build_prompt(cfg, diff_text, intent, already)
        if cfg.eyes == EYES_READ:
            prompt += "\n\n" + EYES_READ_NOTE
    t0 = time.monotonic()
    try:
        if cfg.eyes:
            code_review = cfg.eyes == EYES_CODE_REVIEW
            got = call_eyes(model, prompt, tree, tools=CODE_REVIEW_TOOLS if code_review else READ_TOOLS,
                            allowed=CODE_REVIEW_ALLOWED if code_review else (),
                            denied=CODE_REVIEW_DENIED if code_review else (), effort=cfg.effort, timeout=cfg.timeout)
            answer = got.text
            # What the first turn called and cost stays on the review whatever the second turn does
            # (review round 1, finding 1:7); an unknown price stays marked, a parse rejection included
            # (review round 4).
            sent = _account(sent, got.used, got.cost_usd)
            if code_review:
                # The prose review, then the same session asked for it as the findings object, with no tools.
                if not got.session:
                    # Finding 1:6: without the session a second turn starts fresh and restates no review.
                    raise RuntimeError(f"claude -p {model} (eyes) reported no session id, so its review "
                                       f"cannot be restated")
                ask = CODE_REVIEW_RESTATE + "\n\n" + output_instruction()
                prompt += "\n" + ask
                again = call_eyes(model, ask, tree, tools="", effort=CLAUDE_EFFORT, timeout=cfg.timeout,
                                  resume=got.session)
                answer = again.text
                sent = _account(sent, again.used, again.cost_usd)
        else:
            answer = call(model, prompt, max_tokens=cfg.max_tokens, timeout=cfg.timeout)
    except RuntimeError as e:
        if isinstance(e, EyesError):
            # The review fails either way; the error names and prices what the rejected response reported,
            # "unknown" where it could not be read (review round 3, accounting only).
            sent = _account(sent, e.used, e.cost_usd)
        kind = "refused" if isinstance(e, EyesUntrusted) else "transport"
        return Review([], "", time.monotonic() - t0, len(prompt), 0, error=f"{kind}: {e}", extra=sent)
    seconds = time.monotonic() - t0
    try:
        obj = parse_answer(answer)
    except (ValueError, json.JSONDecodeError) as e:
        return Review([], "", seconds, len(prompt), len(answer), error=f"parse: {e}", raw=answer, extra=sent)
    found, bad = [], 0
    shown, ambiguous = shown_labels(diff_text, paths)
    for f in obj["findings"]:
        c = _clean(f, shown, ambiguous) if isinstance(f, dict) else None
        if c:
            found.append(c)
        elif not (isinstance(f, dict) and str(f.get("severity") or "").lower() == "nit"):
            bad += 1
    if bad:
        # A blocking finding that names no file and line cannot be dropped as
        # if it were never raised: the answer is off contract (exit 3).
        return Review([], "", seconds, len(prompt), len(answer), raw=answer, extra=sent,
                      error=f"parse: {bad} finding(s) without a file and line, or not an object")
    nits = [f for f in found if f["severity"] == "nit"]
    kept = [f for f in found if f["severity"] != "nit"] + nits[:NIT_CAP]
    # The built-in /code-review is never shown the earlier findings, so it cannot vouch that one is
    # resolved: whatever "resolved" its answer carries is ignored (security review round 3, below the bar).
    resolved = None if cfg.eyes == EYES_CODE_REVIEW else obj.get("resolved")
    ids = sorted({str(x) for x in resolved}) if isinstance(resolved, list) else []
    return Review(kept, str(obj.get("summary") or ""), seconds, len(prompt), len(answer),
                  dropped_nits=max(0, len(nits) - NIT_CAP), raw=answer, extra={"resolved": ids, **sent})


# ============================================================
# The panel: several hunters, then a vote
# ============================================================

VERIFY = """You are verifying findings that other reviewers raised on a change. For each candidate, read the diff and decide:
- "real": true only if the defect exists as described and makes the code do the wrong thing (wrong result, crash, data loss, a security hole, a guard that does not refuse, a resource or process left behind). Style, naming, missing tests, missing documentation and a different taste are not real.
- "pre_existing": true if the defect was there before this change and the change neither introduced it nor made it reachable.
Judge against the stated intent: code that does what the intent says is not a defect.
Answer with ONE JSON object and nothing else, one verdict per candidate:
{"verdicts": [{"id": "C1", "real": true, "pre_existing": false, "why": "<one line>"}]}"""

NEAR = 3  # lines: two hunters' findings this close in one file are one candidate


def _dedup(ids) -> list[str]:
    """`ids` with each id kept at its first place."""
    return list(dict.fromkeys(ids))


def _same(a: dict, b: dict) -> bool:
    return a["file"] == b["file"] and a["line"] - NEAR <= b["end_line"] and b["line"] - NEAR <= a["end_line"]


def _verify(cfg: Config, diff_text: str, intent: str,
            cands: list[dict]) -> tuple[dict, int, int, str | None, str | None]:
    """One verifier's verdicts by candidate id, with prompt and answer sizes; an error string when it
    failed; and the id call() was entered with, None when it was refused before (HOS-604 review round 5, B1)."""
    lines = [VERIFY, "", "Stated intent of the change:", intent.strip() or "(none given)", "", "Candidates:"]
    lines += [f"- C{i} {label(c['file'])}:{c['line']}-{c['end_line']} [{c['severity']}] ({c['class']}) {c['title']}. "
              f"Failure: {c['failure']}" for i, c in enumerate(cands, 1)]
    prompt = "\n".join(lines + ["", "The diff, new-file line numbers at the left:", diff_text])
    # A verifier's id is resolved again here (astra-rules reads the newest
    # Astra), so it is checked again before anything is sent; a refusal is the
    # verifier's error, never a raise (HOS-604 review round 3, A6).
    try:
        model = cfg.model
    except ModelUnavailable as e:  # a missing model too (HOS-609 final round, CR2)
        kind = "refused" if isinstance(e, UntrustedModel) else "unavailable"
        return {}, len(prompt), 0, f"verifier {cfg.name} {kind}: {e}", None
    why = refusal(model)
    if why:
        return {}, len(prompt), 0, f"verifier {cfg.name} refused: {why}", None
    try:
        answer = call(model, prompt, max_tokens=cfg.max_tokens, timeout=cfg.timeout)
    except RuntimeError as e:
        return {}, len(prompt), 0, f"verifier {cfg.name} transport: {e}", model
    start, end = answer.find("{"), answer.rfind("}")
    try:
        obj = json.loads(answer[start:end + 1]) if 0 <= start < end else None
    except json.JSONDecodeError:
        obj = None
    if not isinstance(obj, dict) or not isinstance(obj.get("verdicts"), list):
        return {}, len(prompt), len(answer), f"verifier {cfg.name} parse: no verdicts object", model
    out = {str(v.get("id")): v for v in obj["verdicts"] if isinstance(v, dict)}
    # A missing or non-boolean verdict is no vote at all: counted either way it
    # would pass for agreement, so the verifier is treated as having failed.
    unanswered = [f"C{i}" for i in range(1, len(cands) + 1)
                  if not isinstance(out.get(f"C{i}", {}).get("real"), bool)]
    if unanswered:
        return out, len(prompt), len(answer), f"verifier {cfg.name} gave no verdict on {', '.join(unanswered)}", model
    return out, len(prompt), len(answer), None, model


def panel_review(cfg: Config, diff_text: str, intent: str, already: list[dict] | None = None,
                 paths: list[str] | None = None) -> Review:
    """Hunters in parallel, candidates merged, each bug or security candidate put to the vote.

    Fails closed: any hunter or verifier that errs makes the whole panel an
    error, because a vote with a missing voter is not the vote configured. A
    verifier that leaves a candidate without a boolean verdict has failed too,
    so an omission neither drops a finding nor confirms one.
    """
    t0 = time.monotonic()
    hunters = [CONFIGS[n] for n in cfg.hunters]
    with ThreadPoolExecutor(max_workers=len(hunters)) as pool:
        runs = list(pool.map(lambda h: review(h, diff_text, intent, already, paths), hunters))
    p_chars = sum(r.prompt_chars for r in runs)
    a_chars = sum(r.answer_chars for r in runs)
    raw = "\n".join(r.raw for r in runs)
    # Hunters in hunter config order, then verifiers in verifier config order,
    # whatever the thread timing: pool.map keeps input order (round 5, B1).
    called = _dedup(m for r in runs for m in r.extra.get("models_called") or [])
    bad = [f"hunter {h.name}: {r.error}" for h, r in zip(hunters, runs, strict=True) if r.error]
    if bad:
        return Review([], "", time.monotonic() - t0, p_chars, a_chars, error="; ".join(bad), raw=raw,
                      extra={"models_called": called})
    cands: list[dict] = []
    for h, r in zip(hunters, runs, strict=True):
        for f in r.findings:
            twin = next((c for c in cands if c["severity"] == f["severity"] and _same(c, f)), None)
            if twin:
                twin["found_by"].append(h.name)
            else:
                cands.append({**f, "found_by": [h.name]})
    nits = [c for c in cands if c["severity"] == "nit"]
    # Review round 11 (finding 3): a finding whose label named two stored paths is not put to the vote; it
    # stays a blocking bug that is not pre-existing, as `_clean` made it, until HELM dismisses it.
    # HOS-615 (HOS-608 index 15): kept apart from the vote's, so the summary and `rejected` count only the vote.
    unvoted: list[dict] = [{**c, "severity": "bug", "pre_existing": False} for c in cands
                           if c["severity"] != "nit" and "ambiguous_paths" in c]
    kept: list[dict] = []
    hard = [c for c in cands if c["severity"] != "nit" and "ambiguous_paths" not in c]
    if hard:
        voters = [CONFIGS[n] for n in cfg.verifiers]
        with ThreadPoolExecutor(max_workers=len(voters)) as pool:
            votes = list(pool.map(lambda v: _verify(v, diff_text, intent, hard), voters))
        p_chars += sum(v[1] for v in votes)
        a_chars += sum(v[2] for v in votes)
        called = _dedup([*called, *(v[4] for v in votes if v[4])])
        bad = [v[3] for v in votes if v[3]]
        if bad:
            return Review([], "", time.monotonic() - t0, p_chars, a_chars, error="; ".join(bad), raw=raw,
                          extra={"models_called": called})
        for i, c in enumerate(hard, 1):
            said = [v[0][f"C{i}"] for v in votes]
            real = [s for s in said if s["real"] is True]
            if len(real) >= cfg.quorum:
                pre = sum(1 for s in real if s.get("pre_existing") is True) * 2 > len(real)
                kept.append({**c, "pre_existing": pre, "votes": f"{len(real)}/{len(voters)}"})
    ids = [x for r in runs for x in r.extra.get("resolved", [])]
    resolved = sorted({x for x in ids if ids.count(x) * 2 > len(runs)})
    summary = (f"{len(hard)} candidate(s) from {len(hunters)} hunters, {len(kept)} kept by the vote "
               f"(quorum {cfg.quorum} of {len(cfg.verifiers)})"
               + (f"; {len(unvoted)} naming two stored paths kept without a vote." if unvoted else "."))
    return Review(unvoted + kept + nits[:NIT_CAP], summary, time.monotonic() - t0, p_chars, a_chars,
                  dropped_nits=max(0, len(nits) - NIT_CAP), raw=raw,
                  extra={"resolved": resolved, "candidates": len(hard), "rejected": len(hard) - len(kept),
                         "unvoted": len(unvoted), "models_called": called})


# ============================================================
# The prover: each blocking finding proved or refuted from the code (HOS-590)
# ============================================================

PROVE = """A reviewer raised the finding below on a change. Prove or refute it from the code. You are in a read-only copy of the change's NEW side, paths as in the diff, and Read, Grep and Glob are your tools: read the lines the finding names and whatever decides it (the callers, the definitions, the guard that would stop it).
- "proved": you traced it in the code: a concrete input or state reaches those lines and gives the wrong outcome the finding describes.
- "refuted": the code does not do that, something on the path prevents it, or the outcome is what the stated intent asks for. Style, naming, missing tests and missing documentation are refuted.
- "pre_existing": true when the defect was there before this change and the change neither introduced it nor made it reachable.
Your final message is ONE JSON object and nothing else:
{"verdict": "proved|refuted", "pre_existing": false, "evidence": "<the file:line and the step that decides it>"}"""

PROVE_WORKERS = 4
#: A citation in a verdict's evidence: a path and a line or range ("a.py:12", "scripts/x.py:3-9",
#: "Dockerfile:12"). No extension is required (round 2, finding 2:4); `_cited` is the gate.
_EVIDENCE = re.compile(r"(?<![\w./-])([\w./-]+):(\d+)(?:-(\d+))?")


def _cited(evidence: str, tree: Path) -> str | None:
    """Why `evidence` does not point at real code in the copy `tree`, or None.

    At least one citation, and every citation's path is a file inside the copy whose line (and range
    end) is within it (review round 2, finding 2:3). FOR THE EVAL SCORE ONLY (review round 3): the result
    is recorded on the finding as `prover_cited` and read by review-eval.py's after-prover columns; it
    gates nothing, because a prover verdict never removes or clears a finding."""
    cites = _EVIDENCE.findall(evidence)
    if not cites:
        return "no file:line citation"
    root = tree.resolve()
    for path, start, end in cites:
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return f"cites {path[:120]}, not a file in the review copy"
        data = target.read_bytes()
        lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        first, last = int(start), int(end or start)
        if not 1 <= first <= last <= lines:
            return f"cites {path[:120]}:{start}{'-' + end if end else ''}, outside its {lines} line(s)"
    return None


def _prove_one(prover: Config, model: str, f: dict, diff_text: str, intent: str,
               tree: Path) -> tuple[dict, int, int, list[str], float | None]:
    """(the annotation, prompt chars, answer chars, the model ids used, the API price of the call or None
    when unknown). The annotation is {"verdict": proved|refuted|no_verdict, "cited": bool, "note": str,
    and, for a verdict, "citations": the checked citations in full}.
    EyesUntrusted is raised: a trust failure fails the whole review (review round 1, finding 1:8)."""
    prompt = "\n".join([
        PROVE, "", "Stated intent of the change:", intent.strip() or "(none given)", "",
        f"Finding: {label(f['file'])}:{f['line']}-{f['end_line']} [{f['severity']}] ({label(f.get('class') or '')}) "
        f"{label(f.get('title') or '')}. Failure: {label(f.get('failure') or '')}",
        "", "The diff, new-file line numbers at the left:", diff_text])
    try:
        got = call_eyes(model, prompt, tree, tools=READ_TOOLS, effort=prover.effort, timeout=prover.timeout)
        answer, used = got.text, got.used
    except EyesUntrusted:
        raise  # review round 1, finding 1:8: a trust failure fails the whole review, in prove_findings
    except EyesError as e:
        return {"verdict": "no_verdict", "cited": False, "note": f"transport: {e}"}, len(prompt), 0, e.used, \
            e.cost_usd
    except RuntimeError as e:  # refused before any call (a non-Claude prover): nothing ran, nothing cost
        return {"verdict": "no_verdict", "cited": False, "note": f"transport: {e}"}, len(prompt), 0, [], 0.0
    start, end = answer.find("{"), answer.rfind("}")
    try:
        obj = json.loads(answer[start:end + 1]) if 0 <= start < end else None
    except ValueError:
        obj = None
    if not isinstance(obj, dict) or obj.get("verdict") not in ("proved", "refuted"):
        return ({"verdict": "no_verdict", "cited": False, "note": "parse: no proved or refuted verdict"},
                len(prompt), len(answer), used, got.cost_usd)
    evidence = obj.get("evidence")
    try:
        bad = _cited(evidence, tree) if isinstance(evidence, str) else "no evidence text"
    except (OSError, ValueError) as e:
        bad = f"the citation could not be checked ({type(e).__name__}: {e})"
    note = str(evidence).strip() if isinstance(evidence, str) else ""
    if bad:
        note = f"{note} [citation not checked out: {bad}]"
    # Review round 4: the citations `_cited` checked, in full, apart from the note the finding truncates.
    cites = [] if bad else [f"{p}:{s}" + (f"-{e}" if e else "") for p, s, e in _EVIDENCE.findall(evidence)]
    return ({"verdict": obj["verdict"], "cited": not bad, "note": note, "citations": cites},
            len(prompt), len(answer), used, got.cost_usd)


def prove_findings(prover: Config, r: Review, diff_text: str, intent: str, tree: Path) -> Review:
    """`r` with each blocking finding put to `prover`, one read-only child per finding, and ANNOTATED.

    Review round 3: the prover never removes, clears or downgrades a finding. Every finding of `r` is
    returned with its severity and `pre_existing` as raised, so every blocking finding stays blocking;
    each one put to the prover gains `prover_verdict` (proved, refuted or no_verdict), `prover_cited`
    (whether `_cited` found its citation in the copy), `prover_citations` (the citations it checked, in
    full; empty when they did not check out) and `prover_note` (its evidence, truncated). Those fields are
    for the eval (review-eval.py's after-prover columns) and for the reader; nothing that gates a merge
    reads them. Nits, pre-existing findings and a finding naming two stored paths are not put to it. A
    prover that cannot be resolved or is refused, a trust failure of any call, or a call that crashed
    makes the review an error, with every completed call's models and price on it.
    """
    t0 = time.monotonic()
    called = list(r.extra.get("models_called") or [])
    try:
        model = prover.model
    except ModelUnavailable as e:
        kind = "refused" if isinstance(e, UntrustedModel) else "unavailable"
        return Review([], "", r.seconds, r.prompt_chars, r.answer_chars, error=f"prover {prover.name} {kind}: {e}",
                      raw=r.raw, extra={"models_called": called})
    why = refusal(model)
    if why:
        return Review([], "", r.seconds, r.prompt_chars, r.answer_chars, error=f"prover {prover.name} refused: {why}",
                      raw=r.raw, extra={"models_called": called})
    hard = [f for f in r.findings if blocks(f) and "ambiguous_paths" not in f]
    if not hard:
        return Review(r.findings, r.summary, r.seconds, r.prompt_chars, r.answer_chars, error=None,
                      dropped_nits=r.dropped_nits, raw=r.raw,
                      extra={**r.extra, "proved": 0, "refuted": 0, "no_verdict": 0, "uncited": 0})
    with ThreadPoolExecutor(max_workers=min(PROVE_WORKERS, len(hard))) as pool:
        futures = [pool.submit(_prove_one, prover, model, f, diff_text, intent, tree) for f in hard]
    # Review round 2, finding 2:6: every call's result or exception is collected before any is raised, so
    # an error Review still carries the models and the price of the calls that completed.
    outcomes: list = []
    for fut in futures:
        try:
            outcomes.append(fut.result())
        except Exception as e:  # noqa: BLE001  kept, and made the review's error below with its siblings' results
            outcomes.append(e)
    done = [o for o in outcomes if not isinstance(o, BaseException)]
    failed = [o for o in outcomes if isinstance(o, BaseException)]
    extra = dict(r.extra)
    for v in done:
        extra = _account(extra, v[3], v[4])
    for e in failed:
        # A crash that is not an EyesError gave no response: what it ran and cost is unknown.
        extra = _account(extra, e.used, e.cost_usd) if isinstance(e, EyesError) else _account(extra, [UNKNOWN], None)
    seconds = r.seconds + time.monotonic() - t0
    prompt_chars, answer_chars = r.prompt_chars + sum(v[1] for v in done), r.answer_chars + sum(v[2] for v in done)
    if failed:
        untrusted = [e for e in failed if isinstance(e, EyesUntrusted)]
        first = (untrusted or failed)[0]
        kind = "refused" if untrusted else "failed"
        return Review([], "", seconds, prompt_chars, answer_chars,
                      error=f"prover {prover.name} {kind}: {type(first).__name__}: {first}"[:600], raw=r.raw,
                      extra=extra)
    outcome = {id(f): v for f, v in zip(hard, done, strict=True)}
    annotated: list[dict] = []
    counts = {"proved": 0, "refuted": 0, "no_verdict": 0, "uncited": 0}
    for f in r.findings:
        v = outcome.get(id(f))
        if v is None:
            annotated.append(f)
            continue
        note = v[0]
        counts[note["verdict"]] += 1
        if note["verdict"] != "no_verdict" and not note["cited"]:
            counts["uncited"] += 1
        annotated.append({**f, "prover_verdict": note["verdict"], "prover_cited": bool(note["cited"]),
                          "prover_citations": list(note.get("citations") or []),
                          "prover_note": label(note["note"])[:400]})
    summary = (f"{r.summary} | prover {prover.name} (annotation only, nothing removed): {counts['proved']} proved, "
               f"{counts['refuted']} refuted, {counts['no_verdict']} no verdict of {len(hard)}; "
               f"{counts['uncited']} verdict(s) whose citation did not check out")
    return Review(annotated, summary, seconds, prompt_chars, answer_chars, error=None, dropped_nits=r.dropped_nits,
                  raw=r.raw, extra={**extra, **counts})


def est_tokens(chars: int) -> int:
    """A token ESTIMATE at four characters a token; the proxy reports no usage to this seam."""
    return round(chars / 4)


# ============================================================
# Summary, count first
# ============================================================


def summary_lines(findings: list[dict], dropped_nits: int = 0, cleared=None) -> list[str]:
    """The count-first summary both CLIs print.

    `cleared(f)`, when given, says a blocking finding no longer blocks for a
    dismissal HELM recorded (review round 4, C3): it is left out of the count
    and tagged "dismissed" in the list, so the head line agrees with the gate.
    """
    gone = [f for f in findings if blocks(f) and cleared is not None and cleared(f)]
    block = [f for f in findings if blocks(f) and f not in gone]
    old = [f for f in findings if f["severity"] in BLOCKING and f.get("pre_existing")]
    nits = [f for f in findings if f["severity"] == "nit"]
    if not block:
        head = f"0 findings need fixing. Nothing blocks the merge. ({len(nits)} nit(s))"
    else:
        bugs = sum(1 for f in block if f["severity"] == "bug")
        sec = len(block) - bugs
        head = f"{len(block)} finding(s) need fixing before merge ({bugs} bug, {sec} security); {len(nits)} nit(s)."
    if old:
        head += f" {len(old)} pre-existing defect(s) reported, not blocking."
    if gone:
        head += f" {len(gone)} blocking finding(s) dismissed by HELM, not blocking."
    lines = [head]
    classes = sorted({label(f["class"]) for f in block if f.get("class")})
    if classes:
        lines.append("Fix each class wherever it occurs in the change, not only at the line named: "
                     + "; ".join(classes))
    if dropped_nits:
        lines.append(f"({dropped_nits} further nit(s) dropped by the cap of {NIT_CAP})")
    order = {s: i for i, s in enumerate(("security", "bug", "nit"))}
    for f in sorted(findings, key=lambda f: (bool(f.get("pre_existing")), order[f["severity"]], f["file"], f["line"])):
        loc = f"{label(f['file'])}:{f['line']}" + (f"-{f['end_line']}" if f["end_line"] != f["line"] else "")
        # HOS-608 (index 4): the reviewer's words through `label`, for a round stored before `_clean` did it.
        cls = f" ({label(f['class'])})" if f.get("class") else ""
        if f.get("class") == OTHER_CLASS and f.get("detail"):
            # HOS-598: an off-list class keeps the reviewer's words in `detail`; show them.
            cls = f" ({OTHER_CLASS}: {label(f['detail'])})"
        tag = f["severity"] + (", pre-existing" if f.get("pre_existing") else "") + (", dismissed" if f in gone else "")
        votes = f" votes {f['votes']}" if f.get("votes") else ""
        lines.append(f"  {loc} [{tag}]{cls}{votes} {label(f['title'])}")
        if f.get("failure"):
            lines.append(f"      failure: {label(f['failure'])}")
        if f.get("prover_verdict"):
            # HOS-590: the prover's annotation; it changes nothing about the finding (review round 3).
            cited = "" if f.get("prover_cited") or f["prover_verdict"] == "no_verdict" else ", citation unchecked"
            lines.append(f"      prover: {label(f['prover_verdict'])}{cited}: {label(f.get('prover_note') or '')}")
    return lines
