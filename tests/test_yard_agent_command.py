"""GUARANTEE: a yard starts no agent that our PreToolUse walls cannot hold.

FAILURE B. The walls that keep a yard off anything live are Claude Code hooks.
`scripts/herdr/heading-os-yard/yard-bootstrap.sh` starts whatever
`HEADING_OS_AGENT_CMD` names, and on 2026-11-24 yards w146 and w147 ran Kimi
Code and Codex CLI through it, outside every wall. Since HOS-434 the bootstrap
runs `scripts/utils/yard_agent_command.py` on that command first and starts
nothing on any exit but 0. This is its bidirectional test (M031.1).

HOW IT IS DRIVEN. By subprocess, with `.venv/bin/python`, exactly as the
bootstrap calls it; the assertion is the exit code and the reason on stdout.

THE FAILING HALF AGAINST THE PREVIOUS VERSION. On `main` before HOS-434 the
module does not exist, so the CLI exits 2 with no reason and every case below
fails. MEASURED 2026-11-26 by moving the module aside: see the commit body.

NOT CLAIMED. The bootstrap's use of the exit code is not driven here; it was
checked by `bash -n` and by reading. Whether Codex's sandbox itself holds is
Codex's claim, not this test's.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "bin" / "python"
CLI = ROOT / "scripts" / "utils" / "yard_agent_command.py"


def _run(agent_cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(PYTHON), str(CLI), agent_cmd],  # nosec B603 - fixed argv
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("agent_cmd, reason", [
    ("codex", "exactly one `--sandbox read-only`"),
    ("codex --dangerously-bypass-approvals-and-sandbox",
     "--dangerously-bypass-approvals-and-sandbox"),
    ("codex --sandbox read-only -c sandbox_mode=danger-full-access", "`-c`"),
    ("kimi --yolo", "Kimi Code"),
    ("kimi_start() { /opt/tools/kimi-code/bin/kimi --yolo; }; kimi_start", "Kimi Code"),
    ("bash -c x", "`bash`"),
    ("claude --dangerously-skip-permissions; opencode", "`opencode`"),
    ("codex -s read-only; aider", "`aider`"),
    # Review of 2026-11-26: each passed before the alphabet and claude-flag rules.
    ("claude \"'; echo X; '\"", "only letters, digits"),
    ("codex --sandbox read-only $'--yolo'", "only letters, digits"),
    ("claude --setting-sources user", "`--setting-sources`"),
    ("uname -s; uname() { claude; }; claude", "`uname`"),
    ("claude --continue || uname() { claude; }; uname -s", "`||`"),
    ("uname() { claude; } | claude; uname -s", "`|`"),
    ("uname() { claude; } & uname -s", "`&`"),
    ("a() { claude; uname() { claude; }; }; uname -s", "`(`"),
    ("PATH=/opt/x/claude; claude", "an assignment"),
    # Branch review of b2e67e3b: each passed before codex took an allowlist.
    ("codex -- --sandbox=read-only", "`--`"),
    ("codex -- --sandbox read-only", "`--`"),
    ("codex exec --sandbox read-only", "`exec`"),
    ("codex --remote ws://h:1 --sandbox read-only", "`--remote`"),
])
def test_an_agent_the_walls_cannot_hold_is_refused(agent_cmd: str, reason: str) -> None:
    proc = _run(agent_cmd)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert reason in proc.stdout


@pytest.mark.parametrize("agent_cmd", [
    "claude --dangerously-skip-permissions",
    "codex --sandbox read-only",
    "codex_start() { /opt/tools/bin/codex -s read-only; }; codex_start",
])
def test_claude_and_read_only_codex_are_allowed(agent_cmd: str) -> None:
    proc = _run(agent_cmd)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("allowed:")
