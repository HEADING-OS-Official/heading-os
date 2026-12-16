#!/usr/bin/env python3
"""The workspace's remote models, read from ONE YAML file of named roles (HOS-609).

The operator, 2026-12-13, translated from Russian: no model name may be hard-coded
anywhere in the code; every model comes as a variable from the YAML file that
describes the models. The file sits in the data repository under the registry
name `remote-models`; its shape ships as `scripts/remote-models.example.yaml`.
Code asks for a ROLE and gets the id to call; this module holds no model name.

Shape (field names only; the values live in the data file):

    roles:
      <role>:
        id: <fixed id>          # wins over `rule` (HOS-604 deferral A8)
        rule: <rule name>       # newest-astra, or claude-family with `family`
        family: <family>        # only with the claude-family rule
        floor: <id>             # used only when the rule cannot be resolved
        route: proxy            # proxy (default) or anthropic: how it is called
        private: true           # the callers send ceo-only material
        on_missing: error       # skip or error: what a caller does without a model
        role: <short label>
        note: <free text>
    benchmarks: {<bench>: [<id>, ...]}
    proxy: {kimi: [<id>, ...]}

Contract:
  * `model(role)` returns the id to call, or raises `ModelUnavailable` with
    `.role`, `.reason` and `.on_missing`: when the role is absent or empty,
    when it resolves to an id the trust check refuses for a `private` role
    (`UntrustedModel`, a subclass), or when the YAML is missing or unreadable.
    With no entry to read it from, `.on_missing` is "error". The caller reads
    `.on_missing` to skip or to stop. There is no built-in default anywhere.
  * Parsing never raises. An unreadable YAML logs one line on stderr once per
    process. The file is re-read when its mtime changes (one stat per call), so
    an edit reaches the next call of a long-lived process with no restart.
  * `assert_trusted(model_id, route=...)` is the one trust check (M009.1):
    every Claude model, every OpenAI ChatGPT model, every Kimi model, and
    Gemini 4 Neon only. The family patterns live in `TRUST_PATTERNS` and
    nowhere else in code; the YAML can choose inside them and never widen them.

Usage:
    .venv/bin/python scripts/models.py show
    .venv/bin/python scripts/models.py get <role>
"""
from __future__ import annotations

import copy
import fcntl
import http.client
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

# PyYAML is imported where a file is parsed, never at module import: the
# installer and wizard-verify-key run before it exists on a fresh clone and
# import this module through claude_models (code review max, finding 0).
from scripts.utils.clone_guard import require_main_clone  # noqa: E402
from scripts.utils.data_path import DataPathError, data_path  # noqa: E402
from scripts.utils.paths import DataRootError, read_env_value  # noqa: E402
from scripts.utils.workspace import get_workspace_root  # noqa: E402

REGISTRY_NAME = "remote-models"
ROUTES = ("proxy", "anthropic")
ON_MISSING = ("skip", "error")
RULE_NEWEST_ASTRA = "newest-astra"
RULE_CLAUDE_FAMILY = "claude-family"
RULES = (RULE_NEWEST_ASTRA, RULE_CLAUDE_FAMILY)
# The default of every `catalog` argument: read the cache. An explicit None
# means the catalog is unreadable (HOS-604 review round 5, C1).
_READ_CACHE = object()

# The roles whose callers send no ceo-only material: the opt-in Grok voice,
# given the question only, and the expected label of the Hindsight extraction
# alias, which is compared, never called. Only these may carry
# `private: false`; on every other role the YAML cannot switch the trust check
# off (HOS-609 code review residue, remote_models.py:676), because the trust
# list is engine code and the file can choose inside it, never widen it.
NON_PRIVATE_ROLES = ("council-grok", "hindsight-extract-backend")

# The /council voices, in dispatch and transcript order
# (`.claude/skills/council/references/transcript-format.md`), each with its role.
# Moved from council_models when that alias was removed (HOS-609 yard 2).
COUNCIL_VOICES = {
    "gemini": "council-gemini",
    "grok": "council-grok",
    "kimi": "council-kimi",
    "chatgpt": "council-chatgpt",
}
COUNCIL_PROVIDERS = tuple(COUNCIL_VOICES)

# What the CEO may answer when /council asks which answer landed best; one
# definition for `scripts/council-record-verdict.py` and `scripts/council-aggregate.py`.
VERDICT_CHOICES = ("claude",) + COUNCIL_PROVIDERS + ("mix", "reject")


# ============================================================
# Trust (M009.1)
# ============================================================

@dataclass(frozen=True)
class TrustFamily:
    """One trusted family: its id shape, the proxy owner its entries must all
    carry (None: the shape alone), and whether the shape alone passes while
    the proxy catalog is unreadable."""
    name: str
    shape: re.Pattern
    owner: str | None
    offline: bool


