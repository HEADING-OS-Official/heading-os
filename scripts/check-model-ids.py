#!/usr/bin/env python3
"""Refuse a model name hard-coded in engine code (HOS-485, widened by HOS-609).

The operator, 2026-12-13, translated from Russian: no model name may be hard-coded
anywhere in the code; every model comes as a variable from the YAML file that
describes the models. Local models are slots of the file under the data
registry name `local-models` (scripts/utils/local_models.py); remote models are
roles of the file under `remote-models` (scripts/utils/remote_models.py).

What it scans (every tracked file outside `tests/`):
  * Python: string constants found through the `ast` module. Docstrings and
    comments are read for a `--model` option word, as Markdown is (HOS-609
    yard 2, the third case of #5141), so a usage example that names a model
    is refused while prose and dated history notes that name one stay (the
    plan's Non-Goals). A file the interpreter cannot parse is read line by
    line instead of being skipped (code review residue, :236).
  * YAML, JSON, TOML and shell under `scripts/` and `config/`, and TypeScript
    (`.ts`, `.tsx`) under `scripts/`: every line of the raw text, comments
    included. The guard parses no code (HOS-609 review round 3): a parser's
    misreading hid names three rounds running, and the raw text can only
    refuse more.
  * Markdown under `.claude/` and `reference/`: every line, after leading
    blockquote markers, for a `--model` option word, bare, quoted or
    ANSI-C quoted, the word after it being the token. No fence tracking:
    prose outside a fence counts too. A token-level check on every
    model-shaped word was measured on 2026-12-14 and not chosen: over the
    226 files of the corpus it refused 44 words where this check refuses 3,
    and 41 of them are prose and dated history notes the plan keeps.

A hit is a token matching one of the model-family patterns (case-insensitive):
a family list, not a list of names, so a new model of a known family is caught
on its first appearance. A bare family prefix (`claude-`, `kimi-`) names no
model and is never counted.

A hit is not counted when `ALLOWED` lists its (file, exact token) under one of
two classes: `_NOT_A_MODEL`, a token a family pattern matches that names no
model (a package, a key, a path), and `_TRUST_PATTERN`, a family pattern of
`remote_models.TRUST_PATTERNS`, allowed only inside that assignment. Every
other hit is a model name and must be in the baseline.

The baseline, `config/model-ids-baseline.json`, shaped {file: {token: count}},
holds what is left after HOS-609 yard 2: model names in prose and history
notes, and local model names with no slot, each listed with its reason on
HOS-609. A file whose count of a token exceeds its baseline, or a token not in
it, is refused. The baseline in the working tree is read against HEAD's: a
count above HEAD's is held at HEAD's, so one commit cannot raise the baseline
together with a new name (code review residue, :458). `--write-baseline`
creates the file when it is absent, and once it exists only lowers counts,
refusing to raise one.

Usage:
    .venv/bin/python scripts/check-model-ids.py                  # every tracked file
    .venv/bin/python scripts/check-model-ids.py FILE ...         # only these
    .venv/bin/python scripts/check-model-ids.py --inventory      # every hit with its class
    .venv/bin/python scripts/check-model-ids.py --write-baseline

Exit 0: nothing over the baseline. Exit 1: at least one hit over it (each
printed as file:line:token), a baseline that is missing or unreadable, or a
--write-baseline that would raise a count.
"""
from __future__ import annotations

import ast
import bisect
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "scripts/check-model-ids.py"
BASELINE_REL = "config/model-ids-baseline.json"
TRUST_FILE = "scripts/utils/remote_models.py"
TRUST_NAME = "TRUST_PATTERNS"

