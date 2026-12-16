#!/usr/bin/env python3
"""apply-wizard-answers.py -- sole writer for setup wizard state and output files.

The full contract is section 8 of the 2026-04-24 setup-wizard design spec, in
the data repository under the registry name `spec-docs`.

Where answers land. A rich answer renders into the data record its `output`
names. A placeholder answer substitutes its `{TOKEN}` into every file its
`files` entries name: a glob is matched under the workspace root, and an entry
spelled as a data-registry name (`business-info`) is that record in the data
repository. A placeholder or list answer, or a skipped one, re-renders from its
template every answered rich record its `files` name, and substitutes its
`{TOKEN}` only into the rest. A rich record rendered after such an answer is
substituted with it too, so the order in which questions are answered does not
matter. In a rendered record, an unanswered, skipped or empty placeholder or
list reads `not set yet` in place of its `{TOKEN}`.

Coverage: none live since the 2026-09-21 test-suite split. The contract in that
spec is still the contract; nothing fails when this file stops keeping it.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import yaml
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The `.env` grammar, shared with every other reader and writer of that file.
# This module is a WRITER, and a writer that cannot recognise the line a reader
# reads appends a duplicate instead of replacing it. `parse_env_line` is pure
# (no path resolution, no I/O), so importing it resolves nothing outside the
# workspace this script was pointed at.
from scripts.utils.paths import parse_env_line, read_env_value  # noqa: E402

# The one `.env` writer, shared with `scripts/heading-secrets.py` since
# 2026-11-01 (HOS-302). It lived here until then; its history is in its comments.
from scripts.utils.env_file import is_valid_env_var_name, upsert_env_value  # noqa: E402

# The workspace's one definition of a word (`.claude/rules/hidden-chars.md`).
# `_display_value` counted `len(draft.split())`, which has no alnum filter, so
# every bare `-` bullet, `|` table rule and `---` separator in an approved draft
# counted as a word. MEASURED 2026-08-30 on `"- \n- \n- \nalpha beta"`: 5 by the
# old count, 2 by this one. The figure is a display label only, so nothing
# downstream moves - see the comment at its call site.
from scripts.utils.sanitize_text import word_count  # noqa: E402
from scripts.utils import install_answers  # noqa: E402 - the one accessor of the intake's answers (HOS-312)

# ============================================================
# Constants / Exit Codes
# ============================================================
EXIT_OK = 0
EXIT_SCHEMA_ERROR = 1
EXIT_FILE_WRITE_ERROR = 2
EXIT_CEO_MASTER_WITHOUT_FORCE = 4
EXIT_UNKNOWN_ID = 5  # user asked for a question id that is not in the bank


# ============================================================
# Schema & Path Resolution
# ============================================================
class SchemaError(Exception):
    """Raised when workspace identity or question bank is malformed."""


# `exec-workspace` left on 2026-09-25 with the executive workspace model; an
# identity file still carrying it is now an unknown type and refuses.
VALID_IDENTITY_TYPES = {"ceo-master"}

QUESTIONS_REL_PATH = Path("config") / "wizard-questions.yaml"
ANSWERS_REL_PATH = Path(".setup") / "answers.json"
LOG_REL_PATH = Path(".setup") / "wizard.log"


def _read_text(path: Path) -> str:
    """Read UTF-8, and turn a decode failure into this file's own error type.

    `UnicodeDecodeError` subclasses `ValueError`, NOT `OSError`. Every read site
    here sat under a handler chain of `SchemaError` / `StateWriteError` /
    `OSError` (`main`) or `(SchemaError, OSError, KeyError)` (`cmd_all`'s
    planner), so not one of them saw it: a `.env`, a template, a question bank
    or a rendered output holding a single non-UTF-8 byte produced a raw
    traceback, including out of the read-only `--all --check`. The file already
    stated the intended convention in three places -- `load_answers` catches
    `UnicodeDecodeError` explicitly, `_apply_placeholder_substitution` guards
    its read, and `main`'s comments call a traceback the thing they exist to
    prevent -- so the read sites were inconsistent with the script's own
    contract rather than expressing a different one.

    The path goes in the message. `UnicodeDecodeError` carries the codec, the
    byte and its offset and never the file it came from, so the bare error told
    the operator a byte was bad and not which of the workspace's files to open.
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise SchemaError(
            f"{path} is not valid UTF-8 ({e.reason} at byte {e.start}). "
            f"The wizard reads and writes UTF-8 text only."
        ) from e


def _text_or_none(path: Path) -> str | None:
    """The file's text, or None when it cannot be compared as text.

    For the two "is the file already what we would write?" comparisons. An
    undecodable or unreadable file is not equal to the rendered text, so None
    is the honest answer and the caller proceeds to write. Mirrors the
    `(UnicodeDecodeError, PermissionError)` guard `_apply_placeholder_substitution`
    already uses, rather than inventing a second convention beside it.
    """
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, PermissionError):
        return None


def _git_rel(workspace_root: Path, path: Path) -> str:
    """A workspace-relative path spelled the way git spells one.

    Two corrections to `str(path.relative_to(workspace_root))`, and `cmd_reset`
    used that form on both sides of its conversation with git.

    Forward slashes. `str()` on a `WindowsPath` gives backslashes; `git status
    --porcelain` reports forward slashes on every platform. The dirty check
    compared `docs\\setup.md` against git's `docs/setup.md`, so on Windows every
    file the wizard had just written failed the "is this ours?" filter and was
    reported as foreign uncommitted work. `--reset` without `--force` therefore
    refused in exactly the state the wizard creates -- the same always-failing
    gate the comment above that check says was fixed on 2026-08-23, reached
    again through the path separator. Windows is supported here; the `icacls`
    branch in `scripts/utils/env_file.py` exists for it.

    Resolved, not lexical. `_resolve_output_path` returns the UNRESOLVED join,
    so a bank output of `docs/../notes.md` stays `docs/../notes.md` through
    `relative_to`, on Linux too.

    The second consumer is why this matters beyond a refusal. The revert loop
    feeds `rel` to `git ls-files --error-unmatch` and treats a non-zero exit as
    "untracked", whose branch is `path.unlink()`. A spelling git will not match
    does not merely mis-report: it routes a TRACKED file, which `git checkout
    --` would have restored, into the delete branch instead, under a help line
    reading "Revert touched files to git-index state".
    """
    return path.resolve().relative_to(workspace_root.resolve()).as_posix()


def _require_inside(workspace_root: Path, candidate: Path, described: str) -> Path:
    """Return `candidate`, or raise SchemaError when it leaves the workspace.

    One definition for the invariant the file states twice in prose: "A question
    bank may not reach past the workspace root." It was enforced on the glob
    targets and on the rich OUTPUT path, and the two enforcements were separate
    copies of the same four lines, which is how the third site (the template
    READ) came to have none at all.
    """
    try:
        candidate.resolve().relative_to(workspace_root.resolve())
    except ValueError:
        raise SchemaError(
            f"{described} resolves outside the workspace at {workspace_root}. "
            f"A question bank may not reach past the workspace root."
        ) from None
    return candidate


def resolve_read_path(workspace_root: Path, rel_path) -> Path:
    """Resolve a read-only config/template path inside the workspace.

    config/ and wizard-templates/ sit at the workspace root, the only answer.

    Containment applies to the READ side too. `target.template` reaches this
    function straight from the bank, and both branches selected purely on
    `.exists()`, so `template: "../../etc/hostname"` was read and RENDERED INTO
    the output document -- an arbitrary host file copied into a workspace file,
    through the one path the sibling checks had been written for and did not
    cover. An absolute `rel_path` was the same hole by a shorter route:
    `workspace_root / "/etc/hostname"` discards the root entirely.
    """
    rel = Path(rel_path)
    return _require_inside(workspace_root, workspace_root / rel,
                           f"the path {str(rel_path)!r}")
SCHEMA_VERSION = 1
VALID_TYPES = {"placeholder", "rich", "secret", "list"}
# All fields the loader will accept silently. Fields outside this set trigger a
# stderr warning (not a failure) so typos like `requird` surface early.
# `audience` is still accepted and ignored: every clone the wizard runs in is a
# public one, so the field had a single value and filtered nothing.
ALLOWED_QUESTION_FIELDS = {
    "id", "audience", "type", "required", "prompt", "example", "target",
    "help", "depends_on",
}

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules",
             ".sessions", ".setup", ".sentinel"}
