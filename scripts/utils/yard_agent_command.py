#!/usr/bin/env python3
"""Judge whether an agent command may start in a YARD (HOS-434).

Usage:

    .venv/bin/python scripts/utils/yard_agent_command.py "claude --dangerously-skip-permissions"
    .venv/bin/python scripts/utils/yard_agent_command.py "codex --sandbox read-only"

Exit 0: allowed. Exit 1: refused. The reason is printed on stdout either way.
`scripts/herdr/heading-os-yard/yard-bootstrap.sh` runs this on
`HEADING_OS_AGENT_CMD` after the contour is proven (step 11) and before any
agent starts, and treats every exit other than 0 as a refusal.

Why. What holds a yard is the PreToolUse walls in `.claude/hooks/`, and those
are Claude Code hooks: an agent that is not Claude Code runs past every one of
them. So:

* `claude` passes, with only `--dangerously-skip-permissions` and
  `--continue`: the walls run inside it, and a flag such as `--settings` or
  `--setting-sources` could stop the settings that register them from loading.
* `codex` passes only with its OS sandbox at `read-only`, given exactly once,
  and with no other word: no `--`, prompt, subcommand or other option, any
  of which can stop the sandbox flag being read, set `sandbox_mode` (`-c`,
  `--profile`), lift it (the bypass, `--full-auto`, `--yolo`) or run
  elsewhere (`--remote`).
* `kimi` (Kimi Code) is refused in any form: it has no OS sandbox, so no
  read-only form exists. It reviews through `scripts/kimi-consult.py` instead.
* any other program is refused, so a second command after an allowed one
  (`claude ...; opencode`) refuses the whole text.

The text is tokenized with `shlex` (POSIX, punctuation characters split) and
read by a strict grammar, not by a model of bash: plain commands and function
definitions `NAME() { cmd; ...; }`, separated by `;` and nothing else. So
every item runs, in order, in this shell; a LATER command starting with a
defined NAME is a call, judged by the body; every other command is judged by
its program, and an assignment in program position is refused. `&&`, `||`,
`|`, `&`, a subshell, a nested definition and a body not closed by `; }` are
refused: each is where bash runs a definition conditionally, in a subshell, or
not at all.

Fail closed, by ALPHABET rather than by imitating bash. The text may hold only
letters, digits, `_ . / = : @ + -`, spaces and the separators above; anything
else (quotes, `$`, a backslash, `#`, glob characters, redirections, a newline)
is refused. MEASURED 2026-11-26 in review, before this: `claude "'; echo X; '"`
passed as `claude` and ran `echo X` once the bootstrap placed the text inside
its single-quoted hint lines, and `codex --sandbox read-only $'--yolo'` passed
because shlex does not read bash's `$'...'` quoting. A judge that sees the same
characters bash sees cannot be argued with by quoting.
"""
from __future__ import annotations

import os
import shlex
import sys

ALPHABET = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
               "0123456789_./=:@+- \t;&|(){}")
CLAUDE_FLAGS = {"--dangerously-skip-permissions", "--continue"}

SEPARATORS = {";", "&&", "||", "|", "&", "{", "}", "(", ")"}
PUNCTUATION = "();<>|&"

CODEX_FORBIDDEN_EXACT = {"--dangerously-bypass-approvals-and-sandbox",
                         "--full-auto", "--yolo", "--config", "--profile",
                         "--enable"}
CODEX_FORBIDDEN_LONG_PREFIX = ("--config=", "--profile=", "--enable=",
                               "--dangerously-bypass-approvals-and-sandbox=",
                               "--full-auto=", "--yolo=")
CODEX_FORBIDDEN_SHORT = ("-c", "-p")


def _split_punctuation(token: str) -> list[str]:
    """`()` or `;;` or `&&;` as separate operators; `>` stays a word."""
    out, i = [], 0
    while i < len(token):
        pair = token[i:i + 2]
        if pair in ("&&", "||"):
            out.append(pair)
            i += 2
        else:
            out.append(token[i])
            i += 1
    return out


def _tokens(agent_cmd: str) -> list[str] | None:
    lexer = shlex.shlex(agent_cmd, posix=True, punctuation_chars=True)
    # No comment syntax: shlex would end a token at `#` where bash does not,
    # and hide the rest of the line from this judge while bash runs it.
    lexer.commenters = ""
    # Words end only at whitespace or punctuation, so `$HOME/bin/codex` stays
    # one token and its basename is the program.
    lexer.whitespace_split = True
    try:
        raw = list(lexer)
    except ValueError:
        return None
    tokens: list[str] = []
    for token in raw:
        if token and all(ch in PUNCTUATION for ch in token):
            tokens.extend(_split_punctuation(token))
        else:
            tokens.append(token)
    return tokens


def _name(token: str) -> str:
    return os.path.basename(token)