# The named trust list, M009.1 as widened by the operator on 2026-12-13, in English:
# "All ChatGPT models (from OpenAI) and all Claude models (from Anthropic) are
# trusted." and "All Kimi models are trusted.", with Gemini 4 Neon only
# (2026-11-28). ASCII classes only, never \d or \w, because these
# patterns decide which remote models receive private prompts.
#
# The owners were MEASURED 2026-12-13 on the proxy /v1/models (105 entries):
# claude-* carry two owners (anthropic 20, antigravity 6), so the claude family
# requires none and is checked by shape alone, as the HOS-609 brief says for a
# family with more than one owner; every gpt-* reads openai (20); every Kimi
# entry reads anthropic (6); every gemini-4-neon-* reads antigravity (4). HELM
# confirmed these on HOS-609 the same day. Order matters: the
# Astra entry precedes the wider gpt entry, so an outage passes the Astra shape
# and refuses every other gpt id.
TRUST_PATTERNS: tuple[TrustFamily, ...] = (
    TrustFamily("claude", re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$"), None, True),
    TrustFamily("astra", re.compile(r"^gpt-(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?-astra$"),
                "openai", True),
    TrustFamily("gpt", re.compile(r"^gpt-[a-z0-9][a-z0-9.-]*$"), "openai", False),
    TrustFamily("kimi", re.compile(r"^(?:k3(?:[.-][a-z0-9.-]*)?|kimi-[a-z0-9][a-z0-9.-]*)$"),
                "anthropic", True),
    TrustFamily("gemini", re.compile(r"^gemini-4-neon-[a-z0-9][a-z0-9.-]*$"),
                "antigravity", True),
)

# The Astra family, the TRUST_PATTERNS entry the newest-astra rule ranks.
ASTRA_ID = next(f for f in TRUST_PATTERNS if f.name == "astra").shape
ASTRA_OWNER = next(f for f in TRUST_PATTERNS if f.name == "astra").owner


class ModelUnavailable(RuntimeError):
    """No usable model for a role. `.role` (None outside a role), `.reason`,
    and `.on_missing` ("skip" or "error"), which the caller acts on."""

    def __init__(self, reason: str, *, role: str | None = None, on_missing: str = "error"):
        super().__init__(reason)
        self.role = role
        self.reason = reason
        self.on_missing = on_missing if on_missing in ON_MISSING else "error"


class UntrustedModel(ModelUnavailable):
    """An id the trust check refuses (M009.1)."""


def family_of(model_id) -> TrustFamily | None:
    """The first trusted family whose shape `model_id` matches; None otherwise."""
    if not isinstance(model_id, str):
        return None
    for fam in TRUST_PATTERNS:
        if fam.shape.fullmatch(model_id):
            return fam
    return None


def is_astra(model) -> bool:
    """True when `model` is a gpt-N or gpt-N.M -astra id."""
    return isinstance(model, str) and ASTRA_ID.fullmatch(model) is not None


def assert_trusted(model_id, *, route: str = "proxy", catalog=_READ_CACHE) -> None:
    """Raise UntrustedModel unless `model_id` may receive a private prompt.

    `route` is "proxy" or "anthropic". Through the Anthropic route only a
    claude-* id passes, by its shape. Through the proxy the id's family must
    match `TRUST_PATTERNS`, and when the family names an owner every catalog
    entry of the id must carry it (an id listed under any other owner as well
    is refused, HOS-604 round 3, A3), and at least one entry must exist. With
    the catalog unreadable the shape alone passes for a family marked
    `offline`, with one stderr line per cause type; any other gpt id is
    refused, so an outage widens nothing.
    """
    if route not in ROUTES:
        raise UntrustedModel(f"refusing {model_id!r}: route {route!r} is not proxy or anthropic")
    fam = family_of(model_id)
    if fam is None:
        raise UntrustedModel(f"refusing {model_id!r}: not in a trusted family (M009.1)")
    if route == "anthropic":
        if fam.name != "claude":
            raise UntrustedModel(f"refusing {model_id}: the anthropic route serves only the Claude family")
        return
    if fam.owner is None:
        return
    cause = None
    if catalog is _READ_CACHE:
        catalog, cause = _catalog_and_cause()
    elif catalog is None:
        cause = _kept_cause()
    if catalog is None:
        if not fam.offline:
            raise UntrustedModel(f"refusing {model_id}: the proxy model list is unreadable, and "
                                 f"offline only the Astra shape of the gpt family passes")
        cause = cause or "unknown cause"
        kind = _cause_type(cause)
        if kind not in _shape_only_warned:
            _shape_only_warned.add(kind)
            print(f"Warning: proxy model list unreadable ({cause}); {model_id} was checked for "
                  f"its family shape only, not for its owner.", file=sys.stderr)
        return
    owners = {owner or "empty" for m, owner in _str_entries(catalog) if m == model_id}
    if not owners:
        raise UntrustedModel(f"refusing {model_id}: not listed on the proxy")
    foreign = sorted(owners - {fam.owner})
    if foreign:
        raise UntrustedModel(f"refusing {model_id}: the proxy lists it under owner "
                             f"{', '.join(foreign)}, not {fam.owner}")


# ============================================================
# The Astra resolver (moved from council_models, HOS-604)
# ============================================================

def astra_rank(model):
    """The rank of an Astra id; None for any other id.

    Each part, major then minor ("0" when absent), ranks as (number of digits,
    digits), never int(): an unbounded digit group raised ValueError past the
    int() digit limit (HOS-604 review round 3, Z5). ASTRA_ID admits no leading
    zero, so this order is the numeric one, and gpt-6-astra ties gpt-6.0-astra.
    """
    m = ASTRA_ID.fullmatch(model) if isinstance(model, str) else None
    if m is None:
        return None
    major, minor = m.group(1), m.group(2) or "0"
    return (len(major), major), (len(minor), minor)


def newest_astra(catalog: list[str]) -> str | None:
    """The Astra id with the highest (major, minor); None when none matches.
    On a tie the lexically smallest id wins, so catalog order never decides."""
    best = None
    for model in catalog:
        rank = astra_rank(model)
        if rank is None:
            continue
        if best is None or rank > best[0] or (rank == best[0] and model < best[1]):
            best = (rank, model)
    return best[1] if best else None


def _str_entries(entries) -> list[tuple[str, str]]:
    """The (id, owned_by) pairs of `entries` whose id is a non-empty str; a
    non-str owner reads "" (HOS-604 review round 4, finding 4:1)."""
    return [(m[0], m[1] if isinstance(m[1], str) else "") for m in entries or ()
            if isinstance(m, tuple) and len(m) == 2 and isinstance(m[0], str) and m[0]]


def foreign_owners(model: str, entries) -> list[str]:
    """Every owner other than openai under which `entries` list `model`, sorted;
    an empty owner reads "empty"."""
    return sorted({owner or "empty" for m, owner in _str_entries(entries)
                   if m == model and owner != ASTRA_OWNER})


def owned_astra_ids(entries) -> list[str]:
    """The Astra ids every entry of which, in `entries`, reads owned by openai
    (HOS-604 review round 1, I3; round 3, A3). Prints nothing."""
    entries = _str_entries(entries)
    foreign = {model for model, owner in entries if owner != ASTRA_OWNER}
    return [model for model, owner in entries
            if is_astra(model) and owner == ASTRA_OWNER and model not in foreign]


# ============================================================
# The proxy catalog: probe and cache (moved from council_models)
# ============================================================

PROXY_MODELS_URL = "http://127.0.0.1:8317/v1/models"
HTTP_TIMEOUT = 8
# A short command probes once; a long-lived process sees a new model within
# this many seconds with no restart.
CATALOG_TTL = 3600.0
# After a failed probe the next one is tried this many seconds later, and the
# last good list keeps being served meanwhile (HOS-604 review round 3, A5).
FAIL_RETRY = 60.0

# (monotonic time, entries, cause) of the one probe _cached_catalog made; the
# cause is captured from that same call (HOS-604 review round 2, 2:1).
_catalog_kept: tuple[float, list[tuple[str, str]] | None, str | None] | None = None
# (monotonic time, entries) of the last probe that succeeded.
_last_good: tuple[float, list[tuple[str, str]]] | None = None
# Why the last probe returned None. Overwritten by EVERY probe, so only the
# probe's own caller may read it, right after the call.
_last_probe_cause: str | None = None
# ONE lock guards the probe, the cache check and the store of the probe's
# cause (HOS-604 deferral Z2; HOS-609 review round 1, 1:10 and 1:11): the
# review-eval worker pool calls into here from several threads, and a direct
# probe (council_freshness) must not reset the cause between a cached probe and
# its store. Re-entrant, because _cached_catalog calls probe_proxy_entries.
_catalog_lock = threading.RLock()

_warned: set[tuple[str, str, str]] = set()
_shape_only_warned: set[str] = set()


def _http_json(url, headers=None, timeout=HTTP_TIMEOUT):
    """The JSON body of a GET, or None with the cause in `_last_probe_cause`.
    `http.client.HTTPException` is neither an OSError nor a ValueError, so it
    is named (HOS-604 review round 1, I1)."""
    global _last_probe_cause
    req = urllib.request.Request(url, headers=headers or {})  # noqa: S310 - only PROXY_MODELS_URL, a fixed loopback http URL
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - same fixed loopback URL
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            json.JSONDecodeError, ValueError, RecursionError) as e:
        _last_probe_cause = f"{type(e).__name__}: {e}"
        return None