PROCESSABLE_EXTENSIONS = {".md", ".py", ".yaml", ".yml", ".json", ".txt", ".html", ".tmpl"}

_PLACEHOLDER_TOKEN_RE = re.compile(r"\{[A-Z_][A-Z0-9_]*\}")

_VAR_RE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")
# Intentional subset: no nested {% if %}. Non-greedy match terminates at the
# FIRST {% endif %}, so `{% if a %}{% if b %}x{% endif %}{% endif %}` would close
# the inner if and leave the outer endif as literal text. For nested conditions,
# restructure the template. The shipped templates do not use nesting.
_IF_BLOCK_RE = re.compile(
    r"\{%\s*if\s+([a-z_][a-z0-9_]*)\s*%\}(.*?)\{%\s*endif\s*%\}",
    re.DOTALL,
)


def is_ceo_master(workspace_root: Path) -> bool:
    """True when .workspace-identity.json marks the operator's own workspace.

    Absent means a public clone, the only place the wizard runs.
    Raises SchemaError on malformed JSON or unknown 'type' value.
    """
    identity_path = workspace_root / ".workspace-identity.json"
    if not identity_path.exists():
        return False
    try:
        data = json.loads(_read_text(identity_path))
    except json.JSONDecodeError as e:
        raise SchemaError(f".workspace-identity.json is malformed: {e}") from e
    if not isinstance(data, dict):
        # json.loads accepts any JSON value. `[]`, `"x"` and `42` all parse,
        # and `data.get` then raised AttributeError -- a traceback, not the
        # SchemaError this docstring promises. load_answers already checks.
        raise SchemaError(
            f".workspace-identity.json holds a {type(data).__name__}, not an "
            f"object."
        )
    type_ = data.get("type")
    if type_ not in VALID_IDENTITY_TYPES:
        raise SchemaError(
            f".workspace-identity.json has unknown type {type_!r}. "
            f"Expected one of {VALID_IDENTITY_TYPES}."
        )
    return True


# ============================================================
# State / Answer Persistence
# ============================================================
# What each question type needs inside `target`. Validated at LOAD time, so a
# malformed bank fails once with the question id, instead of reaching
# `cmd_question` and raising a bare KeyError from an index expression. Only
# `target`'s EXISTENCE was checked until 2026-08-23; `cmd_all` already caught
# KeyError while planning, which is what showed the gap was unintended.
_TARGET_FIELDS = {
    "placeholder": ("files", "placeholder"),
    "list": ("files", "placeholder"),
    "rich": ("template", "output"),
    "secret": ("env_var",),
}


def _validate_target(q: dict) -> None:
    target = q["target"]
    if not isinstance(target, dict):
        raise SchemaError(
            f"Question {q['id']!r}: target must be a mapping, not "
            f"{type(target).__name__}")
    for field in _TARGET_FIELDS.get(q["type"], ()):
        if field not in target:
            raise SchemaError(
                f"Question {q['id']!r} is type {q['type']!r} and its target is "
                f"missing {field!r}")


def load_questions(workspace_root: Path) -> list[dict]:
    """Load and validate config/wizard-questions.yaml. Raise SchemaError on problems."""
    path = resolve_read_path(workspace_root, QUESTIONS_REL_PATH)
    if not path.exists():
        raise SchemaError(f"Question bank not found: {path}")
    try:
        data = yaml.safe_load(_read_text(path))
    except yaml.YAMLError as e:
        raise SchemaError(f"Question bank YAML parse error: {e}") from e
    if not isinstance(data, list):
        raise SchemaError("Question bank must be a YAML list")
    ids_seen: set[str] = set()
    for i, q in enumerate(data):
        if not isinstance(q, dict):
            raise SchemaError(f"Question #{i} is not a mapping")
        for field in ("id", "type", "required", "prompt", "example", "target"):
            if field not in q:
                raise SchemaError(f"Question #{i} missing field {field!r}")
        if q["id"] in ids_seen:
            raise SchemaError(f"duplicate question id: {q['id']!r}")
        ids_seen.add(q["id"])
        if q["type"] not in VALID_TYPES:
            raise SchemaError(f"Question {q['id']!r} has invalid type {q['type']!r}")
        _validate_target(q)
        if "depends_on" in q:
            dep = q["depends_on"]
            if not isinstance(dep, dict) or "question" not in dep or "equals" not in dep:
                raise SchemaError(
                    f"Question {q['id']!r}: depends_on must be a dict with 'question' and 'equals'"
                )
            if not isinstance(dep["question"], str):
                raise SchemaError(
                    f"Question {q['id']!r}: depends_on.question must be a string"
                )
        # Warn on unknown top-level fields (catches typos like `requird`).
        unknown = set(q.keys()) - ALLOWED_QUESTION_FIELDS
        if unknown:
            sys.stderr.write(
                f"WARNING: question {q['id']!r} has unknown field(s): {sorted(unknown)}\n"
            )
    # Second pass: verify every depends_on references an existing id (bank is fully loaded now).
    bank_ids = ids_seen
    for q in data:
        if "depends_on" in q and q["depends_on"]["question"] not in bank_ids:
            raise SchemaError(
                f"Question {q['id']!r}: depends_on parent {q['depends_on']['question']!r} not in bank"
            )
    return data


def load_answers(workspace_root: Path) -> dict:
    """Return the answers.json state dict. Returns an empty skeleton if missing."""
    path = workspace_root / ANSWERS_REL_PATH
    if not path.exists():
        return {
            "schema_version": SCHEMA_VERSION,
            "started_at": None,
            "last_updated": None,
            "applied_at": None,
            "answers": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        # The schema check below already raises SchemaError; this one did not,
        # so every subcommand died with a raw JSONDecodeError instead.
        raise SchemaError(f"cannot read answers.json at {path}: {e}") from e
    if not isinstance(data, dict):
        raise SchemaError(
            f"answers.json at {path} is a {type(data).__name__}, not an object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError(
            f"answers.json schema_version {data.get('schema_version')} "
            f"incompatible with expected {SCHEMA_VERSION}"
        )
    return data


class StateWriteError(RuntimeError):
    """The workspace was modified and the answer could not be recorded."""


def save_answers(workspace_root: Path, state: dict) -> None:
    """Atomic write of state dict to .setup/answers.json.

    Raises StateWriteError on any OS failure. Every caller in `cmd_question`
    modifies the workspace FIRST and saves afterwards, so a raw OSError here
    left the files changed, the answer unrecorded, and `--status` none the
    wiser -- reported as a traceback rather than as the divergence it is.
    """
    setup_dir = workspace_root / ".setup"
    setup_dir.mkdir(exist_ok=True)
    path = setup_dir / "answers.json"
    tmp = path.with_suffix(".json.tmp")
    state["last_updated"] = _now_iso()
    if state.get("started_at") is None:
        state["started_at"] = state["last_updated"]
    try:
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False),
                       encoding="utf-8")
    except OSError as e:
        raise StateWriteError(
            f"the workspace was modified but the answer could not be recorded "
            f"to {path}: {e}. Re-run with --status to see what is out of sync."
        ) from e
    # Mode BEFORE the replace, the same order `.env` uses: chmod after
    # os.replace leaves a window where the new file carries umask defaults.
    # This file holds the last four characters of every secret plus every other
    # answer, and it is exactly the state file that reaches a backup or a sync.
    # A filesystem without POSIX modes cannot honour this and that is not fatal;
    # the write itself below is.
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    try:
        os.replace(tmp, path)
    except OSError as e:
        raise StateWriteError(
            f"the workspace was modified but the answer could not be recorded "
            f"to {path}: {e}. Re-run with --status to see what is out of sync."
        ) from e


def _record_created(state: dict, workspace_root: Path, path: Path) -> None:
    """Remember in `state` that this script created `path`, for `--reset` (HOS-574).

    Kept as workspace-relative paths under `created_files`. A path outside the
    workspace is a record in the data repository, which a reset never deletes,
    and is not recorded.
    """
    try:
        rel = _git_rel(workspace_root, path)
    except ValueError:
        return
    created = state.setdefault("created_files", [])
    if rel not in created:
        created.append(rel)


# ============================================================
# Helpers / Utilities
# ============================================================
def _now_iso() -> str:
    """ISO 8601 with timezone offset for timestamps in answers.json."""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _iso_after(a: str, b: str) -> bool:
    """True when timestamp `a` is strictly later than `b`.

    Falls back to the string compare when either side will not parse, which is
    what the caller did for both sides before 2026-08-23. A stale reading is
    better than a crash in a status command.
    """
    try:
        return datetime.fromisoformat(a) > datetime.fromisoformat(b)
    except (TypeError, ValueError):
        return a > b