def _judge_codex(command: list[str]) -> tuple[bool, str]:
    sandboxes: list[str] = []
    args = command[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in CODEX_FORBIDDEN_EXACT or arg.startswith(CODEX_FORBIDDEN_LONG_PREFIX):
            return False, (f"`codex` with `{arg}`: that flag can lift or replace "
                           f"the read-only sandbox")
        if not arg.startswith("--") and arg.startswith(CODEX_FORBIDDEN_SHORT):
            return False, (f"`codex` with `{arg}`: a config or profile override "
                           f"can widen the sandbox")
        if arg in ("--sandbox", "-s"):
            sandboxes.append(args[i + 1] if i + 1 < len(args) else "")
            i += 2
            continue
        if arg.startswith("--sandbox="):
            sandboxes.append(arg.split("=", 1)[1])
            i += 1
            continue
        # AN ALLOWLIST, not a list of bad flags (review of b2e67e3b, MEASURED
        # 2026-11-26: `codex -- --sandbox=read-only` was allowed, and Codex
        # reads every word after `--` as its prompt, so no sandbox was set).
        # `codex [OPTIONS] [PROMPT]` / `codex [OPTIONS] <COMMAND>` (codex
        # --help): a prompt word or a subcommand ends option parsing for the
        # sandbox, and options such as `--remote` hand execution elsewhere,
        # so the sandbox flag is the only word a yard's codex may carry.
        if arg == "--":
            return False, ("`codex` with `--`: Codex reads every word after it "
                           "as the prompt, not as an option, so a sandbox flag "
                           "there sets nothing")
        return False, (f"`codex` with `{arg}`: a yard starts codex with its "
                       f"sandbox flag and nothing else, because a prompt word, "
                       f"a subcommand or another option can change what runs "
                       f"or stop the sandbox flag being read")
    if sandboxes != ["read-only"]:
        found = ", ".join(repr(s) for s in sandboxes) or "none"
        return False, (f"`codex` runs in a yard only with exactly one "
                       f"`--sandbox read-only` (found: {found}); our walls are "
                       f"Claude Code hooks and only its OS sandbox holds Codex")
    return True, "codex with --sandbox read-only"


def judge(agent_cmd: str) -> tuple[bool, str]:
    """(allowed, reason) for an agent command a yard would start."""
    outside = sorted(set(agent_cmd) - ALPHABET)
    if outside:
        return False, (f"the agent command holds {', '.join(repr(c) for c in outside)}; "
                       f"only letters, digits, `_ . / = : @ + -`, spaces and "
                       f"`; & | ( ) {{ }}` are judged, so it is refused")
    tokens = _tokens(agent_cmd)
    if tokens is None:
        return False, "the agent command cannot be parsed (unbalanced quote); refused"

    # A STRICT GRAMMAR, not a model of bash. Two reviews on 2026-11-26 found a
    # string the earlier, bash-shaped reading passed while bash ran the real
    # `uname`: `uname -s; uname() { claude; }; claude` (a call before its
    # definition) and `uname() { claude; } | claude; uname -s` (a definition
    # in a pipeline runs in a subshell and never takes effect). So only this
    # is read, and anything else is refused:
    #
    #   text := item (";" item)* [";"]
    #   item := NAME "(" ")" "{" cmd ";" (cmd ";")* "}"  |  cmd
    #   cmd  := one or more words
    #
    # `;` is the only separator, so every item runs, in order, in this shell,
    # and a name is a call only after its definition has run.
    def is_word(token: str) -> bool:
        return token not in SEPARATORS

    defined: set[str] = set()
    commands: list[list[str]] = []
    calls: list[list[str]] = []
    pos, n = 0, len(tokens)
    while pos < n:
        if tokens[pos] == ";":
            pos += 1
            continue
        if (pos + 3 < n and is_word(tokens[pos])
                and tokens[pos + 1:pos + 4] == ["(", ")", "{"]):
            name, pos = tokens[pos], pos + 4
            body: list[list[str]] = []
            current: list[str] = []
            while pos < n and tokens[pos] != "}":
                word = tokens[pos]
                if word == ";":
                    if current:
                        body.append(current)
                    current = []
                elif is_word(word):
                    current.append(word)
                else:
                    return False, (f"`{word}` inside a function body is not "
                                   f"judged; a body holds plain commands ended "
                                   f"by `;`, so it is refused")
                pos += 1
            if pos >= n or current:
                return False, ("a function body must end with `;` and `}`; "
                               "refused")
            pos += 1
            if pos < n and tokens[pos] != ";":
                return False, (f"`{tokens[pos]}` after a function definition is "
                               f"not judged; a definition is followed by `;`, so "
                               f"it is refused")
            commands.extend(body)
            defined.add(name)
            continue
        current = []
        while pos < n and tokens[pos] != ";":
            if not is_word(tokens[pos]):
                return False, (f"`{tokens[pos]}` is not judged here: a yard agent "
                               f"command is plain commands and function "
                               f"definitions separated by `;`, so it is refused")
            current.append(tokens[pos])
            pos += 1
        (calls if current[0] in defined else commands).append(current)
    if not commands:
        return False, "the agent command names no program; refused"

    allowed: list[str] = []
    for command in calls + commands:
        if any(_name(token) == "kimi" for token in command):
            return False, ("Kimi Code (`kimi`) is refused in a yard: it has no OS "
                           "sandbox, so our walls cannot hold it; it reviews "
                           "through scripts/kimi-consult.py")
    for command in commands:
        program = command[0]
        if "=" in program:
            return False, (f"`{program}` is an assignment, not a program; a yard "
                           f"agent command sets no variable")
        name = _name(program)
        if name == "codex":
            ok, why = _judge_codex(command)
            if not ok:
                return False, why
            allowed.append(why)
        elif name == "claude":
            extra = [t for t in command[1:] if t not in CLAUDE_FLAGS]
            if extra:
                return False, (f"`claude` with `{extra[0]}`: a yard starts claude "
                               f"only with {' and '.join(sorted(CLAUDE_FLAGS))}, so "
                               f"no flag can stop the walls from loading")
            allowed.append("claude")
        else:
            return False, (f"`{program}` is not an agent our walls can hold; a "
                           f"yard starts only `claude`, or `codex --sandbox "
                           f"read-only`")
    return True, "allowed: " + "; ".join(allowed)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: yard_agent_command.py \"<agent command>\"; refused")
        return 1
    ok, reason = judge(argv[1])
    print(reason)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