def _scrub_key(cause: str, key: str) -> str:
    """`cause` with the key, as text or as escaped header bytes, replaced by "[key]"."""
    escaped = repr(key.encode("latin-1", "backslashreplace"))[2:-1]
    for form in {key, escaped}:
        if form:
            cause = cause.replace(form, "[key]")
    return cause


def probe_proxy_entries() -> list[tuple[str, str]] | None:
    """GET the proxy /v1/models catalog as (id, owned_by) pairs; None on any failure.

    One HTTP request; prints nothing; the cause of a None is in
    `_last_probe_cause`, and the key never appears in it (HOS-604 round 3, A2).
    The key: CLIPROXY_API_KEY from the environment when set there, an empty
    exported value included (round 3, Z3); otherwise the FIRST assignment in
    the engine `.env`, read without touching `os.environ`, so an unreadable
    file is named as such (round 3, Z4; C7 moved the read to paths).
    """
    global _last_probe_cause
    with _catalog_lock:
        _last_probe_cause = None
        if "CLIPROXY_API_KEY" in os.environ:
            key = os.environ["CLIPROXY_API_KEY"]
        else:
            key, cause = read_env_value(get_workspace_root() / ".env", "CLIPROXY_API_KEY", default="", report=True)
            if cause is not None:
                _last_probe_cause = cause
                return None
        if not key:
            _last_probe_cause = "no CLIPROXY_API_KEY"
            return None
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
            _last_probe_cause = "CLIPROXY_API_KEY holds a control character"
            return None
        body = _http_json(PROXY_MODELS_URL, headers={"Authorization": f"Bearer {key}"})
        if _last_probe_cause is not None:
            _last_probe_cause = _scrub_key(_last_probe_cause, key)
        if not isinstance(body, dict):
            if _last_probe_cause is None:
                _last_probe_cause = "body is not an object"
            return None
        data = body.get("data")
        if not isinstance(data, list):
            _last_probe_cause = "data is not a list"
            return None
        entries = []
        for m in data:
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]:
                owner = m.get("owned_by")
                entries.append((m["id"], owner if isinstance(owner, str) else ""))
        return entries


def probe_proxy():
    """The ids of the proxy catalog; None on any failure (cause in `_last_probe_cause`)."""
    entries = probe_proxy_entries()
    return None if entries is None else [model for model, _ in entries]


def _good_entries(now: float):
    """The last good list while it is served past a failure (at most
    2 * CATALOG_TTL after it was read), else None."""
    if _last_good is not None and now - _last_good[0] < 2 * CATALOG_TTL:
        return _last_good[1]
    return None


def _cached_catalog() -> list[tuple[str, str]] | None:
    """The proxy catalog as (id, owned_by) pairs, kept CATALOG_TTL seconds.

    A failed probe never overwrites a good list: the failure is kept
    FAIL_RETRY seconds with its own cause, and the last good list is served
    meanwhile (HOS-604 review round 3, A5). Check, probe and store run under
    one lock (Z2), so two threads never interleave a probe and a store.
    """
    global _catalog_kept, _last_good
    with _catalog_lock:
        now = time.monotonic()
        if _catalog_kept is not None:
            kept_at, entries, cause = _catalog_kept
            if cause is None and now - kept_at < CATALOG_TTL:
                return entries
            if cause is not None and now - kept_at < FAIL_RETRY:
                return _good_entries(now)
        result = probe_proxy_entries()
        if result is not None:
            _last_good = (now, result)
            _catalog_kept = (now, result, None)
            if owned_astra_ids(result):
                _warned.clear()
            return result
        entries = _good_entries(now)
        _catalog_kept = (now, entries, _last_probe_cause)
        return entries


def _catalog_and_cause() -> tuple[list[tuple[str, str]] | None, str | None]:
    """The cached catalog and the cause kept with it, read under one lock."""
    with _catalog_lock:
        return _cached_catalog(), _kept_cause()


def entries() -> list[tuple[str, str]] | None:
    """The proxy catalog through the cache; None when unreadable."""
    return _cached_catalog()


def _kept_cause() -> str | None:
    """The cause kept with the cached result; None when nothing is kept."""
    kept = _catalog_kept
    return kept[2] if kept is not None else None


def _good_age() -> int | None:
    """Whole seconds since the last good list was read; None when there is none."""
    good = _last_good
    return None if good is None else int(time.monotonic() - good[0])


def _cause_type(cause: str) -> str:
    """The text before the first ": " of `cause`."""
    return cause.split(": ", 1)[0]


def _warn_once(role: str, kind: str, cause_type: str, text: str) -> None:
    key = (role, kind, cause_type)
    if key not in _warned:
        _warned.add(key)
        print(text, file=sys.stderr)


def _catalog_reset() -> None:
    """Forget the kept catalog, the last probe cause and every warning printed."""
    global _catalog_kept, _last_good, _last_probe_cause
    with _catalog_lock:
        _catalog_kept = None
        _last_good = None
        _last_probe_cause = None
        _warned.clear()
        _shape_only_warned.clear()


# ============================================================
# The roles file
# ============================================================

_path_override: Path | None = None
_doc_lock = threading.Lock()
# (path, mtime_ns, size, parsed document or None)
_doc_kept: tuple[str, int, int, dict | None] | None = None
_reported: set[tuple[str, str]] = set()


_LOADER = None
_MERGE_TAG = "tag:yaml.org,2002:merge"


class MergeKeyRefused(ValueError):
    """A `<<` merge key in the roles file. Merge keys are refused, not modelled:
    a merge source escapes the duplicate-key check, and two merge keys in one
    mapping pick one id silently (review round 4, 4:1 and 4:3). The roles file
    held none (HELM, MEASURED 2026-12-14), so each role is written out."""

    def __init__(self, line: int, what: str = "merge keys"):
        super().__init__(f"{what} are not supported in the roles file; write each role out "
                         f"(line {line})")
        self.line = line


