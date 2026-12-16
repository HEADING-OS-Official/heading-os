#!/usr/bin/env python3
"""
claude_models.py - resolve a Claude model FAMILY to the newest release in it.

Callers ask for a family ("opus", "sonnet", "haiku", "fable"), never a version.
`latest("sonnet")` returns whatever the newest Sonnet is on the day it runs, so
a new flagship reaches every caller with no code edit and no config bump.

Why a resolver rather than a constant. Every Claude model id is a PINNED
snapshot, including the dateless ones: `claude-sonnet-5` is a specific release,
not an evergreen pointer to "current Sonnet". So there is no literal anyone can
type that stays correct. The only thing that stays correct is a lookup, and the
Models API is the lookup Anthropic ships for exactly this: it returns models
newest-first with a `created_at`, so "newest in this family" is a filter and a
max, not a guess.

Resolution order, first hit wins (`newest`):

  1. A fresh entry in the local cache (TTL below), so the common path costs no
     network call.
  2. A live Models API call, which refills the cache.
  3. A stale cache entry, when the API is unreachable.

`latest` adds one step after those: 4. the `floor` of the role
`claude-<family>` in the remote models file (registry name `remote-models`,
scripts/utils/remote_models.py). No model name is written in this module
(the operator, 2026-12-13; HOS-609 yard 2 removed the BASELINE table and the
`config/claude-models.json` override, whose job is now an `id` on that role).
With no cache, no API answer and no floor, `latest` raises RuntimeError naming
the role and the file; it never substitutes a name of its own.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from scripts.utils.data_path import DataPathError, data_path, data_write_dir  # noqa: E402
from scripts.utils.user_agent import user_agent  # noqa: E402
from scripts.utils import remote_models  # noqa: E402

class ClaudeModelUnresolved(RuntimeError):
    """`latest` found no id: no pin, no cache, no Models API answer and no
    floor in the remote models file. The one error an install-time caller
    catches and reports (code review max, finding 1); no model name is
    written in code to stand in for it."""


# The families a caller may ask for. A family is a capability tier, not a
# release: "opus" means heaviest reasoning, "haiku" means fastest, and which
# concrete model serves that tier is this module's problem, not the caller's.
FAMILIES = ("opus", "sonnet", "haiku", "fable")

# The fallback rule for which models think whether or not the request asks
# them to: every Fable, and Opus, Sonnet and Haiku from generation 5 on. It
# answers only when the cached Models API capabilities (`_cached_capabilities`)
# do not name the model; where they do, `capabilities.thinking.types.adaptive`
# and `capabilities.effort` decide. MEASURED 2026-11-17 in the list response:
# claude-haiku-5-5, claude-sonnet-5-5, claude-opus-5-5 and claude-fable-5-2
# report adaptive thinking and effort supported; claude-haiku-4-5-20251001
# reports neither. A thinking model runs adaptive thinking when `thinking` is
# omitted. Three things follow for every direct SDK call, and
# `request_params` below is where they are decided once instead of per caller.
#   - Thinking tokens count toward `max_tokens` even when no thinking text comes
#     back, so a cap sized for a thinking-off model cuts the reply to nothing.
#   - `output_config.effort` is the control for how much it thinks, and the
#     default differs by model (`medium` on Opus 5.5, `high` elsewhere), so it
#     is set explicitly rather than inherited.
#   - No model receives `temperature`, `top_p` or `top_k` from
#     `request_params`: per the Claude API migration guide for API version
#     2026-10-21, which anthropic 2.x sends, a Messages request carrying one
#     returns 400 on every model, Haiku 4.5 included.
# Haiku 4.5 is the opposite on the second point: it runs without thinking
# unless asked, and rejects `effort` (Models API capabilities, MEASURED
# 2026-11-17). Haiku 5.5 thinks by default: sent the thinking-off shape with
# `max_tokens` 250 it returned stop_reason `max_tokens` with a thinking block
# only (MEASURED 2026-11-17), which is why haiku is in this tuple.
THINKING_FAMILIES = ("opus", "sonnet", "haiku", "fable")

# Room for thinking plus the reply on a non-streaming call. 16000 is the
# reference's default for non-streaming requests: above it the SDK starts to
# warn about HTTP timeouts, below it a hard turn can spend the cap on thinking.
THINKING_MAX_TOKENS = 16000

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

CACHE_NAME = "claude-models.json"
CACHE_TTL_SECONDS = 24 * 60 * 60
API_URL = "https://api.anthropic.com/v1/models?limit=100"
API_TIMEOUT_SECONDS = 8


def cache_path() -> Path | None:
    """The day's cached answer, in the data repository; None where there is none.

    `runtime:claude-models/cache`. It was `<engine>/.cache/claude-models.json`
    until 2026-09-25, when HOS-5 section 7 took every artifact out of the engine
    checkout. A public clone has no data repository, so it resolves uncached:
    every call asks the API or falls to the role's floor.
    """
    try:
        return data_path("runtime:claude-models/cache") / CACHE_NAME
    except (DataPathError, ImportError) as exc:
        # ImportError: the registry is YAML, and PyYAML is not installed yet
        # on a fresh clone (code review max, finding 0).
        print(f"claude_models: no cache on this tree ({exc}); resolving uncached",
              file=sys.stderr)
        return None


def _read_json(path: Path) -> dict:
    """Read a JSON object, returning {} on any failure. Never raises."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        print(f"Warning: could not read {path} ({e}); ignoring it.", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def _api_key() -> str | None:
    """The Anthropic key from the environment or `.env`, or None if absent.

    A missing key is a normal state, not an error: a public clone has none, and
    the caller gets the role's floor from the remote models file.
    """
    # `key.strip()`, not `key`, decides whether the environment answered. A
    # variable set to whitespace - the ordinary result of
    # `export ANTHROPIC_API_KEY="$VAR"` in a wrapper where `$VAR` is empty-but-
    # spaced - is truthy, so this returned None immediately and the `.env`
    # fallback below never ran, even with a valid key sitting in the file.
    # MEASURED 2026-08-30: `ANTHROPIC_API_KEY=" "` yielded None while
    # `ANTHROPIC_API_KEY=""` correctly read the key out of `.env`. The failure
    # is silent - `fetch_from_api` returns `{}` before printing anything when
    # there is no key - so every resolution degrades to cache or the floor with
    # nothing said.
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key and key.strip():
        return key.strip()
    try:
        from scripts.utils.paths import load_env

        load_env()
    except Exception:  # noqa: BLE001 - env loading is best-effort by design
        return None
    key = os.environ.get("ANTHROPIC_API_KEY")
    return key.strip() if key else None