def _template_context(answers: dict) -> dict:
    """The `{{ }}` variables a rich template may read, with secrets left out.

    ONE implementation because there were two, byte for byte, in `cmd_question`
    and `_plan_question`, and a fix landing in one of two copies is a shape this
    repository keeps finding.

    A secret answer written before 2026-11-01 (HOS-302) is stored under `value`
    as a masked stub, and that stub carries the credential's REAL last four
    characters; a newer one carries no value at all. Copying it into the
    render context put those four into the rendered document under the secret's
    own question id, and unlike `.env` that document is a tracked file that gets
    committed and pushed. Reaching it needs only a question bank whose secret id
    matches the `{{ }}` variable grammar and a template that names it; nothing
    forbade either.

    `env_written` is the marker, not the question's declared type, because that
    key is written by exactly one place - the secret branch of `cmd_question` -
    and it is on the answer itself, so neither caller has to carry the bank in
    to ask.
    """
    ctx = {"generated_date": datetime.now().astimezone().date().isoformat()}
    for aid, aentry in answers.items():
        if aentry.get("env_written"):
            continue
        if isinstance(aentry.get("value"), str):
            ctx[aid] = aentry["value"].strip()
        if aentry.get("draft"):
            ctx[f"{aid}_draft"] = aentry["draft"]
    return ctx


def _unquote_porcelain_path(raw: str) -> str:
    """One path out of `git status --porcelain`, with git's C quoting undone.

    With `core.quotepath` at its default of true, git wraps any path holding a
    non-ASCII byte, a quote, a backslash or a control character in double quotes
    and escapes the contents C-style, so `docs/cafe.md` with an accented `e`
    arrives as `"docs/caf\\303\\251.md"`. `cmd_reset` compares these against
    `_git_rel` spellings, which are ordinary text.

    Stripping the quotes and stopping there is what this did until 2026-09-02:
    the octal escapes survived, so the compare could never match, a file the
    wizard itself had written was classified as somebody else's uncommitted
    work, and `--reset` refused. That is the always-failing gate the comment in
    `cmd_reset` says was fixed once already, reached through quoting instead of
    through separators.

    `unicode_escape` decodes the C escapes to one Python character per byte,
    which is why the round trip through latin-1 is there: it turns those back
    into the original bytes, and git's bytes are UTF-8. An unquoted path is
    returned untouched, and a path that will not decode is returned as it
    arrived rather than raising - a wrong compare here refuses a reset, and a
    traceback loses one.
    """
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    try:
        return (raw[1:-1]
                .encode("utf-8")
                .decode("unicode_escape")
                .encode("latin-1")
                .decode("utf-8"))
    except (UnicodeDecodeError, UnicodeEncodeError):
        return raw


def _is_valid_env_var_name(name: str) -> bool:
    return is_valid_env_var_name(name)


def _placeholder_env(q: dict, value) -> tuple[str, str] | None:
    """The `.env` line a placeholder answer also writes, as (name, value), or None.

    A placeholder target may carry an optional `env_var`, whose value must be
    a time zone `zoneinfo` accepts; no question uses it now. `company_timezone`
    wrote HEADING_OS_TZ until the installer's intake took that answer over
    (HOS-312), so its `env_var` line left config/wizard-questions.yaml. The zone is stripped
    first and the stripped name is what is validated and returned, never the
    raw answer (HOS-309 review round 1). Raises SchemaError before anything is
    written, so a refused answer writes neither `.env` nor a file.
    """
    env_var = q["target"].get("env_var") if q["type"] == "placeholder" else None
    if env_var is None:
        return None
    if not isinstance(env_var, str) or not _is_valid_env_var_name(env_var):
        raise SchemaError(f"Question {q['id']!r}: invalid env_var name {env_var!r}")
    zone = value.strip() if isinstance(value, str) else value
    try:
        if not zone:
            raise ValueError("empty")
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        raise SchemaError(f"{value!r} is not a time zone name (IANA, for example Europe/Berlin); "
                          "nothing was written") from None
    return env_var, zone


def _log(workspace_root: Path, message: str) -> None:
    """Append one diary line. A failure here reports itself and nothing else.

    The single caller is the secret branch, which logs AFTER `.env` is written
    and the answer is durably saved, and one line before it prints its success
    JSON. An OSError out of here -- `.setup/wizard.log` existing as a directory
    is enough -- reached `main`'s OSError handler, which printed "Some workspace
    files may already have been changed while the answer went unrecorded" and
    returned EXIT_FILE_WRITE_ERROR. Every part of that was false: the `.env` was
    written, the answer WAS recorded, and the caller reads the exit code and the
    absent JSON as a failure, so it may prompt for the same secret again.

    A diary that cannot be written is worth a warning, never a verdict on the
    operation it was describing.
    """
    log_path = workspace_root / LOG_REL_PATH
    try:
        log_path.parent.mkdir(exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"{_now_iso()} {message}\n")
    except OSError as e:
        print(f"WARNING: could not append to {log_path}: {e}", file=sys.stderr)
        return
    # The same mode `.env` and `answers.json` get, and it was missed when they
    # got it on 2026-08-23. This diary sits in `.setup/` beside `answers.json`
    # and its only caller is the secret branch: every line names an environment
    # variable that holds a credential on this machine, and the length of that
    # credential. That is a shopping list for anyone who can read the file, and
    # it was landing at umask defaults -- commonly 0644 -- while its neighbour
    # holding the same class of residue was 0600. Best-effort, like the other
    # two: a filesystem without POSIX modes cannot honour it and that is not
    # fatal to a diary line.
    with contextlib.suppress(OSError):
        os.chmod(log_path, 0o600)


def _iter_matching_files(workspace_root: Path, globs: list[str]):
    """Yield files matching any glob, honoring SKIP_DIRS and PROCESSABLE_EXTENSIONS."""
    files, _ = _collect_matching_files(workspace_root, globs)
    yield from files


#: A rich `output`, or a placeholder/list `files` entry, spelled as a
#: data-registry name (`personal-info`) rather than a workspace-relative path or
#: glob. A path always carries a `/` or a suffix; a name carries neither
#: (HOS-234: the engine names data addresses, never spells them).
_REGISTRY_NAME_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def _is_registry_output(out_rel: str) -> bool:
    return bool(_REGISTRY_NAME_RE.fullmatch(out_rel))


def _resolve_output_path(workspace_root: Path, out_rel: str) -> Path:
    """A rich question's output path, proven to stay inside its root.

    `_collect_matching_files` enforces containment for glob targets with a
    comment stating the invariant: "A question bank may not reach past the
    workspace root." The rich `output` path had no equivalent,
    so `../../tmp/escape.md` was written to, and `--reset` then DELETED it.

    A registry name resolves through `data_path()` into the data repository
    and is held inside the data root instead. With no data repository (demo
    mode) it refuses rather than writing a private record into the engine.
    """
    if _is_registry_output(out_rel):
        return _resolve_record(out_rel, f"the rich output {out_rel!r}")
    return _require_inside(workspace_root, workspace_root / out_rel,
                           f"the rich output {out_rel!r}")


def _resolve_record(name: str, described: str) -> Path:
    """A data-registry name as a path held inside the writable data root.

    With no data repository (demo mode) it refuses rather than writing a
    private record into the engine.
    """
    from scripts.utils.data_path import DataPathError, data_path
    from scripts.utils.paths import DataRootError, require_writable_data_root
    try:
        data_root = require_writable_data_root()
        target = data_path(name)  # leak-guard: ok (a name from the question bank; the registry refuses one it does not name)
    except (DataRootError, DataPathError) as e:
        raise SchemaError(f"{described} names a data address that cannot be "
                          f"resolved: {e}") from e
    return _require_inside(data_root, target, described)