def _refuse_merge_or_tag(text: str) -> None:
    """The text check that runs before any YAML parsing (review round 5, 5:2):
    a `<<`, or any `!` at all, on a line that is not a full-line comment
    refuses the whole file. The roles file needs neither, and a tag such as
    `!!set` builds a mapping the constructor check below never sees. Every
    `!` is refused, not only one that opens a token: in a flow mapping a tag
    may follow a quoted key's `:` with no blank (`{"roles":!!map ...}`, the
    security review of this round, MEASURED 2026-12-14), so no narrower
    pattern is safe. Only a line whose first non-blank character is `#` is
    skipped: a trailing comment is checked with its line, so a `#` inside a
    quoted string can never hide a merge key or a tag. Over-refusal is the
    safe side; the real roles file and the template hold no `!`."""
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if "<<" in line:
            raise MergeKeyRefused(number)
        if "!" in line:
            raise MergeKeyRefused(number, "explicit YAML tags (any `!`)")


def _yaml():
    """The PyYAML module; ImportError when it is not installed."""
    import yaml
    return yaml


def _unique_loader():
    """A SafeLoader that refuses a mapping holding the same key twice.

    PyYAML keeps the LAST of two equal keys silently, so a second `private:`
    under a role could switch its trust check off unseen (HOS-609 code review
    residue, remote_models.py:676). A duplicated key makes the whole file
    unreadable instead: every role then behaves as `error`. Built on first
    use, so this module imports without PyYAML.
    """
    global _LOADER
    if _LOADER is None:
        yaml = _yaml()

        class _UniqueKeyLoader(yaml.SafeLoader):
            pass

        _UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                                         _construct_unique_mapping)
        _LOADER = _UniqueKeyLoader
    return _LOADER


def _construct_unique_mapping(loader, node, deep=False):
    """A key written twice in one mapping is refused, and so is any `<<` merge
    key (MergeKeyRefused, with its line), before anything is flattened. This
    replaces code review max finding 4, which let a key override a merged one:
    the merge source itself escaped the check (review round 4, 4:1, 4:3)."""
    yaml = _yaml()
    seen = set()
    for key_node, _ in node.value:
        if key_node.tag == _MERGE_TAG:
            raise MergeKeyRefused(key_node.start_mark.line + 1)
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
        except TypeError:  # an unhashable key: SafeLoader refuses it below
            duplicate = False
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                f"found the duplicated key {key!r}", key_node.start_mark)
        if not isinstance(key, (list, dict)):
            seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