def _parts(model_id: str) -> list[str] | None:
    """The dash-separated parts of a Claude id (the trust list's claude family
    shape, remote_models.family_of), or None for any other id."""
    fam = remote_models.family_of(model_id)
    if fam is None or fam.name != "claude":
        return None
    return model_id.split("-")


def _family_of(model_id: str) -> str | None:
    """Which family a model id belongs to, or None if it is not one of ours."""
    parts = _parts(model_id)
    if parts is None or len(parts) < 3 or parts[1] not in FAMILIES:
        return None
    return parts[1]


def _major_version(model_id: str) -> int | None:
    """The first numeric segment after the family: the release's generation."""
    if _family_of(model_id) is None:
        return None
    head = _parts(model_id)[2]
    return int(head) if head.isdigit() else None


def _capabilities(model_id: str) -> dict | None:
    """The cached Models API capabilities of `model_id`, or None if unlisted.

    Never fetches: the cache file is read at most once per process into
    `_CAPABILITIES_MEMO`, which `_write_cache` and a refresh reset.
    """
    global _CAPABILITIES_MEMO
    if _CAPABILITIES_MEMO is None:
        _CAPABILITIES_MEMO = _cached_capabilities()
    return _CAPABILITIES_MEMO.get(model_id)


def _thinks_by_rule(model_id: str) -> bool:
    """The fallback rule: every Fable; Opus, Sonnet, Haiku from generation 5."""
    family = _family_of(model_id)
    if family == "fable":
        return True
    if family in THINKING_FAMILIES:
        major = _major_version(model_id)
        return major is not None and major >= 5
    return False