# The family patterns, as regular-expression fragments. Local families match
# anywhere in a token; the remote ones carry their own boundary.
FAMILIES = (
    "qwen", "gemma", "bge-", "whisper", "kokoro", "hy-mt",
    "llama-3", "phi-", "mistral",
    "claude-", "gpt-[0-9]", "gpt-oss", "gemini-[0-9]", "grok-[0-9]", "kimi-",
    # k3 as a whole token: k3, k3.1-pro, k3-256k, never part of a longer word;
    # also as a shell default, `${KIMI_MODEL:-k3}` (code review residue, :74).
    r"(?:(?<![\w.:/+-])|(?<=:-))k3(?![a-z0-9_])",
)
_TOKEN = re.compile(r"[\w.:/+-]*(?:" + "|".join(f"(?:{f})" for f in FAMILIES) + r")[\w.:/+-]*",
                    re.IGNORECASE)
# A bare family prefix names no model (`m.startswith("claude-")`).
_BARE_PREFIX = re.compile(r"(?:claude|gpt|gemini|grok|kimi|bge|phi)-", re.IGNORECASE)
_LINE_SUFFIXES = {".yaml", ".yml", ".json", ".toml", ".sh"}
_TS_SUFFIXES = {".ts", ".tsx"}
_LINE_DIRS = ("scripts/", "config/")

_NOT_A_MODEL = "not a model id"
_TRUST_PATTERN = "a family pattern of remote_models.TRUST_PATTERNS"