def _safe_load(text: str):
    """yaml.safe_load, refusing a merge key or an explicit tag by the text
    check first (MergeKeyRefused), then a duplicated key (ConstructorError, a
    YAMLError). Raises ImportError when PyYAML is not installed."""
    _refuse_merge_or_tag(text)
    loader = _unique_loader()(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def use_file(path: Path | None) -> None:
    """Read `path` instead of the registry's file (a scratch copy); None undoes it."""
    global _path_override, _doc_kept
    _path_override = Path(path) if path is not None else None
    _doc_kept = None


def _log_once(kind: str, where: str, text: str) -> None:
    if (kind, where) not in _reported:
        _reported.add((kind, where))
        print(f"remote_models: {text}", file=sys.stderr)


def config_path() -> Path | None:
    """The roles file's address, or None (logged once) when the registry cannot name it."""
    if _path_override is not None:
        return _path_override
    try:
        return data_path("remote-models")
    except (DataPathError, DataRootError) as exc:  # no data root is a public clone (code review residue :480)
        _log_once("registry", REGISTRY_NAME,
                  f"registry name {REGISTRY_NAME!r} unresolved ({type(exc).__name__}: {exc})")
        return None
    except ImportError as exc:
        # The registry is YAML too: before PyYAML exists on a fresh clone the
        # name cannot be resolved, and the roles file reads as absent (code
        # review max, finding 0).
        _log_once("registry", REGISTRY_NAME,
                  f"registry name {REGISTRY_NAME!r} unresolved (PyYAML is not installed: {exc})")
        return None


def _parse(path: Path) -> dict | None:
    """The parsed document, or None after one stderr line. Never raises."""
    where = str(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _log_once("file", where, f"roles file not found: {path}")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _log_once("file", where, f"roles file unreadable: {path} ({type(exc).__name__})")
        return None
    try:
        yaml = _yaml()
    except ImportError as exc:
        _log_once("yaml", where, f"{path}: PyYAML is not installed, file ignored ({exc})")
        return None
    try:
        data = _safe_load(text)
    except MergeKeyRefused as exc:
        _log_once("yaml", where, f"{path}: {exc}; file ignored, every role unavailable")
        return None
    except yaml.YAMLError as exc:
        _log_once("yaml", where, f"{path}: YAML syntax error, file ignored ({' '.join(str(exc).split())})")
        return None
    except Exception as exc:  # noqa: BLE001 - the reader never raises to a caller; logged, None
        _log_once("yaml", where, f"{path}: YAML value cannot be read, file ignored ({type(exc).__name__})")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("roles"), dict):
        _log_once("shape", where, f"{path}: the top level is not a map holding a `roles` map, file ignored")
        return None
    return data


def _document() -> tuple[dict | None, Path | None]:
    """(parsed document or None, its path). One stat per call; re-parsed when
    the mtime or size changed."""
    global _doc_kept
    path = config_path()
    if path is None:
        return None, None
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError as exc:
        _log_once("file", str(path), f"roles file not found or unreadable: {path} ({type(exc).__name__})")
        return None, path
    with _doc_lock:
        kept = _doc_kept
        if kept is not None and kept[0] == str(path) and (kept[1], kept[2]) == stamp:
            return kept[3], path
        doc = _parse(path)
        _doc_kept = (str(path), stamp[0], stamp[1], doc)
        return doc, path


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def roles() -> dict[str, dict]:
    """Every role map in the file, in file order; {} when it is unusable."""
    doc, _ = _document()
    if doc is None:
        return {}
    # An empty entry (`review-k3:` with no value) is a role with no fields, so
    # show lists it as empty (HOS-609 review round 1, 1:12). A role written as
    # a scalar or a list is listed too, with no fields, so `show` reports it as
    # malformed (resolve raises "not a map") and `get` names that, never an
    # unknown role (code review residue, remote_models.py:544).
    return {str(k): (v if isinstance(v, dict) else {}) for k, v in doc["roles"].items()}


def section(name: str) -> dict:
    """A top-level map other than `roles` (`benchmarks`, `proxy`); {} when absent."""
    doc, _ = _document()
    value = (doc or {}).get(name)
    return value if isinstance(value, dict) else {}


@dataclass
class Resolution:
    """How one role resolved: `model` (None when nothing resolved), `source`
    ("id", "rule", "floor" or None), and the role's policy fields."""
    role: str
    model: str | None
    source: str | None
    route: str
    private: bool
    on_missing: str
    entry: dict
    # (kind, cause type, text) of the floor warning `model` prints; None when
    # the floor was not used.
    warning: tuple | None = None


def _entry(role: str) -> tuple[dict, Path | None]:
    doc, path = _document()
    if doc is None:
        raise ModelUnavailable(f"{role}: the remote models file is missing or unreadable "
                               f"({path if path is not None else 'registry name ' + REGISTRY_NAME})",
                               role=role)
    if role not in doc["roles"]:
        raise ModelUnavailable(f"{role}: no such role in {path}", role=role)
    entry = doc["roles"][role]
    if entry is None:
        entry = {}
    if not isinstance(entry, dict):
        raise ModelUnavailable(f"{role}: its entry in {path} is not a map", role=role)
    return entry, path


def _policy(role: str, entry: dict, path) -> tuple[str, bool, str]:
    on_missing = entry.get("on_missing")
    if on_missing not in ON_MISSING:
        if on_missing is not None:
            _log_once(f"on_missing:{role}", str(path), f"{role}: on_missing {on_missing!r} is not "
                                                       f"skip or error; error is used")
        on_missing = "error"
    private = entry.get("private", True)
    if not isinstance(private, bool):
        _log_once(f"private:{role}", str(path), f"{role}: private {private!r} is not true or false; "
                                                f"true is used")
        private = True
    if not private and role not in NON_PRIVATE_ROLES:
        # The file can choose inside the trust list, never switch it off
        # (code review residue, remote_models.py:676).
        _log_once(f"private:{role}", str(path), f"{role}: private false is ignored, only "
                                                f"{', '.join(NON_PRIVATE_ROLES)} may carry it; true is used")
        private = True
    route = entry.get("route", "proxy")
    if route not in ROUTES:
        raise ModelUnavailable(f"{role}: route {route!r} in {path} is not proxy or anthropic",
                               role=role, on_missing=on_missing)
    return route, private, on_missing


def rule(role: str) -> str | None:
    """The role's rule ("newest-astra" or "claude-family:<family>"); None for a
    fixed id or no rule. Raises ModelUnavailable when the role is absent."""
    entry, _ = _entry(role)
    name = _text(entry.get("rule"))
    if not name:
        return None
    return f"{name}:{_text(entry.get('family'))}" if name == RULE_CLAUDE_FAMILY else name


def _by_rule(role: str, entry: dict, catalog, on_missing: str) -> tuple[str | None, tuple | None]:
    """(the id the role's rule resolves to, or None; the floor warning, or None).

    The floor warning is a (kind, cause type, text) triple that `model` prints
    only once the floor has passed the trust check, so no "uses its floor" line
    is printed for a floor the call then refuses (code review residue,
    remote_models.py:633). Raises ModelUnavailable on an unknown rule.
    """
    name = _text(entry.get("rule"))
    if name == RULE_NEWEST_ASTRA:
        if catalog is _READ_CACHE:
            catalog, cause = _catalog_and_cause()
        else:
            cause = _kept_cause()
        if catalog is None:
            cause = cause or "unknown cause"
            return None, ("unreadable", _cause_type(cause),
                          f"Warning: proxy model list unreadable ({cause}); {role} uses its floor.")
        if cause is not None:
            _warn_once(role, "stale list", _cause_type(cause),
                       f"Warning: proxy model list unreadable ({cause}); using the list read "
                       f"{_good_age()} s ago.")
        newest = newest_astra(owned_astra_ids(catalog))
        if newest is None:
            return None, ("no openai Astra", "catalog read",
                          f"Warning: proxy model list lists no {ASTRA_OWNER}-owned Astra; {role} uses its floor.")
        return newest, None
    if name == RULE_CLAUDE_FAMILY:
        family = _text(entry.get("family"))
        from scripts.utils import claude_models
        try:
            # The newest release WITHOUT a floor of its own: with no cache and
            # no Models API answer it returns None, and this role's YAML
            # `floor` is used (code review residue, remote_models.py:640).
            found = claude_models.newest(family)
        except (ValueError, RuntimeError, OSError) as exc:
            return None, ("claude-family", type(exc).__name__,
                          f"Warning: {role}: family {family!r} not resolved ({type(exc).__name__}: {exc}); "
                          f"the floor is used.")
        if found is None:
            return None, ("claude-family", "unresolved",
                          f"Warning: {role}: family {family!r} not resolved (no cache and no Models API "
                          f"answer); the floor is used.")
        return found, None
    raise ModelUnavailable(f"{role}: unknown rule {name!r} (known: {', '.join(RULES)})",
                           role=role, on_missing=on_missing)


def resolve(role: str, *, catalog=_READ_CACHE) -> Resolution:
    """Resolve one role WITHOUT the trust check: `id` over `rule` (A8), `floor`
    only when the rule cannot be resolved. `catalog` defaults to the cache; an
    explicit None is an unreadable catalog. Raises ModelUnavailable when the
    file or the role is unusable. Prints nothing about the floor: `model`
    does, once the floor passed the trust check."""
    entry, path = _entry(role)
    route, private, on_missing = _policy(role, entry, path)
    fixed = _text(entry.get("id"))
    if fixed:
        return Resolution(role, fixed, "id", route, private, on_missing, entry)
    if _text(entry.get("rule")):
        found, warning = _by_rule(role, entry, catalog, on_missing)
        if found:
            return Resolution(role, found, "rule", route, private, on_missing, entry)
        floor = _text(entry.get("floor"))
        if floor:
            return Resolution(role, floor, "floor", route, private, on_missing, entry, warning)
    return Resolution(role, None, None, route, private, on_missing, entry)


def model(role: str, *, catalog=_READ_CACHE) -> str:
    """The id to call for `role`; raises ModelUnavailable (see the module contract).

    The catalog is read ONCE, here, and that one list serves both the rule and
    the trust check, so the two never see different proxy answers (HOS-604
    C1, restored after the code review residue, remote_models.py:678).
    """
    if catalog is _READ_CACHE:
        entry, path = _entry(role)
        route, _, _ = _policy(role, entry, path)
        if route == "proxy":
            # An anthropic-route role never reads the proxy list, so it costs
            # no probe.
            catalog, _ = _catalog_and_cause()
    res = resolve(role, catalog=catalog)
    if res.model is None:
        raise ModelUnavailable(f"{role}: names no model (no id, and no rule or floor that resolves)",
                               role=role, on_missing=res.on_missing)
    if res.private:
        try:
            assert_trusted(res.model, route=res.route, catalog=catalog)
        except UntrustedModel as exc:
            raise UntrustedModel(f"{role}: {exc.reason}", role=role, on_missing=res.on_missing) from exc
    if res.warning is not None:
        kind, cause_type, text = res.warning
        _warn_once(role, kind, cause_type, text)
    return res.model


def assert_trusted_astra(model_id, *, catalog=_READ_CACHE) -> None:
    """Raise UntrustedModel unless `model_id` is an Astra id the trust check
    passes through the proxy (the ChatGPT voice calls the Astra family alone,
    as since HOS-604). Moved here from council_models (HOS-609 yard 2)."""
    if not is_astra(model_id):
        raise UntrustedModel(f"refusing {model_id!r}: not a gpt-N or gpt-N.M -astra id")
    assert_trusted(model_id, route="proxy", catalog=catalog)


def consult_model(model_id, role: str, *, default_role: str) -> str:
    """The id a consult wrapper whose own role is `default_role` may send for
    `role`, with `model_id` the explicit `--model` (None or "" for none).

    `role` must be a role of the file. Only the wrapper's own role keeps its
    `private: false` policy; any other role the caller names is checked as
    private, so `--role` can never borrow another voice's open policy to send
    company context unchecked (HOS-609 yard 2 review round 1, 1:7). The id is
    checked against the route it is SENT on, the proxy, never the role's
    configured route, whether it came from the role or from `--model`
    (review round 2, 2:2). Raises ModelUnavailable or UntrustedModel before
    anything is sent."""
    if role not in roles():
        raise ModelUnavailable(f"{role}: not a role of {config_path()}", role=role)
    chosen = model_id or model(role)
    private, on_missing = True, "error"
    if role == default_role:
        try:
            entry, path = _entry(role)
            _, private, on_missing = _policy(role, entry, path)
        except ModelUnavailable as exc:
            # An unreadable policy is treated as private, and said (code
            # review max, finding 9).
            _log_once(f"policy:{role}", str(config_path()),
                      f"{role}: policy unreadable ({exc.reason}); checked as private")
            private, on_missing = True, "error"
    if private:
        try:
            assert_trusted(chosen, route="proxy")
        except UntrustedModel as exc:
            raise UntrustedModel(f"{role}: {exc.reason}", role=role, on_missing=on_missing) from exc
    return chosen


def show() -> list[dict]:
    """One row per role: role, source, the configured id, rule and floor, the
    resolved id, trusted (True, False, or None when not checked), private,
    on_missing, empty, and the error when it did not resolve."""
    rows = []
    for name, entry in roles().items():
        row = {"role": name, "id": _text(entry.get("id")), "rule": rule_text(entry),
               "floor": _text(entry.get("floor")), "label": _text(entry.get("role")),
               "source": None, "model": None, "trusted": None, "private": None,
               "on_missing": None, "empty": False, "error": None}
        try:
            res = resolve(name)
        except ModelUnavailable as exc:
            row.update(error=exc.reason, on_missing=exc.on_missing)
            rows.append(row)
            continue
        row.update(source=res.source, model=res.model, private=res.private,
                   on_missing=res.on_missing, empty=res.model is None)
        if res.model is not None:
            try:
                assert_trusted(res.model, route=res.route)
                row["trusted"] = True
            except UntrustedModel as exc:
                row["trusted"] = False
                if res.private:
                    row["error"] = exc.reason
        rows.append(row)
    return rows


def rule_text(entry: dict) -> str:
    name = _text(entry.get("rule"))
    if name == RULE_CLAUDE_FAMILY:
        return f"{name} {_text(entry.get('family'))}".strip()
    return name


def check() -> list[dict]:
    """The read-only freshness check (council_freshness.assess)."""
    from scripts.utils import council_freshness
    return council_freshness.assess()


# ============================================================
# The one writer (scripts/models.py set)
# ============================================================

SET_FIELDS = ("id", "floor")
# An id as the proxy and the Anthropic API spell one: no space, quote, `#` or
# YAML flow character, so the in-place edit never needs quoting.
_ID_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*")
# Every exception a YAML parse can raise for a bad file: a constructor raises
# ValueError for `note: 2026-02-30` and TypeError for some tags, outside
# YAMLError (HOS-609 review round 1, 1:14). Built by _parse_errors on use.


def _parse_errors() -> tuple[type[BaseException], ...]:
    return (_yaml().YAMLError, ValueError, TypeError)


class UnknownRole(KeyError):
    """`set_value` was given a role the file does not hold."""


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _code(line: str) -> str:
    """The line without its comment and trailing space, for locating keys."""
    return line.split("#", 1)[0].rstrip()


class ShapeRefused(RuntimeError):
    """The role is written in a shape the writer does not model; nothing was
    written, and the message says to edit the role by hand."""


def _role_key(code: str, role: str) -> str | None:
    """"block" for `role:` alone on its line, "other" for `role:` followed by
    anything (a flow mapping, an anchor, an alias, a tag), None otherwise."""
    key = code.strip()
    for name in (role, f"'{role}'", f'"{role}"'):
        if key == f"{name}:":
            return "block"
        if key.startswith(f"{name}:") and key[len(name) + 1:][:1] in (" ", "\t", "{", "&", "*", "!"):
            return "other"
    return None


# A field whose value is a YAML block scalar: `|` or `>`, with any chomping
# and indent indicator, and an optional comment (HOS-609 review round 2, 2:6).
_BLOCK_SCALAR = re.compile(r"^\s*[^\s#:][^:]*:\s*[|>][+-]?[1-9]?[+-]?\s*(#.*)?$")


def _role_block(lines: list[str], role: str) -> tuple[int, int, str | None, str]:
    """(the role key's line, the end of its block, its fields' indent or None,
    "block" or "other").

    The role keys are the lines at the indent of the first line under
    `roles:`, whatever that indent is, as the YAML parser reads them (HOS-609
    review round 1, 1:13). A key with anything after its colon is "other",
    which the writer refuses (round 3). Lines inside a block scalar (`note: |`)
    belong to it, even when they start with `#` (2:6). Raises UnknownRole when
    no such key is found.
    """
    roles_at = next((i for i, line in enumerate(lines)
                     if _indent(line) == 0 and _code(line) == "roles:"), None)
    if roles_at is None:
        raise UnknownRole(role)
    child = None
    start = None
    form = "block"
    for i in range(roles_at + 1, len(lines)):
        code = _code(lines[i])
        if not code:
            continue
        ind = _indent(lines[i])
        if ind == 0:
            break
        if child is None:
            child = ind
        if ind == child:
            found = _role_key(code, role)
            if found:
                start, form = i, found
                break
    if start is None:
        raise UnknownRole(role)
    role_ind = _indent(lines[start])
    end = start + 1
    scalar_ind = None
    i = start + 1
    while i < len(lines):
        line = lines[i]
        if scalar_ind is not None:
            if not line.strip() or _indent(line) > scalar_ind:
                end = i + 1
                i += 1
                continue
            scalar_ind = None
        code = _code(line)
        if not code:
            i += 1
            continue
        if _indent(line) <= role_ind:
            break
        end = i + 1
        if _BLOCK_SCALAR.match(line):
            scalar_ind = _indent(line)
        i += 1
    if form != "block":
        return start, start + 1, None, form
    return start, end, _field_indent(lines, start, end), form


def _field_indent(lines: list[str], start: int, end: int) -> str | None:
    for line in lines[start + 1:end]:
        if _code(line):
            return line[:_indent(line)]
    return None


def _refuse(role: str, why: str) -> ShapeRefused:
    return ShapeRefused(f"role {role}: {why}; edit this role by hand")


def _edit_text(text: str, role: str, field: str, value: str, *, present: bool) -> str:
    """`text` with the role's field set to `value`, in the one shape the writer
    models (HOS-609 review round 3): the role a block mapping, `role:` alone on
    its line with its fields indented under it, and the field a plain scalar
    on one line, or absent (`present` False).

    A plain field's line is replaced in place, its comment kept; a blank
    `id:` becomes `id: value` (1:15). An absent field is inserted after the
    role's last field, after any block scalar that field ends with (2:6).
    Every other shape raises ShapeRefused: a flow mapping such as `role: {}`,
    an anchor, alias or tag on the role or the field, a field that is a block
    scalar or a quoted value, or a field the parser sees but no line holds.
    An empty quoted value (`""` or `''`, as the template writes it) is filled
    in place like a blank one (CR8).
    """
    lines = text.splitlines(keepends=True)
    start, end, indent, form = _role_block(lines, role)
    if form != "block":
        raise _refuse(role, "it is not written as a block mapping (`role:` alone on its line)")
    if indent is None:
        indent = " " * (_indent(lines[start]) + 2)
    key_re = re.compile(rf"^{re.escape(indent)}{field}:(?:[ \t]|$)")
    field_re = re.compile(rf"^{re.escape(indent)}{field}:[ \t]*([^#\r\n]*?)([ \t]+#[^\r\n]*)?(\r?\n)?$")
    scalar_ind = None
    for i in range(start + 1, end):
        line = lines[i]
        if scalar_ind is not None:
            if not line.strip() or _indent(line) > scalar_ind:
                continue
            scalar_ind = None
        if key_re.match(line):
            m = field_re.match(line)
            current = m.group(1).strip() if m else ""
            # An empty quoted scalar, as the template writes one, is filled as
            # if absent; every other quoted value stays refused (CR8).
            empty_quoted = current in ('""', "''")
            if m is None or (not empty_quoted and current[:1] in ("|", ">", "&", "*", "!", "'", '"', "{", "[")):
                raise _refuse(role, f"its {field} is not a plain one-line value")
            lines[i] = f"{indent}{field}: {value}{m.group(2) or ''}{m.group(3) or ''}"
            return "".join(lines)
        if _BLOCK_SCALAR.match(line):
            scalar_ind = _indent(line)
    if present:
        raise _refuse(role, f"its {field} is set in a form whose line cannot be found")
    last = end - 1
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    lines.insert(last + 1, f"{indent}{field}: {value}\n")
    return "".join(lines)


def _comments(text: str) -> Counter:
    """Every comment line and trailing comment of `text`, as written, from its
    `#` to the end of the line (HOS-609 review round 3). A `#` inside a block
    scalar or a quoted value is counted as well; the writer never edits those,
    so they compare equal on both sides."""
    return Counter(line[line.index("#"):].rstrip("\r\n") for line in text.splitlines() if "#" in line)


def _anchored(text: str) -> bool:
    """True when the YAML holds any anchor (`&name`) or alias (`*name`) node,
    read from the parser's events, never from the text (HOS-609 review round
    4, 4:2): an edit under an anchor changes every role that aliases it."""
    yaml = _yaml()
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            return True
    return False


def _load_roles(text: str, where: Path) -> dict:
    try:
        parse_errors = _parse_errors()
    except ImportError as exc:
        raise RuntimeError(f"refusing to rewrite {where}: PyYAML is not installed ({exc})") from exc
    try:
        if _anchored(text):
            raise ShapeRefused("the roles file holds a YAML anchor or alias, so one edit could "
                               "change another role; edit this role by hand")
        doc = _safe_load(text)
    except (ShapeRefused, MergeKeyRefused) as exc:
        raise RuntimeError(f"refusing to rewrite {where}: {exc}") from exc
    except parse_errors as exc:
        raise RuntimeError(f"refusing to rewrite {where}: it does not parse ({type(exc).__name__})") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("roles"), dict):
        raise RuntimeError(f"refusing to rewrite {where}: no `roles` map")
    return doc