def thinks(model_id: str) -> bool:
    """True where `model_id` runs adaptive thinking without being asked to.

    Answered from the cached Models API field
    `capabilities.thinking.types.adaptive.supported` where the model is listed
    there; otherwise by the rule: every Fable, and Opus, Sonnet or Haiku from
    generation 5 on (Haiku 5.5 thinks by default, MEASURED 2026-11-17). An
    older literal id handed to a CLI flag for a reproduction
    (`claude-sonnet-4-5`, `claude-haiku-4-5-20251001`) is False, so it keeps
    the thinking-off request shape it was written for.
    """
    caps = _capabilities(model_id)
    if caps is not None:
        return caps["adaptive"]
    return _thinks_by_rule(model_id)


def takes_effort(model_id: str) -> bool:
    """True where `model_id` accepts `output_config.effort`.

    Answered from the cached Models API field `capabilities.effort.supported`
    where the model is listed there; otherwise by the same rule as `thinks`.
    MEASURED 2026-11-17: Haiku 4.5 reports effort unsupported, Haiku 5.5 and
    the current Opus, Sonnet and Fable report it supported.
    """
    caps = _capabilities(model_id)
    if caps is not None:
        return caps["effort"]
    return _thinks_by_rule(model_id)


def forced_tool_choice_ok(model_id: str) -> bool:
    """Whether a `tool_choice` of `{"type": "tool"}` or `"any"` is safe to send.

    Opus 5.5 and Fable 5.1 reject forced tool choice with a 400; Opus 5 and
    Fable 5 accept it; the reference read 2026-09-27 does not say for Sonnet 5.
    `latest()` moves a family to its next release with no code edit, so the
    answer is decided by whether the model thinks, not by today's release:
    only a thinking-off model is forced. Haiku 5.5 thinks (Models API
    capabilities, MEASURED 2026-11-17), so it gets `auto` like the others;
    Haiku 4.5 does not, and is still forced. A thinking model gets `auto` plus a
    prompt that names the tool, and the caller must check a call was made.
    """
    return not thinks(model_id)


def request_params(
    model_id: str,
    *,
    max_tokens: int,
    effort: str,
    temperature: float | None = None,
    output_schema: dict | None = None,
) -> dict:
    """The model-dependent keyword arguments for one `messages.create` call.

    `max_tokens` is what the caller needs for the VISIBLE reply. On a thinking
    model it is raised to `THINKING_MAX_TOKENS`, because thinking is billed
    against the same cap. `effort` is sent only where the model accepts it,
    which `takes_effort` decides.
    `temperature` is accepted and ignored, never sent for any model, so existing
    callers keep working. `output_schema`, a JSON schema, becomes structured output
    (`output_config.format`), which Haiku 4.5 and every thinking family support.
    """
    if effort not in EFFORT_LEVELS:
        raise ValueError(f"Unknown effort {effort!r}. Known: {', '.join(EFFORT_LEVELS)}")
    params: dict = {}
    output_config: dict = {}
    if thinks(model_id):
        params["max_tokens"] = max(max_tokens, THINKING_MAX_TOKENS)
    else:
        params["max_tokens"] = max_tokens
    if takes_effort(model_id):
        output_config["effort"] = effort
    # `temperature` is never put in the request, for any model, not even
    # through `extra_body`: on API version 2026-10-21 (anthropic 2.x) a
    # Messages request carrying it returns 400 on every model, per the Claude
    # API migration guide. The keyword stays in the signature, ignored.
    if output_schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": output_schema}
    if output_config:
        params["output_config"] = output_config
    return params


