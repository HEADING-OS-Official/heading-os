#!/usr/bin/env python3
"""
chatgpt-consult.py - Council second-opinion API wrapper.

Calls ChatGPT through the local CLIProxyAPI proxy seam (scripts/utils/proxy_transport)
and returns the response on stdout. Pure API wrapper - no disk writes, no
orchestration logic. The /council skill handles inputs, output formatting, and
transcript persistence.

Transport, auth, retry, and error classification all live in proxy_transport.call_model;
this module is a thin delegate that owns only the ChatGPT-specific prompt/CLI surface.
There is no vendor client here and no vendor host: every call goes through the
proxy, which is what fronts the subscription.

The model is the role council-chatgpt of the remote models file (registry name `remote-models`), whose rule is the newest gpt-*-astra on the proxy, resolved when the call is made, never at import; the role's floor is used only when the proxy list cannot answer (HOS-609). `--role` names another role. --help makes no proxy probe; every id, an explicit --model included, is checked by remote_models.assert_trusted_astra against the proxy's owner list before it is sent, and a refused id exits 3.

The prompt is council-shaped: it carries the company context block and, by default,
asks for 200-400 words. For an ENUMERATING task ("list every defect in this
file") that cap is wrong — pass `--length-hint ""` to drop it, and raise
`--max-tokens` and `--timeout` together so the answer is not cut off by the
budget instead.

Usage:
  python scripts/chatgpt-consult.py --mode independent --question "..." [--context "..."]
  python scripts/chatgpt-consult.py --mode critique    --draft "..."    [--context "..."]
  python scripts/chatgpt-consult.py --mode independent --question "..." --role judge-chatgpt
  python scripts/chatgpt-consult.py --mode independent --question "list every defect" \
      --context "$(cat target.py)" --length-hint "" --max-tokens 32768 --timeout 900

Exit codes:
  0  success, response printed to stdout
  2  argument error or missing API key (argparse + custom validation share this code)
  3  API call failed (network, rate limit, invalid model, etc.)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

# Workspace imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.utils.colors import RED, RESET  # noqa: E402
from scripts.utils import remote_models  # noqa: E402
from scripts.utils.remote_models import ModelUnavailable, assert_trusted_astra  # noqa: E402
from scripts.utils.council_prompts import (  # noqa: E402
    DEFAULT_LENGTH_HINT,
    build_independent_prompt,
    build_critique_prompt,
)
from scripts.utils.proxy_transport import call_model  # noqa: E402

# ============================================================
# Configuration
# ============================================================

# The model is the role council-chatgpt, whose rule is the newest gpt-*-astra
# on the proxy, resolved through scripts/utils/remote_models.model when the call
# is made, never at import (the operator's instruction of 2026-12-12 to always use the
# newest Astra; HOS-604 review round 1, N6): importing this module and --help
# make no proxy probe and print no warning. Every id, an explicit --model
# included, passes remote_models.assert_trusted_astra before it is sent (review
# round 3, P1), which reads the cached proxy list. The role's floor is used only
# when the proxy list is unreadable or lists no Astra; set it with
# .venv/bin/python scripts/models.py set council-chatgpt.floor=<new>.
DEFAULT_ROLE = "council-chatgpt"
DEFAULT_TEMPERATURE = 0.7              # Independent mode: room to reason creatively
DEFAULT_CRITIQUE_TEMPERATURE = 0.4     # Critique mode: more deterministic, less paraphrasing
DEFAULT_MAX_TOKENS = 8192

# The levels the proxy accepts for this voice, MEASURED 2026-09-11 on
# gpt-6-astra against the live proxy rather than read from a vendor page; not
# measured on later Astras: an unknown level comes back as
# `400 ... level "nonsense_xyz" not supported, valid levels: low, medium, high,
# xhigh, max`, and all five of those answered. So the field is READ for this
# model, not silently dropped, and this list is the set it will not 400 on.
# `kimi-consult.py` offers low/high/max because that is its own voice's set; the
# two are deliberately not shared.
REASONING_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


# ============================================================
# ChatGPT API call
# ============================================================

def consult_chatgpt(
    prompt: str,
    model: str | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    reasoning_effort: Optional[str] = None,
    timeout: Optional[float] = None,
    *,
    role: str = DEFAULT_ROLE,
) -> str:
    """Send the council prompt to ChatGPT through the proxy; return the answer text.

    `timeout` overrides the proxy socket timeout (seconds). Leave None to inherit
    proxy_transport.DEFAULT_TIMEOUT. A high `reasoning_effort` on a large draft
    can exceed the default, so long critiques should pass a higher value.
    `model` None (or "") resolves `role` now: the newest Astra on the proxy, else its floor.
    Raises UntrustedModel, before anything is sent, for an id the trust rule
    refuses (HOS-604 review round 3, P1); llm_fallback counts that as a failed step.
    """
    # One trust root (review round 2, 2:1): consult_model checks the id on the
    # proxy it is sent through, any role but this wrapper's own as private;
    # the ChatGPT voice then calls the Astra family alone.
    model = remote_models.consult_model(model, role, default_role=DEFAULT_ROLE)
    assert_trusted_astra(model)
    kwargs = {"temperature": temperature, "max_tokens": max_tokens,
              "reasoning_effort": reasoning_effort}
    if timeout is not None:
        kwargs["timeout"] = timeout
    return call_model(model, prompt, **kwargs)


# ============================================================
# CLI entry point
# ============================================================

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments and validate mode-specific requirements."""
    p = argparse.ArgumentParser(
        prog="chatgpt-consult.py",
        description="Council: consult ChatGPT for an independent second opinion.",
    )
    p.add_argument(
        "--mode",
        choices=["independent", "critique"],
        required=True,
        help="independent: ChatGPT reasons fresh from the question. "
             "critique: ChatGPT stress-tests a provided draft.",
    )
    p.add_argument(
        "--question",
        default="",
        help="The question to consult on (independent mode).",
    )
    p.add_argument(
        "--draft",
        default="",
        help="The draft to critique (critique mode).",
    )
    p.add_argument(
        "--context",
        default="",
        help="Additional context for either mode.",
    )
    p.add_argument(
        "--length-hint",
        default=DEFAULT_LENGTH_HINT,
        help="Closing length instruction appended to the Output section. "
             f"Default: {DEFAULT_LENGTH_HINT!r}. Pass an empty string to omit it "
             "for an enumerating task (\"list every defect\") that must not be "
             "capped at a word count.",
    )
    p.add_argument(
        "--model",
        default=None,
        help="ChatGPT model id; overrides --role. Default: the role's model.",
    )
    p.add_argument(
        "--role",
        default=DEFAULT_ROLE,
        help=f"the remote models role to call. Default: {DEFAULT_ROLE} (the newest Astra on the proxy).",
    )
    p.add_argument(
        "--temperature",
        type=float,
        default=None,
        help=(
            f"Sampling temperature. Default: {DEFAULT_TEMPERATURE} for independent mode, "
            f"{DEFAULT_CRITIQUE_TEMPERATURE} for critique mode (more deterministic)."
        ),
    )
    p.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"Max output tokens. Default: {DEFAULT_MAX_TOKENS}",
    )
    p.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORTS,
        default=None,
        help="Thinking effort (proxy request param); omit to let the model choose.",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Socket timeout in seconds for ONE call. Omit to inherit the transport "
             "default. Raise it (e.g. 480) for a large critique that would "
             "otherwise time out. A truncation retry makes a second call at up to "
             "twice this value, so the worst-case wall time is about 3x what you pass.",
    )
    args = p.parse_args(argv)

    if args.mode == "independent" and not args.question.strip():
        p.error("--question is required in independent mode")
    if args.mode == "critique" and not args.draft.strip():
        p.error("--draft is required in critique mode")

    # Per-mode temperature default. Critique mode benefits from more deterministic output
    # (less creative paraphrasing, more focused fault-finding).
    if args.temperature is None:
        args.temperature = (
            DEFAULT_CRITIQUE_TEMPERATURE if args.mode == "critique" else DEFAULT_TEMPERATURE
        )

    return args