def _open_parent(where: Path) -> int:
    """A directory fd of `where`'s parent, opened with O_NOFOLLOW (review round
    10, 10:1). Every later step of the write is made relative to this fd, so a
    parent swapped for a symlink after the check cannot redirect the write.
    The parent is opened as given, never resolved first: resolving would
    follow a symlinked parent before O_NOFOLLOW could refuse it (review
    round 1 of yard 2, 1:19)."""
    parent = where.parent
    try:
        return os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RuntimeError(f"refusing to rewrite {where}: its directory cannot be opened "
                           f"({type(exc).__name__})") from exc


def _is_shared_file(dir_fd: int, name: str, where: Path) -> bool:
    """True when `name` in the directory `dir_fd` is the registry's own roles
    file, or that cannot be told.

    Decided from the opened directory, never from a path that could be
    re-resolved: the directory is the shared file's directory (same device and
    inode) and the name is its name, or the entry and the shared file are one
    inode (a hard link). The registry's address is read from `data_path`, never
    `config_path`, so a `use_file` copy does not hide it. An unresolvable
    registry address counts as shared: the guard fails closed (review round 9,
    9:1; round 10, 10:1).
    """
    try:
        shared = data_path("remote-models").resolve()
    except (RuntimeError, OSError) as exc:  # DataPathError and DataRootError are RuntimeErrors
        _log_once("registry", REGISTRY_NAME,
                  f"registry name {REGISTRY_NAME!r} unresolved ({type(exc).__name__}: {exc}); "
                  f"treating {where} as the shared roles file")
        return True
    try:
        here = os.fstat(dir_fd)
        try:
            home = os.stat(shared.parent)
        except FileNotFoundError:
            home = None
        if home is not None and (here.st_dev, here.st_ino) == (home.st_dev, home.st_ino) \
                and name == shared.name:
            return True
        try:
            target = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            other = os.stat(shared)
        except FileNotFoundError:
            return False
        return (target.st_dev, target.st_ino) == (other.st_dev, other.st_ino)
    except OSError as exc:
        _log_once("samefile", str(where),
                  f"cannot compare {where} with {shared} ({type(exc).__name__}); "
                  f"treating it as the shared roles file")
        return True