def fetch_from_api() -> dict:
    """Newest model per family from the live Models API. {} on any failure.

    The API returns models newest-first and carries `created_at`, so the newest
    member of a family is a max over that field rather than a naming heuristic.
    Sorting explicitly instead of trusting list order keeps the answer right if
    the ordering contract ever changes.

    As a side effect it sets `_FETCHED_CAPABILITIES` to
    `{model_id: {"adaptive": bool, "effort": bool}}` for every listed model of
    a family, from `capabilities.thinking.types.adaptive.supported` and
    `capabilities.effort.supported`; a model missing either bool is skipped.
    The return value stays the family map alone.
    """
    global _FETCHED_CAPABILITIES
    key = _api_key()
    if not key:
        return {}
    request = urllib.request.Request(
        API_URL,
        headers={"anthropic-version": "2023-06-01", "x-api-key": key,
                 "User-Agent": user_agent()},
    )
    try:
        # noqa S310: API_URL is a module constant, https, never caller-supplied.
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:  # noqa: S310
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, TimeoutError) as e:
        print(f"Warning: Models API unreachable ({e}); using the cached list or the "
              f"remote models file's floor.", file=sys.stderr)
        return {}

    newest: dict[str, tuple[str, str]] = {}
    capabilities: dict[str, dict] = {}
    for entry in payload.get("data") or []:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        created = entry.get("created_at") or ""
        if not isinstance(model_id, str) or not isinstance(created, str):
            continue
        family = _family_of(model_id)
        if family is None:
            continue
        caps = _capability_pair(entry.get("capabilities"))
        if caps is not None:
            capabilities[model_id] = caps
        if family not in newest or created > newest[family][1]:
            newest[family] = (model_id, created)
    _FETCHED_CAPABILITIES = capabilities
    return {family: model_id for family, (model_id, _) in newest.items()}


def _capability_pair(raw: object) -> dict | None:
    """`{"adaptive": bool, "effort": bool}` from a Models API `capabilities`
    object, or None unless both fields are present and both are bool."""
    if not isinstance(raw, dict):
        return None
    thinking = raw.get("thinking")
    types = thinking.get("types") if isinstance(thinking, dict) else None
    adaptive = types.get("adaptive") if isinstance(types, dict) else None
    adaptive_ok = adaptive.get("supported") if isinstance(adaptive, dict) else None
    effort = raw.get("effort")
    effort_ok = effort.get("supported") if isinstance(effort, dict) else None
    if not isinstance(adaptive_ok, bool) or not isinstance(effort_ok, bool):
        return None
    return {"adaptive": adaptive_ok, "effort": effort_ok}


# Capabilities seen by the last `fetch_from_api` in this process, which
# `_write_cache` persists beside the family map.
_FETCHED_CAPABILITIES: dict[str, dict] = {}

# Per-process memo of the cached capabilities, read by `thinks` and
# `takes_effort`. None means not read yet; a cache write or a refresh resets it.
_CAPABILITIES_MEMO: dict[str, dict] | None = None

# Per-process memo. A resolution costs a file read at best and an 8-second API
# timeout at worst, and callers ask repeatedly inside loops (email-intelligence
# resolves once per batch of five conversations, on a 5-minute tick). A process
# is short enough that a model shipped mid-run can wait for the next one.
_RESOLVED: dict[str, str] = {}

# One failed fetch per process, not one per call. Without this a degraded API
# turns every later call into another full timeout: measured 21.9 seconds for
# three calls before this existed.
_FETCH_FAILED = False