# (file, exact token, class). Only the two classes above; every model name is
# in the baseline instead.
ALLOWED: tuple[tuple[str, str, str], ...] = (
    # Package, engine, key and flag names (HOS-485).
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
    # alias from the private sentinel config.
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
    # The rule name of the remote roles file (HOS-609).
    ("scripts/utils/remote_models.py", "claude-family", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "claude-family", _NOT_A_MODEL),
    # The trust list's family patterns (HOS-609), allowed inside TRUST_PATTERNS only.
    ("scripts/utils/remote_models.py", "claude-", _TRUST_PATTERN),
    ("scripts/utils/remote_models.py", "kimi-", _TRUST_PATTERN),
    ("scripts/utils/remote_models.py", "gemini-4-neon", _TRUST_PATTERN),
    ("scripts/utils/remote_models.py", "gemini-4-neon-", _TRUST_PATTERN),
)
# Tokens the HOS-609 families match that name no model: paths, packages, the
# Claude Code product name, flags, keys, labels and role names. Measured over
# the tree on 2026-12-13 (--inventory); a model name is never listed here.
ALLOWED += (
    ("config/data-path-pins-exemptions.json", "config/claude-models.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/.claude-plugin/marketplace.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/agent-watch/.claude-plugin/plugin.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/agent-watch/hooks/hooks.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/agent-watch/hooks/register.tsx", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/agent-watch/types/index.d.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/context-bar/.claude-plugin/plugin.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/context-bar/hooks/hooks.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/context-bar/hooks/layout.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/context-bar/hooks/register.tsx", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/context-bar/types/index.d.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/.claude-plugin/plugin.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/braille.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/hooks.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/lot-map.test.tsx", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/picture.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/register.tsx", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/hooks/stations.ts", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/station-cases.json", _NOT_A_MODEL),
    ("config/engine-allowlist.yaml", "scripts/claude-mods/lot-map/types/index.d.ts", _NOT_A_MODEL),
    ("config/update-registry.yaml", "/etc/claude-code/managed-settings.json", _NOT_A_MODEL),
    ("config/update-registry.yaml", "anthropic-ai/claude-code", _NOT_A_MODEL),
    ("config/update-registry.yaml", "claude-cli:", _NOT_A_MODEL),
    ("config/update-registry.yaml", "claude-code-mcp", _NOT_A_MODEL),
    ("config/update-registry.yaml", "claude-plugins:", _NOT_A_MODEL),
    ("config/update-registry.yaml", "claude-settings", _NOT_A_MODEL),
    ("scripts/check-fix-note.py", "--no-claude-trailer", _NOT_A_MODEL),
    ("scripts/check-fix-note.py", "no-claude-coauthor:", _NOT_A_MODEL),
    ("scripts/check-gate-integrity.py", "hook:claude-child-env", _NOT_A_MODEL),
    ("scripts/check-lot-map-rules.py", "claude-mods", _NOT_A_MODEL),
    ("scripts/claude-mods/agent-watch/hooks/register.tsx", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/agent-watch/types/index.d.ts", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/context-bar/hooks/register.tsx", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/context-bar/types/index.d.ts", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/lot-map/hooks/lot-map.test.tsx", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/lot-map/hooks/lot-map.test.tsx", "claude-code/testing", _NOT_A_MODEL),
    ("scripts/claude-mods/lot-map/hooks/register.tsx", "claude-code", _NOT_A_MODEL),
    ("scripts/claude-mods/lot-map/types/index.d.ts", "claude-code", _NOT_A_MODEL),
    ("scripts/dev/build-plugins.py", ".claude-plugin", _NOT_A_MODEL),
    ("scripts/dev/publish-marketplace.py", ".claude-plugin", _NOT_A_MODEL),
    ("scripts/dev/publish-marketplace.py", ".claude-plugin/", _NOT_A_MODEL),
    ("scripts/dev/publish-marketplace.py", "https://docs.claude.com/en/docs/claude-code", _NOT_A_MODEL),
    ("scripts/doctor.py", "-claude-login", _NOT_A_MODEL),
    ("scripts/heading-install.py", "claude-plugins-official", _NOT_A_MODEL),
    ("scripts/hindsight-health.py", "-claude-login", _NOT_A_MODEL),
    ("scripts/hindsight-snapshot-offsite.py", "claude-md", _NOT_A_MODEL),
    ("scripts/hindsight-snapshot-offsite.py", "claude-md/CLAUDE.md", _NOT_A_MODEL),
    ("scripts/hindsight-sync.py", "harness:claude-code", _NOT_A_MODEL),
    ("scripts/kimi-consult.py", "kimi-consult.py", _NOT_A_MODEL),
    ("scripts/runtime-services.example.yaml", "claude-models:", _NOT_A_MODEL),
    ("scripts/scrutinize-record.py", "Claude-side", _NOT_A_MODEL),
    ("scripts/server/cliproxy-update.py", "-claude-login", _NOT_A_MODEL),
    ("scripts/server/hindsight-status.py", "-claude-login", _NOT_A_MODEL),
    ("scripts/setup.py", "https://docs.anthropic.com/en/docs/claude-code", _NOT_A_MODEL),
    ("scripts/utils/claude_models.py", "claude-models.json", _NOT_A_MODEL),
    ("scripts/utils/claude_models.py", "config/claude-models.json", _NOT_A_MODEL),
    ("scripts/utils/claude_models.py", "runtime:claude-models/cache", _NOT_A_MODEL),
    ("scripts/utils/diff_review.py", "k3-rules", _NOT_A_MODEL),
    ("scripts/utils/herdr_agent.py", "claude-code", _NOT_A_MODEL),
    ("scripts/utils/install_agentview.py", "anthropics/claude-plugins-official", _NOT_A_MODEL),
    ("scripts/utils/install_agentview.py", "claude-mods", _NOT_A_MODEL),
    ("scripts/utils/install_agentview.py", "claude-plugins-official", _NOT_A_MODEL),
    ("scripts/utils/install_herdr_cliproxy.py", "-claude-login", _NOT_A_MODEL),
    ("scripts/utils/install_herdr_cliproxy.py", "claude-api-key", _NOT_A_MODEL),
    ("scripts/utils/install_hindsight.py", "claude-code", _NOT_A_MODEL),
    ("scripts/utils/install_lific.py", "claude-code", _NOT_A_MODEL),
    ("scripts/utils/llm_fallback.py", "scripts/kimi-consult.py", _NOT_A_MODEL),
    ("scripts/utils/update_common.py", ".claude-plugin", _NOT_A_MODEL),
    ("scripts/utils/yard_agent_command.py", "scripts/kimi-consult.py", _NOT_A_MODEL),
    ("scripts/workspace-health.py", "config/claude-models.json", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "council-kimi-reasoning:", _NOT_A_MODEL),
    # A role name in the freshness check's required list (review round 1, 1:9).
    ("scripts/utils/council_freshness.py", "council-kimi-reasoning", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "claude-opus:", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "claude-sonnet:", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "claude-haiku:", _NOT_A_MODEL),
    ("scripts/remote-models.example.yaml", "claude-fable:", _NOT_A_MODEL),
    # Seen once comments are scanned (HOS-609 review round 3), naming no model:
    # a product word, a skill name, a script path, and sentinel's provider
    # label and config key, as in sentinel.py above.
    ("config/plugin-bundles.yaml", "Claude-native", _NOT_A_MODEL),
    ("scripts/claude-mods/agent-watch/hooks/register.tsx", "claude-api", _NOT_A_MODEL),
    ("scripts/herdr/heading-os-yard/yard-bootstrap.sh", "scripts/kimi-consult.py", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "qwen:", _NOT_A_MODEL),
    ("scripts/sentinel_config.example.yaml", "Qwen", _NOT_A_MODEL),
)


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _trust_span(tree: ast.AST) -> tuple[int, int] | None:
    """The lines of the module-level TRUST_PATTERNS assignment."""
    for node in getattr(tree, "body", []):
        targets = node.targets if isinstance(node, ast.Assign) else \
            [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == TRUST_NAME for t in targets):
            return node.lineno, node.end_lineno or node.lineno
    return None


def _prose_hits(line: int, text: str) -> list[tuple[int, str, bool]]:
    """The `--model` arguments of a docstring or comment (scan_markdown), each
    at `line` plus its offset in `text`."""
    return [(line + n - 1, tok, inside) for n, tok, inside in scan_markdown("", text)]


def scan_python(rel: str, text: str) -> list[tuple[int, str, bool]]:
    """(line, token, inside TRUST_PATTERNS) for every hit: string constants by
    FAMILIES, docstrings and comments for a `--model` option word. A file the
    interpreter cannot parse is read line by line (scan_lines), never skipped."""
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        print(f"{rel}: not parsed ({exc.msg}), read line by line instead", file=sys.stderr)
        return scan_lines(rel, text)
    skip = _docstring_ids(tree)
    span = _trust_span(tree) if rel == TRUST_FILE else None
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in skip:
                hits.extend(_prose_hits(node.lineno, node.value))
                continue
            inside = span is not None and span[0] <= node.lineno <= span[1]
            for m in _TOKEN.finditer(node.value):
                hits.append((node.lineno, m.group(0), inside))
    try:
        comments = [(tok.start[0], tok.string) for tok in
                    tokenize.generate_tokens(io.StringIO(text).readline) if tok.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError) as exc:
        # ast parsed it, so this is rare; the comments are then read as lines.
        print(f"{rel}: comments not tokenized ({exc}), read line by line", file=sys.stderr)
        comments = [(n, row[row.index("#"):]) for n, row in enumerate(text.splitlines(), 1) if "#" in row]
    for start, block in _comment_blocks(comments):
        hits.extend(_prose_hits(start, block))
    return hits


def _comment_blocks(comments: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Comments on consecutive lines joined into one text, their `#` marks
    removed, so an option on one comment line and its argument on the next are
    scanned together (HOS-609 yard 2 review round 1, 1:2)."""
    blocks: list[tuple[int, list[str], int]] = []
    for line, body in comments:
        body = body.lstrip("#")
        if blocks and blocks[-1][2] == line - 1:
            blocks[-1][1].append(body)
            blocks[-1] = (blocks[-1][0], blocks[-1][1], line)
        else:
            blocks.append((line, [body], line))
    return [(start, "\n".join(lines)) for start, lines, _ in blocks]


def scan_lines(rel: str, text: str) -> list[tuple[int, str, bool]]:
    """Every hit on every line of the raw text, comments included.

    HOS-609 review round 3: the guard no longer parses code. A stripper for
    comments, strings and regex literals opened a new hole each round (1:4,
    2:1, 2:2, 3:1, 3:2), and a misreading there hid a name. Reading the raw
    text can only refuse more: a model name in a comment is refused too, as
    the operator's rule asks (no model name anywhere in code).
    """
    return [(n, m.group(0), False) for n, line in enumerate(text.splitlines(), 1)
            for m in _TOKEN.finditer(line)]


# Blockquote markers, `>` with an optional space, repeated, removed from the
# start of a Markdown line before the scan (HOS-609 review rounds 2 and 3).
_QUOTE_MARKERS = re.compile(r"^(?:\s*>\s?)+")
# A `--model` option word, bare or in single or double quotes, at the start of
# the line or after whitespace, a quote, `(`, `[`, `{`, `=` or `,`; after its
# closing quote, if any, comes `=` or whitespace. The argument may be quoted
# and ends at whitespace, a quote, a backtick or one of `;&|<>()`. The
# whitespace after the option word may span newlines and blank lines (round 6).
# Round 7 (7:1): the argument never starts with `-`, and everything after the
# boundary sits in a zero-width lookahead, so a match consumes nothing and
# every option word is matched on its own: a dangling `--model` cannot swallow
# the option word that follows it.
# Final round (CR4): the option word may also follow `*` (bold) or `>` (an
# HTML tag such as <code>); between it and its argument any run of
# whitespace, `=`, `,`, quotes, backticks and lone `-` list markers counts as
# the separator, so a list `["--model", "<id>"]`, a value in its own code
# span, `--model=a,b` and a YAML list item are read too. The argument's
# leading model name is taken as a prefix (_TOKEN.match), so trailing
# punctuation such as `,` or `**` cannot hide it.
# HOS-609 yard 2 (#5141, 8:1): an ANSI-C quote, `$'...'` or `$"..."`, counts
# as the separator too, so `--model $'<id>'` reads its id.
_MODEL_ARG = re.compile(
    r"(?:^|(?<=[\s'\"(\[{=,`*>]))"
    r"(?=(['\"]?)--model\1(?:[\s=,'\"`]|-(?=\s)|\$(?=['\"]))+([^-\s'\"`;&|<>()][^\s'\"`;&|<>()]*))", re.M)


def scan_markdown(rel: str, text: str) -> list[tuple[int, str, bool]]:
    """The argument of every `--model` option word on every line.

    HOS-609 review round 3: no fence tracking. Fences, blockquotes and inline
    spans each opened a hole (1:2, 1:3, 2:3, 3:3, 3:4); every line is scanned,
    prose outside a fence included, which can only refuse more.

    Round 4 (4:1): a line ending in a backslash is joined with the lines that
    follow it, each without its blockquote markers, so a shell continuation
    cannot hide the argument; a hit is reported at the first line. Round 5
    (5:1): the join removes the backslash and the newline and adds nothing, as
    the shell does, so `--model=` and a backslash before the name on the
    next line read `--model=<name>`.

    Round 6 (6:1): a newline counts as whitespace between the option word and
    its argument, so an option word that ends a line (an inline code span
    broken over two lines, say) takes the first word of the next non-empty
    line. The logical lines, each without its blockquote markers, are joined
    by newlines and scanned once; a hit is reported at the first line of the
    logical line holding the option word.

    Round 7 (7:1): a match consumes nothing (see _MODEL_ARG), so a dangling
    `--model` never swallows a later option word and each one is read alone.

    Final round (CR4): the separator and the boundary are wider (see
    _MODEL_ARG), and a model name at the start of the argument is a hit even
    with punctuation after it.
    """
    hits = []
    lines = text.splitlines()
    logical, starts, firsts = [], [], []
    offset = 0
    i = 0
    while i < len(lines):
        first = i + 1
        line = _QUOTE_MARKERS.sub("", lines[i]).rstrip()
        while line.endswith("\\") and i + 1 < len(lines):
            i += 1
            line = line[:-1] + _QUOTE_MARKERS.sub("", lines[i]).rstrip()
        logical.append(line)
        starts.append(offset)
        firsts.append(first)
        offset += len(line) + 1
        i += 1
    seen = set()
    for arg in _MODEL_ARG.finditer("\n".join(logical)):
        # A quoted option word matches at its quote and again at its first
        # `-`; one hit per option word, keyed by where `--model` starts.
        at = arg.start() + len(arg.group(1))
        name = _TOKEN.match(arg.group(2))
        if name and at not in seen:
            seen.add(at)
            hits.append((firsts[bisect.bisect_right(starts, arg.start()) - 1], name.group(0), False))
    return hits


def in_scope(rel: str) -> str | None:
    """'py', 'lines', 'md' or None for a path relative to the repository root."""
    if rel in (SELF, BASELINE_REL) or rel.startswith("tests/"):
        return None
    if rel.endswith(".py"):
        return "py"
    suffix = Path(rel).suffix
    if suffix in _LINE_SUFFIXES and rel.startswith(_LINE_DIRS):
        return "lines"
    if suffix in _TS_SUFFIXES and rel.startswith("scripts/"):
        return "lines"
    if suffix == ".md" and rel.startswith((".claude/", "reference/")):
        return "md"
    return None


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.splitlines()


def scan(rels: list[str]) -> list[tuple[str, int, str, bool]]:
    hits = []
    for rel in rels:
        kind = in_scope(rel)
        path = ROOT / rel
        if kind is None or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found = {"py": scan_python, "lines": scan_lines, "md": scan_markdown}[kind](rel, text)
        hits.extend((rel, line, tok, inside) for line, tok, inside in found)
    return hits


_BARE = "a bare family prefix, naming no model"


def classify(rel: str, tok: str, inside: bool) -> str | None:
    """The allowlist class of a hit, or None when it is a model name."""
    if _BARE_PREFIX.fullmatch(tok):
        return _BARE
    for f, value, cls in ALLOWED:
        if f == rel and value == tok:
            if cls == _TRUST_PATTERN and not inside:
                continue
            return cls
    return None


def counted(hits) -> dict[str, Counter]:
    """{file: Counter(token)} of the hits that are model names."""
    out: dict[str, Counter] = {}
    for rel, _line, tok, inside in hits:
        if classify(rel, tok, inside) is None:
            out.setdefault(rel, Counter())[tok] += 1
    return out


def baseline_path() -> Path:
    return ROOT / BASELINE_REL


def load_baseline() -> dict[str, dict[str, int]] | None:
    try:
        data = json.loads(baseline_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"check-model-ids: {BASELINE_REL} unreadable ({type(exc).__name__})", file=sys.stderr)
        return None
    if not isinstance(data, dict) or not all(
            isinstance(v, dict) and all(isinstance(c, int) and not isinstance(c, bool) for c in v.values())
            for v in data.values()):
        print(f"check-model-ids: {BASELINE_REL} is not {{file: {{token: count}}}}", file=sys.stderr)
        return None
    return data


def head_baseline() -> dict[str, dict[str, int]] | None:
    """The baseline as HEAD holds it; None when HEAD has none or it cannot be read."""
    out = subprocess.run(["git", "show", f"HEAD:{BASELINE_REL}"], cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError as exc:
        print(f"check-model-ids: HEAD's {BASELINE_REL} unreadable ({exc.msg})", file=sys.stderr)
        return None
    return data if isinstance(data, dict) else None


def effective_baseline(work: dict[str, dict[str, int]]) -> tuple[dict[str, dict[str, int]], int]:
    """The working baseline with every count held at HEAD's (code review
    residue, :458): a commit that raises the baseline together with a new name
    is refused, because the raised count is not counted. Without a HEAD copy
    (the first commit of the file) the working one stands. Returns the held
    baseline and the number of counts raised above HEAD's, which the caller
    refuses even when no hit is over the limit, so a raise cannot be committed
    alone and used by the next commit (review round 1, 1:1)."""
    head = head_baseline()
    if head is None:
        return work, 0
    out = {}
    raised = 0
    for f, counts in work.items():
        held = {}
        for t, n in counts.items():
            limit = head.get(f, {}).get(t, 0) if isinstance(head.get(f), dict) else 0
            if n > limit:
                raised += 1
                print(f"check-model-ids: {BASELINE_REL} raises {f}: {t} from {limit} to {n} "
                      f"against HEAD; {limit} is used", file=sys.stderr)
            held[t] = min(n, limit)
        out[f] = held
    return out, raised


def write_baseline(data: dict[str, dict[str, int]]) -> None:
    path = baseline_path()
    tmp = path.with_name(path.name + ".tmp")
    body = json.dumps({f: dict(sorted(v.items())) for f, v in sorted(data.items()) if v},
                      ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def cmd_write_baseline() -> int:
    current = counted(scan(tracked_files()))
    existing = load_baseline()
    if existing is None:
        if baseline_path().exists():
            return 1
        write_baseline({f: dict(c) for f, c in current.items()})
        total = sum(sum(c.values()) for c in current.values())
        print(f"check-model-ids: seeded {BASELINE_REL}: {total} name(s) in {len(current)} file(s)")
        return 0
    raised = [(f, t, n, existing.get(f, {}).get(t, 0)) for f, c in current.items()
              for t, n in c.items() if n > existing.get(f, {}).get(t, 0)]
    if raised:
        for f, t, n, old in raised:
            print(f"{f}: {t} {old} -> {n}")
        print(f"check-model-ids: refusing to raise {len(raised)} baseline count(s); read the "
              f"model from the YAML instead.", file=sys.stderr)
        return 1
    lowered = {f: {t: current.get(f, Counter())[t] for t in v if current.get(f, Counter())[t] > 0}
               for f, v in existing.items()}
    write_baseline(lowered)
    print(f"check-model-ids: baseline lowered to the tree "
          f"({sum(sum(v.values()) for v in lowered.values())} name(s) left)")
    return 0


def _rel(arg: str) -> str:
    p = Path(arg).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return Path(arg).as_posix()


def main(argv: list[str]) -> int:
    if "--write-baseline" in argv:
        return cmd_write_baseline()
    inventory = "--inventory" in argv
    args = [a for a in argv if a != "--inventory"]
    rels = [_rel(a) for a in args] if args else tracked_files()
    hits = scan(rels)
    if inventory:
        for rel, line, tok, inside in hits:
            print(f"{rel}:{line}:{tok}\t{classify(rel, tok, inside) or 'model name'}")
        return 0
    baseline = load_baseline()
    if baseline is None:
        print(f"check-model-ids: baseline missing or unreadable ({BASELINE_REL}); run "
              f"--write-baseline once to seed it.", file=sys.stderr)
        return 1
    baseline, raised = effective_baseline(baseline)
    over = 0
    current = counted(hits)
    for rel, line, tok, inside in hits:
        if classify(rel, tok, inside) is not None:
            continue
        if current[rel][tok] > baseline.get(rel, {}).get(tok, 0):
            over += 1
            print(f"{rel}:{line}:{tok}  ({current[rel][tok]} in the file, baseline "
                  f"{baseline.get(rel, {}).get(tok, 0)})")
    if over:
        print(f"check-model-ids: {over} hard-coded model name(s) over the baseline. Read the "
              f"model from the YAML (scripts/utils/local_models.py or scripts/utils/remote_models.py).",
              file=sys.stderr)
        return 1
    if raised:
        print(f"check-model-ids: {BASELINE_REL} raises {raised} count(s) above HEAD's; the baseline "
              f"may only fall (run --write-baseline).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