def set_values(changes: list[tuple[str, str, str]], *, path: Path | None = None) -> list[str | None]:
    """Apply every (role, field, value) to the roles file, or none of them.

    Every change is validated first: the field is id or floor, the value a
    plain id, the role present, and an id the trust check refuses on a
    `private` role is refused (UntrustedModel, against the cached catalog:
    one probe at most). Then all edits are made in memory, and the result
    must parse back to the original document with exactly these values
    changed: a field the edit did not name that reads differently, a note
    included, refuses the write (HOS-609 review round 2, 2:6). The file is
    written once (round 1, 1:5). Every comment and every other line is kept.

    The read-modify-write holds an exclusive lock on `<file>.lock` beside the
    file (fcntl), and the new text goes to a unique temp file in the same
    directory before os.replace, so two writers never interleave (1:16). An
    OSError while writing or replacing becomes a RuntimeError naming its
    cause, the temp file is removed, and the original is left as it was
    (2:7). Every file step runs relative to a directory fd of the parent,
    opened with O_NOFOLLOW, and the file, its lock and the temp file are opened
    with O_NOFOLLOW, so a symlink swapped in after the shared-file check cannot
    redirect the write; a symlink as the file itself is refused (round 10,
    10:1).

    A write to the registry's shared file is refused outside the main clone
    (HOS-609 final round, CR1), however it was named: no path, `path=` or a
    `use_file` copy that resolves to it (review round 9, 9:1). A role whose rule is newest-astra takes only an Astra id or
    floor (CR5).

    Raises ValueError (field or value), UnknownRole, UntrustedModel, or
    RuntimeError when the file is missing, does not parse, cannot be written,
    or is the shared file outside the main clone; in every case nothing was
    written. Returns the old values, in order.
    """
    checked = []
    for role, field, value in changes:
        if field not in SET_FIELDS:
            raise ValueError(f"field {field!r} is not one of {', '.join(SET_FIELDS)}")
        value = value.strip() if isinstance(value, str) else ""
        if not _ID_TEXT.fullmatch(value):
            raise ValueError(f"{value!r} is not a model id (letters, digits and . _ : / + - only)")
        checked.append((role, field, value))
    where = Path(path) if path is not None else config_path()
    if where is None:
        raise RuntimeError(f"registry name {REGISTRY_NAME!r} is unresolved")
    dir_fd = _open_parent(where)
    try:
        olds = _set_values_at(dir_fd, where, checked)
    finally:
        os.close(dir_fd)
    global _doc_kept
    with _doc_lock:
        _doc_kept = None
    return olds