def _announce_moves(previous: dict, current: dict) -> None:
    """Log a family whose newest release changed since the last cache write.

    Adoption here is automatic, unlike the council pins next door, which move
    only on an explicit `--set`. Automatic is right for a family resolver, but
    silent is not: `draft_critique` reviews outbound email, and a judge that
    changes model with nothing in the record is a verdict nobody can explain
    later. One stderr line per move is the whole audit trail, and it lands in
    the daemon logs that already capture stderr.
    """
    for family, model in sorted(current.items()):
        was = previous.get(family)
        if was and was != model:
            print(f"claude_models: {family} moved {was} -> {model}", file=sys.stderr)


def _write_cache(models: dict) -> None:
    """Persist the resolved map with a timestamp. A failed write is not fatal.

    The `capabilities` key carries the fetched capabilities over the cached
    ones: a fetched model replaces its old entry, an unlisted old one stays.
    """
    global _CAPABILITIES_MEMO
    _announce_moves(_cached(allow_stale=True), models)
    if cache_path() is None:
        return
    capabilities = {**_cached_capabilities(), **_FETCHED_CAPABILITIES}
    try:
        path = data_write_dir("runtime:claude-models/cache") / CACHE_NAME
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fetched_at": time.time(), "models": models,
                       "capabilities": capabilities}, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except (OSError, DataPathError) as e:
        print(f"Warning: could not cache model list ({e}).", file=sys.stderr)
    _CAPABILITIES_MEMO = None


def _cached(allow_stale: bool) -> dict:
    """The cached family map, or {} when absent or (unless allowed) expired."""
    path = cache_path()
    data = _read_json(path) if path is not None else {}
    models = data.get("models")
    if not isinstance(models, dict):
        return {}
    if not allow_stale:
        fetched_at = data.get("fetched_at")
        if not isinstance(fetched_at, (int, float)):
            return {}
        if time.time() - fetched_at > CACHE_TTL_SECONDS:
            return {}
    return {k: v for k, v in models.items() if isinstance(v, str) and v.strip()}


def _cached_capabilities() -> dict[str, dict]:
    """The cached `{model_id: {"adaptive", "effort"}}` map, stale allowed.

    {} on any problem: no cache, an unreadable file, a missing or malformed
    key. An entry without both bools is dropped.
    """
    path = cache_path()
    data = _read_json(path) if path is not None else {}
    raw = data.get("capabilities")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for model_id, caps in raw.items():
        if (isinstance(model_id, str) and isinstance(caps, dict)
                and isinstance(caps.get("adaptive"), bool)
                and isinstance(caps.get("effort"), bool)):
            out[model_id] = {"adaptive": caps["adaptive"], "effort": caps["effort"]}
    return out


def _check_family(family: str) -> None:
    if family not in FAMILIES:
        raise ValueError(
            f"Unknown model family: {family!r}. Known: {', '.join(FAMILIES)}"
        )


def newest(family: str, *, refresh: bool = False) -> str | None:
    """The newest model id in `family` from the cache or the Models API; None
    when neither answers. Raises ValueError on an unknown family.

    `refresh=True` skips the TTL and forces one API call, for a caller that
    wants today's answer rather than yesterday's cached one. The
    `claude-family` rule of remote_models calls this and falls to the role's
    own floor on None.
    """
    global _FETCH_FAILED, _CAPABILITIES_MEMO
    _check_family(family)
    if refresh:
        _RESOLVED.clear()
        _CAPABILITIES_MEMO = None
        _FETCH_FAILED = False
    else:
        memo = _RESOLVED.get(family)
        if memo:
            return memo
        hit = _cached(allow_stale=False).get(family)
        if hit:
            _RESOLVED[family] = hit
            return hit

    if not _FETCH_FAILED:
        fetched = fetch_from_api()
        if fetched:
            _write_cache({**_cached(allow_stale=True), **fetched})
            _RESOLVED.update(fetched)
            if family in fetched:
                return fetched[family]
        else:
            _FETCH_FAILED = True

    resolved = _cached(allow_stale=True).get(family)
    if resolved:
        _RESOLVED[family] = resolved
    return resolved


