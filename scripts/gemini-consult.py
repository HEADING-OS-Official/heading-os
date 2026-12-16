#!/usr/bin/env python3
"""
gemini-consult.py - Council second-opinion API wrapper.

Calls Gemini through the local CLIProxyAPI proxy seam (scripts/utils/proxy_transport)
and returns the response on stdout. Pure API wrapper - no disk writes, no
orchestration logic. The /council skill handles inputs, output formatting,
and transcript persistence.

Transport, auth, retry, and error classification all live in proxy_transport.call_model;
this module is a thin delegate that owns only the Gemini-specific prompt/CLI surface.
The direct vendor SDK is no longer used - the proxy fronts the subscription instead.

The model is the role council-gemini of the remote models file (registry name
`remote-models`), resolved when the call is made, never at import: --help
makes no proxy probe (HOS-609). `--role` names another role, and `--model` an
explicit id, which a private role still puts through the trust check
(remote_models.assert_trusted) before it is sent. Change the role's model
with scripts/models.py set council-gemini=<id>.

Usage:
  python scripts/gemini-consult.py --mode independent --question "..." [--context "..."]
  python scripts/gemini-consult.py --mode critique    --draft "..."    [--context "..."]
  python scripts/gemini-consult.py --mode independent --question "..." --role council-gemini

The parser and the exit-code contract (0 ok, 2 argument error or missing key,
3 API call failed) are shared with the other wrappers in
`scripts/lib/council_cli.py`; this file owns only the voice-specific call.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

# Workspace imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.lib import council_cli  # noqa: E402
from scripts.lib.council_cli import (  # noqa: E402
    DEFAULT_CRITIQUE_TEMPERATURE,  # noqa: F401 - part of this module's surface
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
)
from scripts.utils import remote_models  # noqa: E402
from scripts.utils.proxy_transport import call_model  # noqa: E402

# ============================================================
# Configuration
# ============================================================

# The model is resolved when the call is made (`consult_gemini` with model None),
# never at import, as in chatgpt-consult.py (HOS-609): the role council-gemini
# of the remote models file names it. --help shows the default as None.
DEFAULT_MODEL = None
DEFAULT_ROLE = "council-gemini"


# ============================================================
# Gemini API call
# ============================================================

def consult_gemini(
    prompt: str,
    model: Optional[str] = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: Optional[float] = None,
    *,
    role: str = DEFAULT_ROLE,
) -> str:
    """Send the council prompt to Gemini through the proxy; return the answer text.

    `timeout` overrides the proxy socket timeout (seconds). Leave None to inherit
    proxy_transport.DEFAULT_TIMEOUT. The truncation error the transport raises
    tells the operator to raise this exact flag, so every wrapper that can print
    that message has to accept it.
    """
    # An empty --model "" is no model (HOS-609 final round, CR3). Any role but
    # this wrapper's own is checked as private (review round 1, 1:7).
    model = remote_models.consult_model(model, role, default_role=DEFAULT_ROLE)
    kwargs = {"temperature": temperature, "max_tokens": max_tokens}
    if timeout is not None:
        kwargs["timeout"] = timeout
    return call_model(model, prompt, **kwargs)


# ============================================================
# CLI entry point
# ============================================================

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments and validate mode-specific requirements."""
    return council_cli.parse_args(
        argv, prog="gemini-consult.py", voice="Gemini",
        default_model=DEFAULT_MODEL, default_role=DEFAULT_ROLE, timeout_subject="critique")


def main(argv: Optional[list[str]] = None) -> int:
    """Build the prompt for the requested mode, call Gemini, print to stdout."""
    return council_cli.main(argv, parse_args, consult_gemini, with_reasoning=False)


if __name__ == "__main__":
    sys.exit(main())