def _set_values_at(dir_fd: int, where: Path, checked: list[tuple[str, str, str]]) -> list[str | None]:
    """The body of `set_values`, every file step relative to `dir_fd` with
    O_NOFOLLOW on the final component (review round 10, 10:1). Returns the
    old values, in order."""
    name = where.name
    if _is_shared_file(dir_fd, name, where):
        # The registry's roles file is shared: HELM's running processes read
        # it, so only HELM writes it (HOS-609 final round, CR1). Decided from
        # the destination, never from how it was named: `--file` or `path=`
        # pointing at the shared file is refused too (review round 9, 9:1).
        try:
            require_main_clone(__file__)
        except SystemExit as exc:
            raise RuntimeError(f"refusing to rewrite {where}: the shared roles file is written "
                               f"from HELM (the main clone) only; pass --file with a copy at another path") from exc
    try:
        lock_fd = os.open(name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd)
    except OSError as exc:
        raise RuntimeError(f"refusing to rewrite {where}: its lock file cannot be opened "
                           f"({type(exc).__name__})") from exc
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise RuntimeError(f"refusing to rewrite {where}: its lock cannot be taken "
                               f"({type(exc).__name__})") from exc
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            # A symlink as the file itself is refused here: ELOOP under O_NOFOLLOW.
            raise RuntimeError(f"refusing to rewrite {where}: it cannot be read ({type(exc).__name__})") from exc
        doc = _load_roles(text, where)
        expected = copy.deepcopy(doc)
        old = []
        for role, field, value in checked:
            if role not in doc["roles"]:
                raise UnknownRole(role)
            entry = doc["roles"][role] or {}
            if not isinstance(entry, dict):
                raise RuntimeError(f"refusing to rewrite {where}: role {role} is not a map")
            route, private, on_missing = _policy(role, entry, where)
            # A newest-astra role is called with an Astra id only, so it takes
            # no other id or floor (HOS-609 final round, CR5).
            if _text(entry.get("rule")) == RULE_NEWEST_ASTRA and not is_astra(value):
                raise ValueError(f"{role} has rule {RULE_NEWEST_ASTRA} and takes only a gpt-N or "
                                 f"gpt-N.M -astra id, not {value!r}")
            if private:
                try:
                    assert_trusted(value, route=route)
                except UntrustedModel as exc:
                    raise UntrustedModel(f"{role}: {exc.reason}", role=role, on_missing=on_missing) from exc
            old.append(_text(entry.get(field)) or None)
            if not isinstance(expected["roles"][role], dict):
                expected["roles"][role] = {}
            expected["roles"][role][field] = value
        new_text = text
        for role, field, value in checked:
            try:
                present = field in (doc["roles"][role] or {})
                new_text = _edit_text(new_text, role, field, value, present=present)
            except ShapeRefused as exc:
                raise RuntimeError(f"refusing to rewrite {where}: {exc}") from exc
            except UnknownRole as exc:
                raise RuntimeError(f"refusing to rewrite {where}: role {role} parses but its line "
                                   f"cannot be located for an in-place edit; edit it by hand") from exc
        back = _load_roles(new_text, where)
        if back != expected:
            raise RuntimeError(f"refusing to rewrite {where}: the edited text does not read back as "
                               f"the original with only the named values changed")
        lost = _comments(text) - _comments(new_text)
        if lost:
            raise RuntimeError(f"refusing to rewrite {where}: the edit would change or drop "
                               f"{sum(lost.values())} comment(s) of the original")
        _write_replace(dir_fd, name, where, new_text)
    finally:
        os.close(lock_fd)
    return old


def _write_replace(dir_fd: int, name: str, where: Path, new_text: str) -> None:
    """Write `new_text` to a unique temp file beside `name` in `dir_fd`, then
    os.replace, both relative to that directory fd. An OSError is reported as
    RuntimeError with its cause; the temp file is removed and the file is
    untouched (2:7)."""
    tmp = None
    try:
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode & 0o777
        tmp = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
            os.fchmod(fh.fileno(), mode)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError as exc:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            except OSError as cleanup:
                print(f"remote_models: temp file {tmp} beside {where} not removed "
                      f"({type(cleanup).__name__})", file=sys.stderr)
        reason = exc.strerror or type(exc).__name__
        raise RuntimeError(f"refusing to rewrite {where}: writing failed ({type(exc).__name__}: "
                           f"{reason}); the file was left as it was") from exc


def set_value(role: str, field: str, value: str, *, path: Path | None = None) -> str | None:
    """One change through `set_values`; returns the old value."""
    return set_values([(role, field, value)], path=path)[0]
