#!/usr/bin/env python3
"""council_freshness.py - read-only freshness check of every remote model role (HOS-609).

Every role of the remote models file (registry name `remote-models`) whose model
is called through the local CLIProxyAPI proxy is checked against the proxy
catalog (`/v1/models`); a role called through Anthropic is not, because the
proxy does not serve it. Before HOS-609 yard 2 only the four /council voices
were checked; the judge, review, fallback, research and sync roles are checked
too now (plan Step 7).

Each finding carries a status and a REASON code:

  status   reason            meaning
  unknown  unreadable        the proxy catalog could not be read; nothing was checked
  broken   empty             the role names no model, or cannot be read
  broken   absent            the role's model is not on the proxy
  broken   foreign-owner     the proxy lists it under an owner its family does not carry
  broken   untrusted         the trust check refuses it on a private role for another reason
  broken   no-openai-astra   an Astra role, and Astra ids are listed but none owned by openai alone
  stale    behind-newest     an Astra role whose model is behind, or missing beside, the newest Astra
  ok       -                 present

The Astra family alone is version-ranked, by `remote_models.newest_astra` over
the openai-owned Astra ids, following the operator's instruction of 2026-12-12 ("be
sure that we always usint the latest version"); the openai owner filter came
from HELM's review round 1 on 2026-12-13. Every other role is checked for
presence only, because its proxy variant names cannot be safely ranked. Never
mutates anything.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from scripts.utils.remote_models import (  # noqa: E402,F401  probe_proxy, PROXY_MODELS_URL, HTTP_TIMEOUT re-exported for callers
    HTTP_TIMEOUT,
    PROXY_MODELS_URL,
    RULE_NEWEST_ASTRA,
    astra_rank,
    foreign_owners,
    is_astra,
    newest_astra,
    owned_astra_ids,
    probe_proxy,
    probe_proxy_entries,
)
from scripts.utils import remote_models  # noqa: E402

# The roles whose id names no call through this machine's proxy: the expected
# label of the Hindsight extraction alias, compared with the server's journal
# (scripts/server/hindsight-status.py), never sent a request from here.
NOT_CALLED = ("hindsight-extract-backend",)

# The roles the code calls by name (the consult wrappers, skills and scrutinize
# judges). A role deleted from the file is reported absent, never left out
# (HOS-609 yard 2 review round 1, 1:9), as the fixed council roster did.
REQUIRED_ROLES = ("council-gemini", "council-grok", "council-kimi", "council-kimi-reasoning",
                  "council-chatgpt", "judge-kimi", "judge-chatgpt")

REASONS = ("unreadable", "empty", "absent", "foreign-owner", "untrusted", "no-openai-astra",
           "behind-newest")


def _finding(provider, pin, status, candidate, detail, reason=None):
    return {"provider": provider, "pin": pin, "status": status,
            "candidate": candidate, "detail": detail, "reason": reason}


def _as_entries(catalog):
    """(id, owned_by) pairs; a list of bare ids (an injected test catalog) reads
    as owned by openai, and None passes through."""
    if catalog is None:
        return None
    return [m if isinstance(m, tuple) else (m, "openai") for m in catalog]


def checked_roles() -> list[str]:
    """Every role called through the proxy, in file order, then every
    required role the file does not hold."""
    out = []
    present = remote_models.roles()
    for name, entry in present.items():
        if name in NOT_CALLED:
            continue
        route = entry.get("route", "proxy")
        if route == "anthropic":
            continue
        out.append(name)
    out += [name for name in REQUIRED_ROLES if name not in present]
    return out


def classify_proxy_model(provider, pin, catalog, cause=None, *, astra=False):
    """Finding for one model against the proxy catalog: (id, owned_by) pairs,
    a list of bare ids read as owned by openai, or None when the probe failed
    (`cause` then names why; HOS-604 review round 3, A7). `astra` marks a role
    whose rule is newest-astra.

    Order: unknown; for an Astra role, broken when the pin is listed under a
    non-openai owner, then broken when Astra ids are listed but none is usable
    (round 3, A4); for an Astra role, stale when the pin is missing while an
    Astra is on the proxy (candidate: the newest; round 1, N3); broken (the
    pin is missing); stale (Astra role only: the newest Astra ranks above the
    pin, or the pin is not an Astra id while the catalog holds one); then ok.
    """
    entries = _as_entries(catalog)
    if entries is None:
        why = f" ({cause})" if cause else ""
        return _finding(provider, pin, "unknown", None,
                        f"{provider}: proxy /v1/models unreachable{why}", "unreadable")
    ids = [m for m, _ in entries]
    owned = owned_astra_ids(entries) if astra else []
    if astra:
        owners = foreign_owners(pin, entries)
        if owners:
            return _finding(provider, pin, "broken", None,
                            f"{provider}: {pin} is listed under owner "
                            f"{', '.join(owners)}, not openai", "foreign-owner")
        if not owned and any(is_astra(m) for m in ids):
            return _finding(provider, pin, "broken", None,
                            f"{provider}: no openai-owned Astra on the proxy", "no-openai-astra")
    newest = newest_astra(owned) if astra else None
    if pin not in ids:
        if newest is not None:
            return _finding(
                provider, pin, "stale", newest,
                f"{provider}: {pin} is not on the proxy; the newest Astra is {newest}", "behind-newest")
        return _finding(provider, pin, "broken", None,
                        f"{provider}: {pin} not on the proxy (check `cliproxy models`)", "absent")
    if astra:
        pin_rank = astra_rank(pin)
        if newest is not None and newest != pin and (
                pin_rank is None or astra_rank(newest) > pin_rank):
            return _finding(
                provider, pin, "stale", newest,
                f"{provider}: {pin} is behind the newest Astra {newest}", "behind-newest")
    return _finding(provider, pin, "ok", None, f"{provider}: {pin} present")


def is_actionable(finding):
    """A finding the CEO should see: a broken role, or a stale Astra one."""
    return finding["status"] in ("broken", "stale")


def nudge_line(findings):
    """One-line nudge; '' ONLY when every role was checked and every one is ok.

    A run that could not probe at all (the proxy down, or `CLIPROXY_API_KEY`
    unset) returns `unknown` findings, not `broken` ones, so `is_actionable`
    counted none and this returned `''`. Both callers read `''` as good news:
    `scripts/council-models-notify.py` logs "all remote models current" and
    the daily unit exits 0, and `scripts/models.py check` prints "All checked
    models are current". Neither run had established anything about a model.

    An unknown is not a nudge about a MODEL, so it does not read like one; it
    says the check did not happen, which is what the operator needs to know.
    """
    actionable = [f for f in findings if is_actionable(f)]
    if actionable:
        return "Remote models: " + "; ".join(f["detail"] for f in actionable) + "."
    unknown = [f for f in findings if f["status"] == "unknown"]
    if unknown:
        reasons = sorted({f["detail"].split(": ", 1)[-1] for f in unknown})
        return ("Remote models NOT checked (" + "; ".join(reasons)
                + "); freshness is unknown, not confirmed.")
    return ""


def assess(probes=None):
    """Read-only assessment of every proxy role against the proxy catalog.

    `probes` injects the catalog for tests: {"proxy": [...ids...] | [(id,
    owned_by), ...] | None}; bare ids read as owned by openai. Otherwise the
    catalog is `probe_proxy_entries()`, read now (never the cached one a call
    uses), and the cause of a failed read is taken right after it, from that
    same probe (HOS-604 review round 3, A7). Every role is read through
    `remote_models.resolve` against that same catalog, so the finding is
    about the id the call uses, with the field it came from (HOS-609 final
    round, CR6), and never through `model`, which raises on an id it refuses:
    this read-only report describes a refusal as broken (CR7). A file that
    cannot be read gives one broken finding, reason empty.
    """
    probes = probes or {}
    if "proxy" in probes:
        catalog, cause = probes["proxy"], None
    else:
        catalog = probe_proxy_entries()
        # Read from remote_models itself, right after its own probe (HOS-609).
        cause = remote_models._last_probe_cause
    if not remote_models.roles():
        where = remote_models.config_path()
        return [_finding("remote-models", None, "broken", None,
                         f"remote-models: no role read from {where} (missing, unreadable or empty)",
                         "empty")]
    # A readable file whose roles are all called through Anthropic has nothing
    # for the proxy to check: no finding, never broken:empty (round 1, 1:10).
    return [_classify(name, catalog, cause) for name in checked_roles()]


def _classify(role, catalog, cause):
    """One finding for the id the call of `role` uses.

    The role is resolved as the call resolves it (`remote_models.resolve`,
    against the same catalog), so `id` wins over `rule` and `floor` is read
    only when the rule does not resolve (HOS-609 final round, CR6); the
    finding carries `source` and `field`, and an actionable detail names the
    field to change. A private role's id is put through `assert_trusted`, and
    a refusal is 'broken', never 'current' (CR7). A role that names no model
    is 'broken' with reason empty, never a crash of this read-only report.
    """
    entries = _as_entries(catalog)
    if role not in remote_models.roles():
        return _finding(role, None, "broken", None,
                        f"{role}: required by the code and missing from {remote_models.config_path()}",
                        "absent")
    try:
        res = remote_models.resolve(role, catalog=entries)
    except remote_models.ModelUnavailable as e:
        return _finding(role, None, "broken", None, f"{role}: {e.reason}", "empty")
    if res.model is None:
        return _finding(role, None, "broken", None,
                        f"{role}: names no model (no id, and no rule or floor that resolves)", "empty")
    field = {"id": "id", "floor": "floor", "rule": None}[res.source]
    where = f"{role}.{field}" if field else f"{role} (its rule)"
    # An Astra id is ranked against the newest owned Astra whether it came from
    # the rule or is a fixed id (round 1, 1:11), as the council check did.
    astra = (remote_models._text(res.entry.get("rule")) == RULE_NEWEST_ASTRA
             or is_astra(res.model))
    if res.private and entries is not None:
        try:
            remote_models.assert_trusted(res.model, route=res.route, catalog=entries)
        except remote_models.UntrustedModel as e:
            listed = {owner for m, owner in entries if m == res.model}
            reason = "absent" if not listed else ("foreign-owner" if "owner" in e.reason else "untrusted")
            found = _finding(role, res.model, "broken", None,
                             f"{role}: {e.reason}; the call refuses it, change {where}", reason)
            found.update(source=res.source, field=field)
            return found
    found = classify_proxy_model(role, res.model, catalog, cause, astra=astra)
    found.update(source=res.source, field=field)
    if is_actionable(found):
        found["detail"] += f"; change {where}" if field else f"; {where} resolved it"
    return found