def latest(family: str, *, refresh: bool = False) -> str:
    """The model id to use for `family`, by the role `claude-<family>` of the
    remote models file: its `id` when set (the deliberate pin that
    `config/claude-models.json` used to hold), else the newest release
    (`newest`), else the role's `floor`.

    Raises ValueError on an unknown family, and ClaudeModelUnresolved (a
    RuntimeError) when nothing answers and the role names no floor or the
    file cannot be read: there is no built-in model name (HOS-609).
    """
    _check_family(family)
    role = f"claude-{family}"
    try:
        entry, path = remote_models._entry(role)
    except remote_models.ModelUnavailable as exc:
        entry, path, missing = {}, None, exc.reason
    else:
        missing = None
    route = "anthropic"
    if missing is None:
        route, _, _ = remote_models._policy(role, entry, path)
    chosen = (remote_models._text(entry.get("id")) or newest(family, refresh=refresh)
              or remote_models._text(entry.get("floor")))
    if chosen:
        # The pin, the cache, the API answer and the floor all pass the one
        # trust check before an id leaves this module (review round 1, 1:8).
        # UntrustedModel is a RuntimeError, as the unresolved case below.
        try:
            remote_models.assert_trusted(chosen, route=route)
        except remote_models.UntrustedModel as exc:
            raise remote_models.UntrustedModel(f"{role}: {exc.reason}", role=role) from exc
        return chosen
    why = missing or f"role {role} in {path} names no floor"
    raise ClaudeModelUnresolved(f"claude_models: {family} unresolved (no cache and no Models API "
                                f"answer), and {why}")


def load_all(*, refresh: bool = False) -> dict:
    """Resolved {family: model id} for every family.

    One fetch, not one per family: a single Models API response already carries
    every family, so asking four times is four round-trips for one answer.

    "One fetch" holds on the DEGRADED path too, which is where it was breaking.
    This cleared the memo and fetched, but never touched `_FETCH_FAILED` either
    way - so when the fetch came back empty the comprehension below called
    `latest()`, which found no memo, saw `_FETCH_FAILED` still False, and fired
    a SECOND `fetch_from_api()` with its own up-to-8-second timeout. MEASURED
    2026-08-30 with a counter around `fetch_from_api` and an unreachable API:
    `load_all(refresh=True)` invoked it twice, `latest("opus", refresh=True)`
    once. The flag handling now mirrors `latest(refresh=True)` exactly - reset
    on entry, raised when the direct fetch yields nothing - because two refresh
    entry points managing one shared flag differently is what let them disagree.
    """
    global _FETCH_FAILED, _CAPABILITIES_MEMO

    if refresh:
        _RESOLVED.clear()
        _CAPABILITIES_MEMO = None
        _FETCH_FAILED = False
        fetched = fetch_from_api()
        if fetched:
            _write_cache({**_cached(allow_stale=True), **fetched})
            _RESOLVED.update(fetched)
        else:
            _FETCH_FAILED = True
    return {family: latest(family) for family in FAMILIES}


def resolve(name: str | None, *, default_family: str = "sonnet") -> str:
    """Resolve a caller-supplied value that may be a family OR a literal id.

    A family name goes through `latest`. Anything else is passed through
    untouched, so an operator can still hand a specific id to a CLI flag for a
    one-off reproduction without the resolver second-guessing them. `None`
    resolves the default family.
    """
    if name is None or not str(name).strip():
        return latest(default_family)
    value = str(name).strip()
    return latest(value) if value in FAMILIES else value


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Resolve Claude model families to the newest release in each."
    )
    parser.add_argument("family", nargs="?", choices=list(FAMILIES),
                        help="One family; omit to print the whole table.")
    parser.add_argument("--refresh", action="store_true",
                        help="Ignore the cache TTL and query the Models API now.")
    args = parser.parse_args()

    if args.family:
        print(latest(args.family, refresh=args.refresh))
        return 0
    for family, model in load_all(refresh=args.refresh).items():
        print(f"{family:8} {model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