def _answered_token_mapping(bank: list[dict], answers: dict, workspace_root: Path) -> dict:
    """Every `{TOKEN}` a placeholder or list question fills, whatever its status.

    Applied to a rich record as it is rendered, so a record written after its
    placeholders were answered carries their values rather than the bare tokens.
    Every placeholder and list question in the bank is mapped. Answered, a
    placeholder maps to `_placeholder_text` of its value and a list to its items
    joined by `_list_text`; skipped, pending or absent, either maps to `NOT_SET`,
    so the record never shows its token. Rich and secret questions map nothing.

    `{TIMEZONE}`, when no question maps it, is the installer's intake answer
    HEADING_OS_TZ read from the workspace's own `.env` (never the process
    environment), else `UTC` (HOS-312: the wizard no longer asks for it).
    """
    mapping: dict = {}
    for q in bank:
        if q["type"] not in ("list", "placeholder"):
            continue
        entry = answers.get(q["id"]) or {}
        if entry.get("status") != "answered":
            mapping[q["target"]["placeholder"]] = NOT_SET
        elif q["type"] == "list":
            mapping[q["target"]["placeholder"]] = _list_text(entry.get("value"))
        else:
            mapping[q["target"]["placeholder"]] = _placeholder_text(entry.get("value"))
    mapping.setdefault("{TIMEZONE}", install_answers.timezone(workspace_root, environ=False) or "UTC")
    _reject_token_values(mapping)
    return mapping


#: What a list or placeholder question's token reads when the question is
#: skipped, unanswered or empty, in place of the bare `{TOKEN}` (HOS-323,
#: HOS-327).
NOT_SET = "not set yet"


