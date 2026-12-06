#!/usr/bin/env python3
"""Refuse a local model id hard-coded in engine code (HOS-485).

Every local model the workspace uses is declared in ONE file, the models file
under the data registry name `local-models`, and read through
`scripts/utils/local_models.py`. A model id written into code instead would
bring back the state this check exists to end: trying another model meant
editing code in several places.

What it scans:
  * Python (every tracked `.py` outside `tests/`): string constants found
    through the `ast` module. Docstrings are skipped, and comments are not part
    of the tree, so prose that merely names a model passes.
  * YAML, JSON, TOML and shell files under `scripts/` and `config/`: each line,
    with a `#` comment stripped from YAML, TOML and shell lines.

A hit is a token containing one of the model-family patterns in `FAMILIES`
(case-insensitive): a family list, not a list of ids, so a new model of a known
family is caught on its first appearance.

`ALLOWED` lists (file, exact token, reason) entries, never a whole file, so a
new id in an allowlisted file is still refused.

Usage:
    .venv/bin/python scripts/check-local-model-ids.py            # every tracked file
    .venv/bin/python scripts/check-local-model-ids.py FILE ...   # only these
    (`--all` prints allowlisted hits too.)

Exit 0: no unallowed hit. Exit 1: at least one, each printed as file:line:token.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FAMILIES = (
    "qwen", "gemma", "bge-", "whisper", "kokoro", "hy-mt",
    "llama-3", "phi-", "mistral",
)
_TOKEN = re.compile(
    r"[\w.:/+-]*(?:" + "|".join(re.escape(f) for f in FAMILIES) + r")[\w.:/+-]*",
    re.IGNORECASE,
)
_LINE_SUFFIXES = {".yaml", ".yml", ".json", ".toml", ".sh"}
_HASH_COMMENT = {".yaml", ".yml", ".toml", ".sh"}
_LINE_DIRS = ("scripts/", "config/")

_NOT_A_MODEL = "not a model id"
_BENCH = "benchmark or research script comparing named candidates"

# (file, exact token, reason). Filled from the frozen hit list on HOS-485.
ALLOWED: tuple[tuple[str, str, str], ...] = (
    # Benchmarks.
    ("scripts/census-submodel-bench.py", "gemma3:4b", _BENCH),
    # Not model ids: prose, labels, engine, package, key and flag names.
    (".claude/hooks/recall-inject.py", "bge-m3", _NOT_A_MODEL),
    ("scripts/meeting-offload-worker.py", "faster-whisper", _NOT_A_MODEL),
    ("scripts/meeting-offload-worker.py", "whisper_model", _NOT_A_MODEL),
    ("scripts/meeting-offload-worker.py", "lemonade_whisper_model", _NOT_A_MODEL),
    ("scripts/meeting-offload-worker.py", "--whisper-model", _NOT_A_MODEL),
    ("scripts/meeting-offload.py", "faster-whisper", _NOT_A_MODEL),
    ("scripts/meeting-offload.py", "lemonade_whisper_model", _NOT_A_MODEL),
    ("scripts/transcribe-media.py", "faster_whisper", _NOT_A_MODEL),
    ("scripts/transcribe-media.py", "faster-whisper", _NOT_A_MODEL),
    ("scripts/transcribe-media.py", "whisper", _NOT_A_MODEL),
    # sentinel's qwen is a provider label and config keys; its model is a proxy
    # alias from the private sentinel config (remote route, out of scope).
    ("scripts/sentinel.py", "qwen", _NOT_A_MODEL),
    ("scripts/sentinel.py", "Qwen", _NOT_A_MODEL),
    ("scripts/sentinel.py", "qwen_model", _NOT_A_MODEL),
    ("scripts/sentinel.py", "llm.qwen_model", _NOT_A_MODEL),
    ("scripts/sentinel.py", "qwen_max_tokens", _NOT_A_MODEL),
    ("scripts/sentinel.py", "qwen_timeout_seconds", _NOT_A_MODEL),
    ("scripts/sentinel.py", "qwen_batch_size", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen_model:", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen_max_tokens:", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen_timeout_seconds:", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen_batch_size:", _NOT_A_MODEL),
)


def _allowed_set() -> set[tuple[str, str]]:
    return {(f, v) for f, v, _ in ALLOWED}


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def scan_python(rel: str, text: str) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        print(f"{rel}: not parsed ({exc.msg}), skipped", file=sys.stderr)
        return []
    skip = _docstring_ids(tree)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            for m in _TOKEN.finditer(node.value):
                hits.append((node.lineno, m.group(0)))
    return hits


def strip_comment(line: str) -> str:
    """`line` without its `#` comment, quote-aware.

    A `#` starts a comment only outside single and double quotes, at the start
    of the line or after whitespace. A backslash outside single quotes escapes
    the next character. An unbalanced quote leaves the rest of the line in,
    so the scan errs toward reporting a hit rather than hiding one.
    """
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
        i += 1
    return line


def scan_lines(rel: str, text: str) -> list[tuple[int, str]]:
    strip_hash = Path(rel).suffix in _HASH_COMMENT
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if strip_hash:
            line = strip_comment(line)
        for m in _TOKEN.finditer(line):
            hits.append((n, m.group(0)))
    return hits


# This script itself: its vocabulary and its allowlist ARE model ids and
# family names by definition, so it is the one file not scanned.
SELF = "scripts/check-local-model-ids.py"


def in_scope(rel: str) -> str | None:
    """'py', 'lines' or None for a path relative to the repository root."""
    if rel == SELF:
        return None
    if rel.endswith(".py"):
        return None if rel.startswith("tests/") else "py"
    if Path(rel).suffix in _LINE_SUFFIXES and rel.startswith(_LINE_DIRS):
        return "lines"
    return None


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.splitlines()


def scan(rels: list[str]) -> list[tuple[str, int, str]]:
    hits = []
    for rel in rels:
        kind = in_scope(rel)
        path = ROOT / rel
        if kind is None or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found = scan_python(rel, text) if kind == "py" else scan_lines(rel, text)
        hits.extend((rel, line, tok) for line, tok in found)
    return hits


def _rel(arg: str) -> str:
    p = Path(arg).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return Path(arg).as_posix()


def main(argv: list[str]) -> int:
    show_all = "--all" in argv
    args = [a for a in argv if a != "--all"]
    rels = [_rel(a) for a in args] if args else tracked_files()
    allowed = _allowed_set()
    bad = 0
    for rel, line, tok in scan(rels):
        ok = (rel, tok) in allowed
        if not ok:
            bad += 1
        if show_all or not ok:
            print(f"{rel}:{line}:{tok}{'  (allowed)' if ok else ''}")
    if bad:
        print(f"check-local-model-ids: {bad} hard-coded local model id(s). Read the slot from "
              f"scripts/utils/local_models.py, or add an (file, value, reason) entry to ALLOWED.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