def main(argv: Optional[list[str]] = None) -> int:
    """Build the prompt for the requested mode, call ChatGPT, print to stdout."""
    try:
        args = parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1

    if args.mode == "independent":
        prompt = build_independent_prompt(args.question, args.context,
                                          length_hint=args.length_hint)
    else:
        prompt = build_critique_prompt(args.draft, args.context,
                                       length_hint=args.length_hint)

    # The id is resolved and checked in one place, before anything is sent: a
    # refused id exits 3 with its reason (HOS-604 review round 3, P1), and so
    # does a role that names no model (HOS-609 final round, CR2).
    try:
        model = remote_models.consult_model(args.model, args.role, default_role=DEFAULT_ROLE)
        assert_trusted_astra(model)
    except ModelUnavailable as e:
        print(f"{RED}Error:{RESET} {e}", file=sys.stderr)
        return 3

    try:
        response = consult_chatgpt(
            prompt,
            model=model,
            role=args.role,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            reasoning_effort=args.reasoning_effort,
            timeout=args.timeout,
        )
    except RuntimeError as e:
        msg = str(e)
        if "is missing from .env" in msg:  # narrow sentinel: missing-key path only, NOT auth failures
            print(f"{RED}Error:{RESET} {msg}", file=sys.stderr)
            return 2
        print(f"{RED}Error:{RESET} {msg}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001 - the documented contract is 0/2/3
        # call_model wraps the API errors it knows into RuntimeError, but not
        # every one: an unlisted APIStatusError subclass, or a KeyError on an
        # unexpected response shape, escaped as a traceback and exit 1 -- a code
        # this script's docstring does not define, so a caller reading the
        # contract mis-handled it. Report the type and honour the contract.
        print(f"{RED}Error:{RESET} unexpected {type(e).__name__}: {e}", file=sys.stderr)
        return 3

    # Print response to stdout for the skill to capture
    print(response)
    return 0


if __name__ == "__main__":
    sys.exit(main())