def _list_text(value) -> str:
    """A list answer as one line: items stripped, empties dropped, `", "` joined."""
    if not isinstance(value, list):
        return NOT_SET
    items = [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return ", ".join(items) if items else NOT_SET


def _placeholder_text(value) -> str:
    """A placeholder answer stripped, or `NOT_SET` when empty or not a string."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return NOT_SET


def _rerender_records(workspace_root: Path, q: dict, answers: dict,
                      bank: list[dict]) -> tuple[int, set]:
    """Re-render every answered rich record a list or placeholder question's `files` name.

    A rendered record no longer holds the list's token once filled, so a later
    list answer or skip could not reach it by substitution; rendering it again
    from its template can. Returns (records written, every record path rendered,
    written or already equal).
    """
    written = 0
    rendered_paths: set = set()
    for rq in bank:
        if rq["type"] != "rich" or rq["target"]["output"] not in q["target"]["files"]:
            continue
        rentry = answers.get(rq["id"]) or {}
        if rentry.get("status") != "answered":
            continue
        for _, out_path, rendered in _plan_question(workspace_root, rq, rentry,
                                                    answers, bank):
            rendered_paths.add(out_path)
            if out_path.exists() and _text_or_none(out_path) == rendered:
                continue
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            # See `_apply_placeholder_substitution` for why the finally is here.
            try:
                tmp.write_text(rendered, encoding="utf-8")
                os.replace(tmp, out_path)
            finally:
                tmp.unlink(missing_ok=True)
            written += 1
    return written, rendered_paths


def _substitute(text: str, mapping: dict) -> str:
    for placeholder, value in mapping.items():
        text = text.replace(placeholder, value)
    return text


def _collect_matching_files(workspace_root: Path, globs: list[str]) -> tuple[list[Path], int]:
    """Return (files, skipped_count).

    skipped_count counts files that matched the glob but were excluded by
    SKIP_DIRS or PROCESSABLE_EXTENSIONS, and named records not written yet.
    Reported as `files_skipped` in the apply-script result JSON per spec
    section 8.2 step 10.

    An entry spelled as a data-registry name is that record in the data
    repository, held inside the data root by `_resolve_record`.
    """
    files: list[Path] = []
    skipped = 0
    seen: set = set()
    for pattern in globs:
        if _is_registry_output(pattern):
            record = _resolve_record(pattern, f"the record {pattern!r}")
            if not record.is_file():
                skipped += 1
            elif record not in seen:
                seen.add(record)
                files.append(record)
            continue
        for path in workspace_root.glob(pattern):
            if not path.is_file():
                continue
            if path in seen:
                continue
            seen.add(path)
            # Containment, stated. A bank glob containing `..` matches outside
            # the workspace, and the only thing that stopped the substitution
            # engine rewriting those files was `relative_to` raising an
            # UNCAUGHT ValueError two lines down -- an accident, not a check.
            try:
                rel = path.resolve().relative_to(workspace_root.resolve())
            except ValueError:
                raise SchemaError(
                    f"the glob {pattern!r} matched {path}, which is outside the "
                    f"workspace at {workspace_root}. A question bank may not "
                    f"reach past the workspace root."
                ) from None
            if any(part in SKIP_DIRS for part in rel.parts):
                skipped += 1
                continue
            if path.suffix.lower() not in PROCESSABLE_EXTENSIONS:
                skipped += 1
                continue
            files.append(path)
    return files, skipped


def _reject_token_values(mapping: dict) -> None:
    """Refuse an answer that carries a placeholder token, anywhere in it.

    `search`, not `fullmatch`. The guard rejected an answer that IS a token and
    passed one that merely CONTAINS one, and the contained case is the one that
    diverges. `--question` applies a single question's mapping, so `"see {B} for
    details"` lands verbatim; `--all` merges every answered question's mapping
    per file and applies them in sequence, so question B's `str.replace` then
    rewrites the text question A's answer had just inserted. The same answers
    produce two different files depending on which command wrote them, and the
    re-apply path reports success either way.

    Refusing is the fix rather than one simultaneous pass, because the single-
    question path stays order-dependent whichever way `--all` behaves: answer A
    before B and the token is substituted later, answer B before A and it
    survives as literal text. There is no application order that makes an answer
    containing a live token mean one thing.

    `--all` also never ran this guard at all. It builds its merged mapping in
    `cmd_all` and applies it there, bypassing `_apply_placeholder_substitution`
    entirely -- so an answer recorded before this check existed, or written by
    hand into `answers.json`, reached the files unexamined.
    """
    for placeholder, value in mapping.items():
        if _PLACEHOLDER_TOKEN_RE.search(value if isinstance(value, str) else ""):
            raise SchemaError(
                f"value for {placeholder!r} contains a placeholder token "
                f"({value!r}); a later question would substitute into it. "
                f"Pick a literal string instead."
            )


def _apply_placeholder_substitution(path: Path, mapping: dict) -> bool:
    _reject_token_values(mapping)
    try:
        original = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, PermissionError):
        return False
    new = _substitute(original, mapping)
    if new == original:
        return False
    tmp = path.with_suffix(path.suffix + ".tmp")
    # try/finally, mirroring `archive-transcripts.py::archive`. A write that
    # fails partway (a full disk) used to leave `<name>.tmp` beside the target
    # forever: nothing cleaned it, and `cmd_all`'s planning glob does not match
    # it, so it was invisible to the wizard and permanent in the workspace.
    # After a successful `os.replace` the temp file is already gone, which is
    # what `missing_ok` is for.
    try:
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _read_stdin_payload() -> dict:
    raw = sys.stdin.read().strip()
    if not raw:
        raise SchemaError("--value-from-stdin requires JSON on stdin")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SchemaError(f"stdin payload not valid JSON: {e}") from e
    if not isinstance(payload, dict):
        # Only the SYNTAX was validated, so `[1]` and `42` passed and every
        # `payload.get(...)` downstream raised AttributeError -- a traceback,
        # bypassing this script's SchemaError -> clean exit-1 convention.
        raise SchemaError(
            f"stdin payload is a {type(payload).__name__}, not a JSON object"
        )
    return payload


def render_template(template: str, context: dict) -> str:
    """Minimal Jinja subset: {{ var }} and {% if var %}...{% endif %}.

    Missing variables render as empty. Unsupported syntax (filters, loops)
    is tolerated: unmatched `{{ ... }}` blocks with filter syntax don't match
    the _VAR_RE pattern, so they pass through or are handled gracefully.
    Conditionals treat any truthy string/list/dict as 'true'.
    """
    def _replace_if(match):
        varname, body = match.group(1), match.group(2)
        return body if bool(context.get(varname)) else ""

    out = _IF_BLOCK_RE.sub(_replace_if, template)

    def _replace_var(match):
        varname = match.group(1)
        val = context.get(varname, "")
        return "" if val is None else str(val)

    out = _VAR_RE.sub(_replace_var, out)
    return out


def refuse_ceo_master(args, workspace_root: Path) -> None:
    """Exit with EXIT_CEO_MASTER_WITHOUT_FORCE in the operator's own workspace.

    The wizard personalises a fresh public clone; `--force-ceo-master` is the
    test-only override.
    """
    try:
        detected = is_ceo_master(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(EXIT_SCHEMA_ERROR)

    if detected and not args.force_ceo_master:
        print(
            "Detected workspace type 'ceo-master'. The setup wizard is only for "
            "HEADING OS clones. "
            "Pass --force-ceo-master to override. Aborting.",
            file=sys.stderr,
        )
        sys.exit(EXIT_CEO_MASTER_WITHOUT_FORCE)


# ============================================================
# CLI / Subcommand Dispatch
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apply-wizard-answers.py",
        description="Sole writer for setup wizard state and output files.",
    )
    # The five ACTION flags, exclusive to one another.
    #
    # `main` dispatches on the first one it finds and returns, so every other
    # action the operator typed was discarded in silence: `--skip a --question b`
    # never skipped, `--question b --all` never re-applied, and `--status
    # --reset` dropped a destructive reset while printing a status that looked
    # like the whole answer. For a script whose contract is "the operator knows
    # what was written", a requested action going nowhere without a word is the
    # defect, and argparse had no reason to complain.
    #
    # A group rather than a re-ordered dispatch: running two of these in one
    # invocation is not a thing any caller wants. Checked before adding it -
    # `.claude/skills/setup-wizard/SKILL.md` and `scripts/dev/wizard-simulate.py`
    # issue exactly one action per call. `--value-from-stdin`, `--check`,
    # `--force-ceo-master` and `--force` are MODIFIERS and stay
    # outside; they qualify an action rather than being one.
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--question", metavar="ID",
                        help="Apply a single question (with --value-from-stdin)")
    parser.add_argument("--value-from-stdin", action="store_true",
                        help="Read JSON payload from stdin for --question")
    action.add_argument("--skip", metavar="ID", help="Mark a question skipped")
    action.add_argument("--all", action="store_true",
                        help="Re-apply every answered question. Plans all writes first and aborts before writing if the plan fails, but the writes themselves are sequential and are NOT rolled back if one of them fails partway.")
    parser.add_argument("--check", action="store_true", help="Dry run")
    parser.add_argument("--force-ceo-master", action="store_true",
                        help="Required companion when overriding ceo-master detection")
    action.add_argument("--status", action="store_true", help="Print status JSON and exit")
    action.add_argument("--reset", action="store_true",
                        help="Revert touched files to git-index state; preserve answers.json")
    parser.add_argument("--force", action="store_true",
                        help="Bypass safety checks: uncommitted changes on --reset, an already answered question on --skip")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    workspace_root = Path.cwd()
    args.workspace_root = workspace_root

    # One handler at the dispatch, because the raisers are spread across the
    # file and their callers were not consistent. `load_answers` raises
    # SchemaError on a corrupt answers.json and NO subcommand wrapped it, so a
    # corrupt file still killed every subcommand with a traceback -- the exact
    # outcome its own inline comment claimed to have fixed. `save_answers`
    # raises StateWriteError after the workspace has already been modified, and
    # its docstring complained that this surfaced "as a traceback rather than
    # as the divergence it is"; nothing caught it either.
    try:
        # Inside the try, though refuse_ceo_master currently catches its own
        # SchemaError and sys.exits. Placement, not a fix: it is a raiser, and
        # a raiser that stops exiting on its own should not become a traceback
        # because it sat outside the handler.
        refuse_ceo_master(args, workspace_root)
        if args.status:
            return cmd_status(args)
        if args.question:
            return cmd_question(args)
        if args.skip:
            return cmd_skip(args)
        if args.all:
            return cmd_all(args)
        if args.reset:
            return cmd_reset(args)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    except StateWriteError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        print("       The workspace files may already have been changed while "
              "the answer went unrecorded; run --status to see the divergence.",
              file=sys.stderr)
        return EXIT_FILE_WRITE_ERROR
    except OSError as e:
        # The write side of every apply branch. `_apply_placeholder_substitution`
        # guards only its READ (UnicodeDecodeError / PermissionError); the
        # tmp-write and os.replace beneath it, the rich branch's template read,
        # and its output write were all unguarded, so a read-only directory, a
        # full disk or a missing template raised a traceback AFTER some target
        # files had been rewritten and BEFORE the answer was recorded. Same
        # divergence StateWriteError exists to name, reached a different way.
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        print("       Some workspace files may already have been changed while "
              "the answer went unrecorded; run --status to see the divergence.",
              file=sys.stderr)
        return EXIT_FILE_WRITE_ERROR

    parser.print_help()
    return EXIT_OK


def _depends_on_satisfied(q, all_answers, bank):
    """Return True if q has no depends_on, or its dependency is met."""
    dep = q.get("depends_on")
    if not dep:
        return True
    parent_id = dep["question"]
    expected = dep.get("equals")
    if not any(pb["id"] == parent_id for pb in bank):
        raise SchemaError(f"depends_on: parent {parent_id!r} not in bank (for {q['id']!r})")
    parent_entry = all_answers.get(parent_id, {})
    if parent_entry.get("status") != "answered":
        return False
    return parent_entry.get("value") == expected


# ============================================================
# Subcommands (status / question / skip / all / reset)
# ============================================================
def cmd_status(args) -> int:
    workspace_root = args.workspace_root
    try:
        bank = load_questions(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    state = load_answers(workspace_root)
    answers = state.get("answers", {})

    try:
        visible = [q for q in bank if _depends_on_satisfied(q, answers, bank)]
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    required_q = [q for q in visible if q["required"]]
    optional_q = [q for q in visible if not q["required"]]

    def _count(qs: list[dict], status: str) -> int:
        return sum(1 for q in qs if answers.get(q["id"], {}).get("status") == status)

    req_ans = _count(required_q, "answered")
    req_skip = _count(required_q, "skipped")
    req_pending = len(required_q) - req_ans - req_skip
    opt_ans = _count(optional_q, "answered")
    opt_skip = _count(optional_q, "skipped")
    opt_pending = len(optional_q) - opt_ans - opt_skip

    completion_pct = int((req_ans / len(required_q) * 100)) if required_q else 100

    rows = []
    for i, q in enumerate(visible, 1):
        entry = answers.get(q["id"], {})
        status = entry.get("status", "pending")
        rows.append({
            "id": q["id"],
            "label": _short_label(q["prompt"]),
            "status": status,
            "display_value": _display_value(q, entry),
            "required": bool(q["required"]),
            "number": i,
            "section": "required" if q["required"] else "optional",
            "type": q["type"],
            "prompt": q["prompt"],
            "example": q["example"],
            "help": q.get("help", ""),
        })

    unapplied = False
    if state.get("last_updated"):
        # Parse, do not compare strings: `_now_iso()` writes local time with an
        # offset, so across a DST change string order is not time order.
        unapplied = (not state.get("applied_at")
                     or _iso_after(state["last_updated"], state["applied_at"]))

    payload = {
        "completion_pct": completion_pct,
        "required": {"total": len(required_q), "answered": req_ans,
                     "skipped": req_skip, "pending": req_pending},
        "optional": {"total": len(optional_q), "answered": opt_ans,
                     "skipped": opt_skip, "pending": opt_pending},
        "rows": rows,
        "applied_at": state.get("applied_at"),
        "last_updated": state.get("last_updated"),
        "unapplied": unapplied,
    }
    print(json.dumps(payload, indent=2))
    return EXIT_OK


def _short_label(prompt: str, max_len: int = 40) -> str:
    """Turn a long question prompt into a compact row label."""
    s = prompt.strip().rstrip("?").rstrip(".")
    if len(s) > max_len:
        s = s[:max_len - 1] + "..."
    return s


def _display_value(q: dict, entry: dict) -> str:
    """Safe-to-print rendering for the dashboard row."""
    status = entry.get("status", "pending")
    if status == "pending":
        return "(not answered)"
    if status == "skipped":
        return "(skipped)"
    if q["type"] == "secret":
        val = entry.get("value", "")
        if not val and entry.get("env_written"):
            return "[set in .env]"
        if len(val) > 4:
            return "************" + val[-4:]
        return "****"
    if q["type"] == "rich":
        draft = entry.get("draft", "")
        # The shared counter, not a local `word_count = len(draft.split())`,
        # which also shadowed the import for the rest of this function. The
        # number reaches only this dashboard row - `cmd_status` puts it in
        # `display_value` and nothing reads it back, compares it, or gates on
        # it - so the swap changes a label and no behaviour.
        return f"[approved draft, ~{word_count(draft)} words]"
    if q["type"] == "list":
        items = entry.get("value", [])
        if isinstance(items, list):
            return ", ".join(items)
    val = entry.get("value", "")
    if isinstance(val, str) and len(val) > 40:
        return val[:39] + "..."
    return str(val)


def cmd_question(args) -> int:
    workspace_root = args.workspace_root
    try:
        bank = load_questions(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    q = next((x for x in bank if x["id"] == args.question), None)
    if q is None:
        print(f"ERROR: unknown question id {args.question!r}",
              file=sys.stderr)
        return EXIT_UNKNOWN_ID

    if not args.value_from_stdin and not getattr(args, "check", False):
        # Refuse, do not default to {}. With an empty payload every branch below
        # read `payload.get("value", "")` and wrote the EMPTY STRING over the
        # placeholder in every file the question targets, then marked the
        # question answered and stamped applied_at. One forgotten flag silently
        # erased placeholders across a freshly cloned workspace -- the exact
        # corruption this script exists to prevent.
        print("ERROR: --question needs a value. Pass it on stdin with "
              "--value-from-stdin, or use --check for a dry run.", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    try:
        payload = _read_stdin_payload() if args.value_from_stdin else {}
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    state = load_answers(workspace_root)
    answers = state.setdefault("answers", {})

    if q["type"] == "placeholder":
        check = getattr(args, "check", False)
        if check and not args.value_from_stdin:
            print(json.dumps({"dry_run": True, "applied": []}))
            return EXIT_OK
        value = payload.get("value", "")
        if not isinstance(value, str):
            print("ERROR: placeholder value must be a string", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        try:
            env_write = _placeholder_env(q, value)
        except SchemaError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        if env_write:
            value = env_write[1]  # the validated, stripped zone fills the placeholder too
        env_path = workspace_root / ".env"
        if check:
            dry = {"dry_run": True, "applied": []}
            if env_write:
                dry["env"] = f"would write {env_write[0]}={env_write[1]} to {env_path}"
            print(json.dumps(dry))
            return EXIT_OK
        if env_write:
            try:
                upsert_env_value(env_path, *env_write)
            except ValueError as e:
                print(f"ERROR: {env_write[0]} not written to {env_path}: {e}", file=sys.stderr)
                return EXIT_FILE_WRITE_ERROR
        answers[q["id"]] = {"value": value, "status": "answered",
                             "answered_at": _now_iso()}
        mapping = {q["target"]["placeholder"]: _placeholder_text(value)}
        try:
            # A rendered record no longer holds the token: re-render it so a
            # later answer still reaches it (HOS-327).
            files_changed, rendered_paths = _rerender_records(
                workspace_root, q, answers, bank)
            matching, files_skipped = _collect_matching_files(workspace_root, q["target"]["files"])
            for path in matching:
                if path in rendered_paths:
                    continue
                if _apply_placeholder_substitution(path, mapping):
                    files_changed += 1
        except SchemaError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        state["applied_at"] = _now_iso()
        save_answers(workspace_root, state)
        done = {"files_updated": files_changed, "files_skipped": files_skipped,
                "errors": [], "applied": [q["id"]]}
        if env_write:
            done["env_updated"] = [env_write[0]]
        print(json.dumps(done))
        return EXIT_OK

    if q["type"] == "list":
        if getattr(args, "check", False):
            print(json.dumps({"dry_run": True, "applied": []}))
            return EXIT_OK
        value = payload.get("value", [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            print("ERROR: list value must be an array of strings", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        value = [v.strip() for v in value if v.strip()]
        answers[q["id"]] = {"value": value, "status": "answered",
                             "answered_at": _now_iso()}
        mapping = {q["target"]["placeholder"]: _list_text(value)}
        try:
            files_changed, rendered_paths = _rerender_records(
                workspace_root, q, answers, bank)
            matching, files_skipped = _collect_matching_files(workspace_root, q["target"]["files"])
            for path in matching:
                if path in rendered_paths:
                    continue
                if _apply_placeholder_substitution(path, mapping):
                    files_changed += 1
        except SchemaError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        state["applied_at"] = _now_iso()
        save_answers(workspace_root, state)
        print(json.dumps({
            "files_updated": files_changed, "files_skipped": files_skipped,
            "errors": [], "warnings": [],
            "applied": [q["id"]],
        }))
        return EXIT_OK

    if q["type"] == "rich":
        if getattr(args, "check", False):
            print(json.dumps({"dry_run": True, "applied": []}))
            return EXIT_OK
        if payload.get("archive_draft"):
            entry = answers.get(q["id"], {})
            if not entry.get("draft"):
                # Nothing to archive. This used to fall through, write an empty
                # `{}` entry (which --status reads as pending with a blank
                # display), stamp last_updated, and print {"archived": id} --
                # reporting success for an operation that did nothing.
                print(f"ERROR: {q['id']} has no draft to archive",
                      file=sys.stderr)
                return EXIT_SCHEMA_ERROR
            prev = entry.setdefault("draft_previous", [])
            prev.insert(0, {"draft": entry["draft"], "archived_at": _now_iso()})
            entry["draft_previous"] = prev[:3]
            answers[q["id"]] = entry
            # Archiving means the rendered file no longer reflects the current canonical draft.
            # Clear applied_at so --status reports `unapplied: true` until the user re-runs
            # this rich question.
            state["applied_at"] = None
            save_answers(workspace_root, state)
            print(json.dumps({"archived": q["id"]}))
            return EXIT_OK

        value = payload.get("value", "")
        draft = payload.get("draft", "")
        draft_approved = bool(payload.get("draft_approved"))
        if not draft_approved:
            print("ERROR: rich question requires draft_approved=true to write output",
                  file=sys.stderr)
            return EXIT_SCHEMA_ERROR

        template_text = _read_text(
            resolve_read_path(workspace_root, q["target"]["template"]))
        ctx = _template_context(answers)
        ctx[q["id"]] = value
        ctx[f"{q['id']}_draft"] = draft

        rendered = _substitute(render_template(template_text, ctx),
                               _answered_token_mapping(bank, answers, workspace_root))

        out_rel = q["target"]["output"]
        out_path = _resolve_output_path(workspace_root, out_rel)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        existed = out_path.exists()
        if out_path.exists() and _text_or_none(out_path) == rendered:
            files_changed = 0
        else:
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            # See `_apply_placeholder_substitution` for why the finally is here.
            try:
                tmp.write_text(rendered, encoding="utf-8")
                os.replace(tmp, out_path)
            finally:
                tmp.unlink(missing_ok=True)
            files_changed = 1
            if not existed:
                _record_created(state, workspace_root, out_path)

        prev_entry = answers.get(q["id"], {})
        new_entry = {
            "value": value, "draft": draft, "draft_approved": True,
            "status": "answered", "answered_at": _now_iso(),
        }
        if prev_entry.get("draft_previous"):
            new_entry["draft_previous"] = prev_entry["draft_previous"]
        answers[q["id"]] = new_entry
        state["applied_at"] = _now_iso()
        save_answers(workspace_root, state)
        print(json.dumps({"files_updated": files_changed, "errors": [], "applied": [q["id"]]}))
        return EXIT_OK

    if q["type"] == "secret":
        # A secret never passes through this script, and so never through the
        # chat that drives it (HOS-302, 2026-11-01). Until then the wizard asked
        # for the key in the conversation and piped it here as `{"value": ...}`,
        # which put the credential into the session transcript. The executive
        # now types it into a hidden terminal prompt, `scripts/heading-secrets.py
        # set NAME`, and this branch only confirms the name is set in `.env`.
        if "value" in payload:
            print("ERROR: a secret is never passed to the wizard. Run "
                  f"`.venv/bin/python scripts/heading-secrets.py set "
                  f"{q['target']['env_var']}` in a terminal, then answer with "
                  '{"env_set": true}.', file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        if payload.get("env_set") is not True:
            print('ERROR: a secret answer is {"env_set": true}, sent after '
                  "heading-secrets.py has set the name", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        env_var = q["target"]["env_var"]
        if not _is_valid_env_var_name(env_var):
            print(f"ERROR: invalid env_var name {env_var!r}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        env_path = workspace_root / ".env"
        if not read_env_value(env_path, env_var, default=""):
            print(f"ERROR: {env_var} is not set in {env_path}. Run "
                  f"`.venv/bin/python scripts/heading-secrets.py set {env_var}` "
                  "in a terminal first.", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        if getattr(args, "check", False):
            print(json.dumps({"dry_run": True, "applied": []}))
            return EXIT_OK
        answers[q["id"]] = {
            "env_written": True,
            "status": "answered", "answered_at": _now_iso(),
        }
        state["applied_at"] = _now_iso()
        save_answers(workspace_root, state)
        _log(workspace_root, f"{env_var}: [confirmed set in .env]")
        print(json.dumps({"files_updated": 0, "errors": [], "applied": [q["id"]]}))
        return EXIT_OK

    # Defensive fallback: load_questions validates type is in VALID_TYPES, so
    # this branch is unreachable under normal operation. Treat as an internal error.
    print(f"INTERNAL ERROR: unhandled type {q['type']!r} (this should not be reachable)",
          file=sys.stderr)
    return EXIT_SCHEMA_ERROR


def cmd_skip(args) -> int:
    workspace_root = args.workspace_root
    try:
        bank = load_questions(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    q = next((x for x in bank if x["id"] == args.skip), None)
    if q is None:
        print(f"ERROR: unknown question id {args.skip!r}", file=sys.stderr)
        return EXIT_UNKNOWN_ID
    state = load_answers(workspace_root)
    answers = state.setdefault("answers", {})
    prev = answers.get(args.skip) or {}
    if not getattr(args, "force", False) and (
            prev.get("status") == "answered" or prev.get("draft") or prev.get("draft_previous")):
        # HOS-574. A skip replaces the whole entry, so an approved draft and
        # its earlier versions went with it. Refused unless --force says so.
        print(f"ERROR: {args.skip} is already answered; skipping it would replace "
              "the answer, an approved draft and its earlier versions included. "
              "Re-run with --force to skip it anyway.", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    answers[args.skip] = {
        "value": None,
        "status": "skipped",
        "skipped_at": _now_iso(),
    }
    result = {"applied": [args.skip], "status": "skipped"}
    if q["type"] in ("list", "placeholder"):
        # A rendered record holds the question's text, not its token: re-render
        # it so the skip reads `NOT_SET` there too (HOS-323, HOS-327).
        try:
            result["files_updated"], _ = _rerender_records(
                workspace_root, q, answers, bank)
        except SchemaError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
    save_answers(workspace_root, state)
    print(json.dumps(result))
    return EXIT_OK


def cmd_all(args) -> int:
    workspace_root = args.workspace_root
    try:
        bank = load_questions(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    state = load_answers(workspace_root)
    answers = state.get("answers", {})

    try:
        visible = [q for q in bank if _depends_on_satisfied(q, answers, bank)]
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    _PLANNER_WARNINGS.clear()

    # journal entries are either:
    #   ("subst", path, mapping_dict)  -- for placeholder/list questions
    #   ("write", path, new_bytes)     -- for rich questions (self-contained rendered content)
    journal: list[tuple] = []
    warnings = []
    env_writes: list[tuple[str, str]] = []
    refused: list[str] = []
    for q in visible:
        entry = answers.get(q["id"])
        if not entry or entry.get("status") != "answered":
            continue
        # A placeholder answer that also writes `.env` is validated first; a
        # refused one is skipped whole and reported, the others apply as before.
        try:
            env_write = _placeholder_env(q, entry.get("value"))
        except SchemaError as e:
            print(f"ERROR: {q['id']!r} refused: {e}", file=sys.stderr)
            refused.append(q["id"])
            continue
        if env_write:
            env_writes.append(env_write)
            entry = {**entry, "value": env_write[1]}
        try:
            plans = _plan_question(workspace_root, q, entry, answers, bank)
            journal.extend(plans)
        except (SchemaError, OSError, KeyError) as e:
            print(f"ERROR: planning failed for {q['id']!r}: {e}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR

    warnings.extend(_PLANNER_WARNINGS)

    # Merge all substitution mappings per file so multi-question replacements
    # on the same file are applied in a single read-modify-write pass.
    # "write" entries (rich) are kept as-is (they produce their own output paths).
    subst_by_file: dict = {}  # path -> merged mapping dict
    write_entries: list[tuple] = []  # (path, new_bytes) for rich

    for entry_tuple in journal:
        kind = entry_tuple[0]
        if kind == "subst":
            _, path, mapping = entry_tuple
            if path not in subst_by_file:
                subst_by_file[path] = {}
            subst_by_file[path].update(mapping)
        else:  # "write"
            _, path, new_bytes = entry_tuple
            write_entries.append((path, new_bytes))

    # Build the final list of (path, new_bytes) by applying merged mappings.
    # A record a rich question renders is already substituted at render time;
    # a second, substitution-only write of its stale bytes would be overwritten.
    rendered_paths = {p for p, _ in write_entries}
    merged_journal: list[tuple] = []
    for path, mapping in subst_by_file.items():
        if path in rendered_paths:
            continue
        # The same guard `--question` applies, on the path that never had it.
        # Raised here rather than during planning because the merge is where the
        # cross-substitution becomes possible, and nothing has been written yet.
        _reject_token_values(mapping)
        try:
            original = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, PermissionError):
            continue
        merged_journal.append((path, _substitute(original, mapping)))
    merged_journal.extend(write_entries)

    if args.check:
        # `_text_or_none`, so the DRY RUN cannot be the thing that crashes. A
        # rich question whose output file holds non-UTF-8 bytes raised
        # UnicodeDecodeError straight out of `--check`, past every handler,
        # from a command whose whole contract is that it writes nothing.
        would = sum(1 for p, nb in merged_journal
                    if not p.exists() or _text_or_none(p) != nb)
        print(json.dumps({"dry_run": True, "would_update": would,
                          # A named output sits in the data repository and
                          # is printed whole; everything else stays relative.
                          "planned": [str(p.relative_to(workspace_root))
                                      if p.is_relative_to(workspace_root) else str(p)
                                      for p, _ in merged_journal],
                          "env": [f"would write {k}={v} to {workspace_root / '.env'}"
                                  for k, v in env_writes],
                          "refused": refused}))
        return EXIT_SCHEMA_ERROR if refused else EXIT_OK

    files_changed = 0
    for path, new_bytes in merged_journal:
        try:
            if path.exists() and _text_or_none(path) == new_bytes:
                continue
            existed = path.exists()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            # See `_apply_placeholder_substitution` for why the finally is here.
            try:
                tmp.write_text(new_bytes, encoding="utf-8")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
            files_changed += 1
            if not existed:
                _record_created(state, workspace_root, path)
        except OSError as e:
            print(f"ERROR: write failed for {path}: {e}", file=sys.stderr)
            print(json.dumps({
                "files_updated": files_changed,
                "errors": [{"file": str(path), "reason": str(e)}],
                "warnings": warnings,
            }))
            return EXIT_FILE_WRITE_ERROR

    env_path = workspace_root / ".env"
    for name, value in env_writes:
        try:
            upsert_env_value(env_path, name, value)
        except ValueError as e:
            print(f"ERROR: {name} not written to {env_path}: {e}", file=sys.stderr)
            print(json.dumps({"files_updated": files_changed,
                              "errors": [{"file": str(env_path), "reason": str(e)}],
                              "warnings": warnings, "refused": refused}))
            return EXIT_FILE_WRITE_ERROR

    state["applied_at"] = _now_iso()
    save_answers(workspace_root, state)
    print(json.dumps({"files_updated": files_changed, "errors": [], "warnings": warnings,
                      "env_updated": [k for k, _ in env_writes], "refused": refused}))
    return EXIT_SCHEMA_ERROR if refused else EXIT_OK


# Shared warnings list populated during --all planning. cmd_all consumes and emits.
_PLANNER_WARNINGS: list[str] = []


def _planner_warning(msg: str) -> None:
    _PLANNER_WARNINGS.append(msg)


def _plan_question(workspace_root, q, entry, all_answers, bank):
    """Return a list of journal entries for a single answered question.

    Each entry is a 3-tuple:
      ("subst", path, mapping)  -- placeholder/list: apply str.replace for each k->v
      ("write", path, new_str)  -- rich: write rendered content verbatim
    Secrets produce no entries (intentional - masked value is not recoverable).
    """
    plans = []
    if q["type"] == "placeholder":
        mapping = {q["target"]["placeholder"]: _placeholder_text(entry["value"])}
        for path in _iter_matching_files(workspace_root, q["target"]["files"]):
            plans.append(("subst", path, mapping))
    elif q["type"] == "list":
        mapping = {q["target"]["placeholder"]: _list_text(entry["value"])}
        for path in _iter_matching_files(workspace_root, q["target"]["files"]):
            plans.append(("subst", path, mapping))
    elif q["type"] == "rich":
        template_text = _read_text(
            resolve_read_path(workspace_root, q["target"]["template"]))
        ctx = _template_context(all_answers)
        rendered = _substitute(render_template(template_text, ctx),
                               _answered_token_mapping(bank, all_answers, workspace_root))
        out_rel = q["target"]["output"]
        # `_resolve_output_path`, not a bare join. `cmd_question` routed the
        # single-question path through the guard and this planning path did
        # not, so `output: "../../tmp/escape.md"` was REFUSED by `--question`
        # and silently written outside the workspace by `--all`. `cmd_reset`
        # does check, so it would then refuse to clean up what `--all` created.
        # An ABSOLUTE `out_rel` was worse still: `workspace_root / "/abs"`
        # discards the root entirely under pathlib, and `--all --check` then
        # raised an uncaught ValueError from `relative_to` -- a traceback out
        # of a dry run.
        plans.append(("write", _resolve_output_path(workspace_root, out_rel), rendered))
    elif q["type"] == "secret":
        # --all intentionally does NOT regenerate .env lines from masked state.
        # The real secret exists only in .env. If the user deletes .env and runs
        # --all, the masked value in answers.json is non-recoverable - silently
        # re-writing from the mask would be worse than surfacing the deletion.
        # Warn when env_written is True but the key is missing from .env.
        env_var = q["target"]["env_var"]
        env_path = workspace_root / ".env"
        if entry.get("env_written"):
            env_content = _read_text(env_path) if env_path.exists() else ""
            # Key-anchored, like the writer `upsert_env_value`. A substring
            # test let `OTHER_API_KEY=x` satisfy a check for `API_KEY`, so the
            # "marked written but missing" warning never fired. It reads through
            # the shared grammar so this check, the writer, and `load_env` agree
            # about which lines assign the key.
            if not any((pair := parse_env_line(line)) is not None
                       and pair[0] == env_var
                       for line in env_content.splitlines()):
                _planner_warning(
                    f"{env_var} marked written but missing from .env. "
                    f"Re-run /setup-wizard and re-answer to restore."
                )
        # Intentionally return no plan entries for secrets.
    return plans


def cmd_reset(args) -> int:
    import subprocess
    workspace_root = args.workspace_root

    state = load_answers(workspace_root)
    try:
        bank = load_questions(workspace_root)
    except SchemaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    touched = set()
    kept: list[str] = []
    for q in bank:
        entry = state.get("answers", {}).get(q["id"])
        if not entry or entry.get("status") != "answered":
            continue
        if q["type"] in ("placeholder", "list"):
            # Same rule as a named rich output below: a record in the data
            # repository is reported and never reverted from this git.
            globs = [g for g in q["target"]["files"] if not _is_registry_output(g)]
            kept.extend(g for g in q["target"]["files"]
                        if _is_registry_output(g) and g not in kept)
            for p in _iter_matching_files(workspace_root, globs):
                touched.add(p)
        elif q["type"] == "rich":
            out_rel = q["target"]["output"]
            # A named output lives in the data repository, whose git is not
            # this workspace's: there is no index here to revert it from, and
            # a record there is never deleted by a reset. Reported, untouched.
            if _is_registry_output(out_rel):
                kept.append(out_rel)
                continue
            touched.add(_resolve_output_path(workspace_root, out_rel))

    # The dirty check runs HERE, after `touched` is known, and ignores it.
    #
    # It ran first until 2026-08-23 and refused on any dirty tracked file --
    # which is the state the wizard itself creates, so the non-force path was
    # reachable only when reset would do nothing. An always-failing gate is not
    # a safety check; it is training to pass --force, and --force discards the
    # unrelated hand edits this check exists to protect.
    if not args.force:
        try:
            status_out = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=workspace_root, capture_output=True, text=True,
            )
        except FileNotFoundError:
            print("ERROR: git is not installed; cannot check for uncommitted "
                  "changes.", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        if status_out.returncode != 0:
            print(f"ERROR: git status failed: {status_out.stderr}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR
        ours = {_git_rel(workspace_root, p) for p in touched}
        dirty = []
        for line in status_out.stdout.splitlines():
            if not line.strip() or line.startswith("??"):
                continue
            # porcelain v1: two status columns, a space, then the path.
            rel = line[3:].strip()
            rel = rel.split(" -> ")[-1]          # a rename reports both sides
            rel = _unquote_porcelain_path(rel)
            if rel not in ours:
                dirty.append(line)
        if dirty:
            print("ERROR: uncommitted changes outside the wizard's own output. "
                  "Commit or stash them, or re-run with --force.", file=sys.stderr)
            for line in dirty[:10]:
                print(f"  {line}", file=sys.stderr)
            return EXIT_SCHEMA_ERROR

    # A git index must exist before anything is deleted.
    #
    # The loop below reverts a tracked file and DELETES an untracked one. In a
    # workspace that is not a git repository, `git ls-files --error-unmatch`
    # fails for every file, so every file took the delete branch: `--reset
    # --force` destroyed the operator's files outright, with no index to
    # restore them from, under a help line reading "Revert touched files to
    # git-index state". --force skipped the `git status` gate above, so nothing
    # else checked either. A missing `git` binary raised FileNotFoundError.
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=workspace_root, capture_output=True, text=True,
        )
    except FileNotFoundError:
        print("ERROR: git is not installed. --reset restores files from the "
              "git index and cannot run without it.", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    if inside.returncode != 0:
        # git ran and refused to answer. "not a git repository" is the common
        # cause, but "detected dubious ownership" exits 128 here too, and
        # reporting that one as "not a git work tree" sends the operator
        # looking for the wrong thing entirely. Quote git instead of guessing.
        print(f"ERROR: git refused to say whether {workspace_root} is a work "
              f"tree, so --reset will not DELETE the {len(touched)} touched "
              f"file(s). Refusing.", file=sys.stderr)
        for line in (inside.stderr or "").strip().splitlines()[:3]:
            print(f"  git: {line}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    if inside.stdout.strip() != "true":
        print(f"ERROR: {workspace_root} is not a git work tree. --reset would "
              f"DELETE the {len(touched)} touched file(s) with no index to "
              f"restore them from. Refusing.", file=sys.stderr)
        return EXIT_SCHEMA_ERROR

    created = set(state.get("created_files") or [])
    left: list[str] = []
    errors = []
    for path in touched:
        rel = _git_rel(workspace_root, path)
        check = subprocess.run(
            ["git", "ls-files", "--error-unmatch", rel],
            cwd=workspace_root, capture_output=True, text=True,
        )
        if check.returncode == 0:
            revert = subprocess.run(
                ["git", "checkout", "--", rel],
                cwd=workspace_root, capture_output=True, text=True,
            )
            if revert.returncode != 0:
                errors.append({"file": rel, "reason": revert.stderr.strip()})
        elif check.returncode == 1:
            # 1 is git's answer for "that path is not in the index". HOS-574:
            # that alone does not say this script created the file, so only a
            # path recorded in `created_files` when it was written is deleted.
            # Any other untracked match is left in place and named.
            if rel not in created:
                left.append(rel)
                continue
            try:
                if path.exists():
                    path.unlink()
                created.discard(rel)
            except OSError as e:
                errors.append({"file": rel, "reason": str(e)})
        else:
            # Anything else is git failing, not git answering. MEASURED with
            # git 2.43.0: an untracked path exits 1, a path git refuses to
            # reason about exits 128 -- and the else-branch this replaces read
            # both as "untracked" and UNLINKED the file.
            #
            # That is the same defect the `--is-inside-work-tree` gate above was
            # added for, one copy short: there, `ls-files --error-unmatch`
            # failing for every file in a non-repository sent every file to the
            # delete branch. The gate closed the whole-run case and left the
            # per-file case reading a failure as a fact.
            errors.append({
                "file": rel,
                "reason": (f"git ls-files exited {check.returncode} rather than "
                           f"answering; refusing to delete a file it will not "
                           f"say is untracked: "
                           f"{(check.stderr or '').strip()[:200]}"),
            })

    state["created_files"] = sorted(created)
    state["applied_at"] = None
    save_answers(workspace_root, state)

    if errors:
        print(json.dumps({"reset": True, "errors": errors, "data_outputs_kept": kept, "untracked_left": sorted(left)}))
        return EXIT_FILE_WRITE_ERROR
    print(json.dumps({"reset": True, "files_reverted": len(touched) - len(left),
                      "data_outputs_kept": kept, "untracked_left": sorted(left), "errors": []}))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
