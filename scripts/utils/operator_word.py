#!/usr/bin/env python3
"""The operator's word, read at the place where the action happens (HOS-619).

ONE reader for three places. The release gate in `.claude/hooks/_dispatch.py`
reads a Bash command and asks whether the operator's latest prompt allows it.
Reading bash is a contest that has no end: `G=git; $G push`, a heredoc into
bash, `eval`. So the same question is asked again where the action itself
runs, and there the spelling does not matter:

- git runs the pre-push hook for every `git push`, however it was typed, so
  `.githooks/pre-push` and `.githooks/pre-push-data` call `authorise("push")`;
- `scripts/send-email.py` is the Exchange send path (the Action Queue sends
  through it too) and `scripts/gmail-send.py` the Gmail one, so each calls
  `authorise("send")` before anything reaches the wire.

A `!` COMMAND THE OPERATOR TYPES is his word for what it runs. MEASURED
2026-12-15 in a real HELM transcript on Claude Code 2.1.345 (the only such
record among the 400 newest transcripts on the machine): the harness records
`! <command>` as a `type: "user"` record with `rowSource: "local"`, no
`promptSource`, and string content `<bash-input> <command></bash-input>`; the
output follows as a separate `<bash-stdout>` record. So when the NEWEST user or
assistant record of the transcript is such an entry, nothing has run in the
session since he typed it, and when the release gate's own readers say that
command pushes (`release_action`) or sends (`mattermost_send_action`), the
action is allowed. Harness-written meta records (`isMeta: true`) and records
that are neither user nor assistant are stepped over; anything else (a tool
result, a model message, his next prompt) ends the reading. An agent's message
never produces such a record, and a `!` line that does not run the action
releases nothing (`_bang_command`).

The decision is the release gate's own: the prompt reader below was moved
here from `_dispatch.py`, which imports it back, and the words are judged by
`_dispatch.prompt_authorises`, loaded by path. No vocabulary exists here.

WHICH PROCESS IS A CLAUDE CODE SESSION. MEASURED 2026-12-15 from a Bash tool
call in a yard on Claude Code 2.1.345: a child sees `CLAUDECODE=1` and
`CLAUDE_CODE_SESSION_ID=<uuid>`, and its transcript is
`<config dir>/projects/<slug>/<session id>.jsonl`, where the config dir is
`CLAUDE_CONFIG_DIR` or `~/.claude` (the method `scripts/rules-ab.py` uses).
The slug is the session's start directory, which a hook cannot know, so the
file is found by its session id across `projects/*/`. A variable can be
unset by the command itself, so a process is ALSO a Claude session when an
ancestor process is Claude Code (`comm` is `claude`, or its executable sits
under `/claude/versions/`). Any one of the three signs (`CLAUDECODE`, the
session id, the ancestor) makes it a session. Inside a session with no
readable transcript the answer is a refusal, never a pass.

NOT CLAIMED. A command that deliberately detaches from its process tree
(`setsid -f`, MEASURED 2026-12-15: reparented to `systemd`) AND strips the
two variables is read as the operator's own terminal; so is a forged
transcript under a redirected `CLAUDE_CONFIG_DIR`, and a session id set to
ANOTHER session's, whose word is then read. Those are an agent working
against the wall on purpose, and the release gate still stands in front of
every ordinary spelling. The same holds for a `<bash-input>` record appended to
the transcript by hand. NOT MEASURED: whether the harness writes the
`<bash-input>` record before the command finishes; if it writes it only after,
the newest record is still his previous prompt, and a `!` push without the word
in it is refused, the safe direction. A word relayed through the hc journal
after a slash command (`_journaled_release`) is not consulted here.

Usage:
    python scripts/utils/operator_word.py push   # exit 0 allowed, 1 refused
    python scripts/utils/operator_word.py send
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

# ============================================================
# The operator-prompt reader, moved from .claude/hooks/_dispatch.py
# ============================================================


def _loads_or_none(raw: bytes) -> dict | None:
    """One transcript line as a dict, or None.

    Not logged, because this runs on every release command. A None is NOT
    skipped by the prompt reader: since HOS-619 review round 2 any line it
    reads that is not one complete JSON object makes its answer unreadable,
    and that refuses (see `_PROMPT_UNREADABLE`).
    """
    try:
        rec = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return rec if isinstance(rec, dict) else None


def _flatten(text: str) -> str:
    """Whitespace collapsed, for comparing two spellings of one prompt."""
    return " ".join((text or "").split())


#: Why the operator's words could not be produced. The caller turns these into
#: DIFFERENT refusals, and that is the whole reason they exist as separate
#: values rather than as one None.
#:
#: MEASURED 2026-09-06: with one message for all of them, establishing which of
#: the two records was missing meant opening the reader, then the raw JSONL of a
#: live transcript, by hand. The two states have nothing to do with each other.
#: `_NO_TRANSCRIPT` and `_NO_RECORDS` are a broken or absent file, which is a
#: machine problem. `_UNCONFIRMED` and `_MISMATCH` are the harness having written
#: one of the turn's two prompt records and not yet the other, which is a
#: TIMING problem the operator resolves by asking again in a fresh turn.
_PROMPT_OK = "ok"
_PROMPT_NO_TRANSCRIPT = "no-transcript"
_PROMPT_NO_RECORDS = "no-records"
_PROMPT_UNCONFIRMED = "unconfirmed"
_PROMPT_MISMATCH = "mismatch"
#: A `last-prompt` record with no typed record to un-truncate it, AND the text
#: is sitting on the harness's 200-character cap. Added 2026-09-21. It is not a
#: timing state and not a broken file: it is the one input shape in which the
#: words the operator wrote LAST are provably not in front of this wall, which
#: is where a prohibition goes.
_PROMPT_TRUNCATED = "truncated"
#: The newest capped record is a slash-command line written AFTER the newest
#: typed record and disagreeing with it. Added 2026-09-25 under HOS-128. A slash
#: command leaves a string user record with no `promptSource` and a capped record
#: carrying the command line, and never a typed record, so the typed record in
#: front of this reader belongs to the turn BEFORE the command. That is a turn
#: boundary, not a disagreement between two records of one prompt: the typed
#: reader has nothing to say for this turn, and the mid-turn reader is asked
#: instead. MEASURED 2026-09-25 over the 25 largest transcripts on this machine:
#: 4064 of 19094 capped records are slash-command lines, 3601 of them `/compact`,
#: and 11762 of 60838 tool_use records sat behind one that disagreed with the
#: newest typed record, every one of them refused as `_PROMPT_MISMATCH`.
_PROMPT_COMMAND = "command"
#: The newest user record carrying a `promptSource` is not the operator's own
#: plain prompt: its source is not typed or queued (a task notification, another
#: session's message, a loop prompt), or its content is not a string (a prompt
#: with an attachment). Added 2026-12-08 under HOS-530. Until then the reader
#: walked past such a record and paired the PREVIOUS turn's typed record with
#: the previous turn's capped record, which agree, so a release in a turn the
#: operator did not open was authorised by a word from an earlier one. MEASURED
#: 2026-12-08 over the 25 largest transcripts on the drafting machine, shapes
#: only: 689 system records with string content and 13 typed or queued records
#: with list content; 5,258 tool_use records sat in a turn whose newest
#: `promptSource` record was a system one; none of 21,078 tool-result records
#: carried a `promptSource`. Like `_PROMPT_COMMAND` it is a turn boundary, and
#: the mid-turn reader is asked instead.
_PROMPT_OTHER_TURN = "other-turn"
#: A line the reader reached before it found the prompt pair cannot be read:
#: it is not one complete JSON object, or it is a `last-prompt` record whose
#: `lastPrompt`, or a user record whose `promptSource`, is not a string. Added
#: 2026-12-15 (HOS-619 review rounds 1 and 2). Until then such a line was
#: skipped and an OLDER prompt answered for the turn. It refuses; nothing
#: older is consulted.
_PROMPT_UNREADABLE = "unreadable"
#: The length of a `lastPrompt` the harness has cut: 200 characters and its
#: ellipsis. MEASURED 2026-12-15 over the 25 largest transcripts here: the
#: longest of them is 201 characters, 858 records.
_CAPPED_LENGTH = 201

#: The first word of a slash command. A path such as `/home/...` is not one: the
#: second slash stops the match before the end of the word.
_SLASH_COMMAND = re.compile(r"/[A-Za-z][\w:-]*")


def _is_slash_command(capped: str) -> bool:
    words = (capped or "").split()
    return bool(words) and _SLASH_COMMAND.fullmatch(words[0]) is not None


def _is_truncated(capped: str) -> bool:
    """Whether this `lastPrompt` is provably not the whole of what was typed.

    The harness cuts `lastPrompt` at 200 characters and appends one ellipsis.
    MEASURED 2026-09-03 over one session's 166 `last-prompt` records: maximum
    length exactly 201, and 83 of them on that cap.

    The ellipsis it appends when it cuts, and nothing else. LENGTH is
    deliberately not evidence here, in either direction: a record longer than
    the cap did not come out of the cutting path at all, so it is whole, and
    testing `len(...) > 200` would have read the one shape that cannot be
    truncated as the one shape that is. A prompt of exactly 200 characters
    arrives without the ellipsis and is whole.

    The cost of reading the ellipsis is a prompt that genuinely ends in one,
    under 200 characters, refusing a release. That is a false refusal, which is
    visible and cheap, and it is the direction this wall errs in everywhere
    else.
    """
    return (capped or "").rstrip().endswith("…")


def _reconcile_detail(typed: str | None,
                      capped: str | None) -> tuple[str | None, str]:
    """The operator's words, full length, and why not when there are none.

    `capped` is the harness-written `last-prompt`, which the model cannot forge
    and which is therefore the provenance guarantee this wall rests on. `typed`
    is the same turn's `type: "user"` record with a `promptSource` in
    `_OPERATOR_PROMPT_SOURCES`, whose
    `message.content` is the SAME TEXT UNTRUNCATED.

    Both, not either: reading `message.content` alone would give up the
    provenance, so the capped record has to confirm it. A prefix, because that
    is exactly the relationship between them.
    """
    if typed is None:
        # A session recorded before `promptSource` existed. The capped text is
        # all there is, and it is CUT AT 200 CHARACTERS PLUS AN ELLIPSIS, so
        # anything the operator wrote past that is invisible here.
        #
        # WHICH IS WHY A CAPPED ONE NO LONGER AUTHORISES, since 2026-09-21.
        # Returning it kept exactly the hole this wall's own 2026-09-03 fix was
        # written to close: a 303-character prompt that asks for a push and
        # forbids it at the end authorises the push through its 201-character
        # copy. The fix that day reached the case where a typed record EXISTS;
        # this branch is the same defect with nothing to un-truncate it, and it
        # is reachable. MEASURED 2026-09-21 over the 25 largest transcripts on
        # this machine, replaying this reader at all 42,095 tool calls whose
        # turn could be resolved: 5,347 of them would have been answered from a
        # capped record with no typed record beside it, 1,811 of those from a
        # capped record that is not a prefix of the prompt of the turn the tool
        # call belongs to. A short capped record is whole, so it still answers.
        if capped is None:
            return None, _PROMPT_NO_RECORDS
        if _is_truncated(capped):
            return None, _PROMPT_TRUNCATED
        return capped, _PROMPT_OK
    if capped is None:
        return None, _PROMPT_UNCONFIRMED  # unconfirmed origin: refuse
    # A whole capped record answers only for the same text. A prefix match is
    # accepted only when the capped record is CUT, because otherwise a newer
    # complete short prompt ("fix the typo") let an older, longer typed record
    # ("fix the typo and push it") answer for it (HOS-619 review round 1).
    # MEASURED 2026-12-15 over the 25 largest transcripts on this machine,
    # pairing each `last-prompt` with the newest typed record before it:
    # 8,854 equal, 1,099 a prefix ending in the ellipsis, 0 a prefix without
    # one, 2,139 neither; the longest `lastPrompt` is 201 characters.
    if _flatten(typed) == _flatten(capped):
        return typed, _PROMPT_OK
    head = _flatten(capped).rstrip("…").rstrip()
    cut = _is_truncated(capped) or len(capped) == _CAPPED_LENGTH
    if cut and head and _flatten(typed).startswith(head):
        return typed, _PROMPT_OK
    return None, _PROMPT_MISMATCH


#: The `promptSource` values whose user record carries the operator's own
#: keystrokes. "queued" is a prompt he typed while the model was still working,
#: delivered at the next turn boundary. It was absent until 2026-10-12, and the
#: wall then took the PREVIOUS typed prompt as his word and refused with a
#: mismatch: MEASURED 2026-10-12 by HELM in its own transcript, record 656 carried his
#: merge instruction as "queued" while `last-prompt` carried the same text. Over
#: the 25 largest transcripts on this machine the same day: 111 queued records,
#: 97 of the 107 with string content confirmed by a `last-prompt` prefix.
#: "system" stays out: 1,215 records, task notifications, cross-session
#: deliveries and loop prompts, none confirmed by a `last-prompt` record. The
#: capped prefix check in `_reconcile_detail` still applies to both, and it is
#: what stops a forged record.
_OPERATOR_PROMPT_SOURCES = ("typed", "queued")


def _last_operator_prompt_reason(transcript_path: str) -> tuple[str | None, str]:
    """The operator's verbatim most recent typed prompt, and why not when absent.

    IT USED TO RETURN A TRUNCATED COPY. `lastPrompt` is capped: MEASURED
    2026-09-03 over this session's own transcript, 166 `last-prompt` records,
    maximum length exactly 201, and 83 of them on that cap. Half the operator's
    prompts arrived here cut off, and with a 303-character prompt that asks for
    a push and forbids it at the end, the full text refused the push while the
    201-character copy AUTHORISED it. The wall lost the one word it exists to
    obey.

    Reads the tail first, because the transcript reached 127,337 lines in the
    session this wall was written in and this runs inside a synchronous hook.
    Falls back to the whole file whenever the tail holds no TYPED record, which
    happens after a very long single turn; a capped record alone is not enough
    to stop reading, and the comment at that line carries the measurement of
    what it cost when it was. None on any failure, and the caller treats None as
    a refusal.

    THE TIMING THIS REPORTS ON, measured rather than reasoned about. The two
    records are not written together. MEASURED 2026-09-06 over 982 turns that
    contain a tool call, across the 25 largest transcripts on this machine: in
    515 of them (52.4%) the turn's `last-prompt` record is written AFTER the
    first `tool_use` record of that turn. A commit issued as the first tool call
    of a turn therefore lands, about half the time, on a transcript holding the
    full typed record and the PREVIOUS turn's capped one, which is
    `_PROMPT_MISMATCH`, or no capped record at all, which is `_PROMPT_UNCONFIRMED`.
    Both refuse, and refusing is right: a forged typed record looks exactly the
    same. What was wrong was saying it in the words used for an unreadable file.
    `check_release_gate` now re-reads on those two before it refuses; the
    measurement of what a wait can and cannot reach is at `_await_prompt_records`.

    One mismatch is not a timing state at all, and is reported as
    `_PROMPT_COMMAND`: see that constant.

    And one answer is a turn boundary of another kind, `_PROMPT_OTHER_TURN`
    (HOS-530): the newest user record carrying a `promptSource` is not a typed
    or queued prompt with string content, so no typed record on file speaks for
    this turn. A user record with NO `promptSource` (a tool result, a slash
    command line, a compaction summary, every prompt of a session recorded
    before the field existed) is still walked past, as before.
    """
    if not transcript_path:
        return None, _PROMPT_NO_TRANSCRIPT
    p = Path(transcript_path)
    if not p.is_file():
        return None, _PROMPT_NO_TRANSCRIPT

    def _decide(typed: str | None, capped: str | None, capped_newer: bool,
                stop: str | None) -> tuple[str | None, str]:
        if stop is not None:
            return None, stop
        prompt, why = _reconcile_detail(typed, capped)
        if why == _PROMPT_MISMATCH and capped_newer and _is_slash_command(capped):
            return None, _PROMPT_COMMAND
        return prompt, why

    def _scan(blob: bytes,
              partial_first: bool) -> tuple[str | None, str | None, bool, str | None]:
        lines = blob.splitlines()
        if partial_first and lines:
            lines = lines[1:]
        typed = capped = None
        capped_newer = False
        stop = None  # _PROMPT_OTHER_TURN or _PROMPT_UNREADABLE: nothing older answers
        for raw in reversed(lines):
            # ONE RULE for every line read, not a rule per record kind (HOS-619
            # review round 2): a line that is not one complete JSON object, a
            # torn one anywhere or a `last-prompt` or prompt record whose field
            # has the wrong type, makes the answer unreadable, and it refuses.
            # Nothing older than it is consulted. A torn final line written
            # while the hook reads is a false refusal, in the safe direction.
            # MEASURED 2026-12-15 over the 25 largest transcripts here: 1 such
            # line in 242,815, a run of NUL bytes in the middle of one file.
            rec = _loads_or_none(raw)
            if rec is None:
                stop = _PROMPT_UNREADABLE
                break
            kind = rec.get("type")
            if kind == "last-prompt" and not isinstance(rec.get("lastPrompt"), str):
                stop = _PROMPT_UNREADABLE
                break
            if (kind == "user" and "promptSource" in rec
                    and not isinstance(rec.get("promptSource"), str)):
                stop = _PROMPT_UNREADABLE
                break
            if capped is None and kind == "last-prompt":
                capped = rec["lastPrompt"]
                capped_newer = typed is None
            if typed is None and kind == "user" and "promptSource" in rec:
                message = rec.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if (rec.get("promptSource") in _OPERATOR_PROMPT_SOURCES
                        and isinstance(content, str)):
                    typed = content
                else:
                    # HOS-530: this turn was opened by something that is not
                    # the operator's plain prompt. Nothing older speaks for it.
                    stop = _PROMPT_OTHER_TURN
                    break
            if typed is not None and capped is not None:
                break
        return typed, capped, capped_newer, stop

    try:
        size = p.stat().st_size
        window = 1 << 18  # 256 KiB
        with p.open("rb") as fh:
            if size > window:
                fh.seek(size - window)
                typed, capped, capped_newer, stop = _scan(fh.read(), partial_first=True)
                if typed is not None or stop is not None:
                    return _decide(typed, capped, capped_newer, stop)
                # IT USED TO STOP HERE ON A CAPPED RECORD ALONE, and that is
                # how a prompt from an earlier turn reached the wall wearing
                # `_PROMPT_OK`. The tail is 256 KiB; one turn's tool output can
                # fill it, so the turn's typed record scrolls out of the window
                # while `last-prompt` records stay in it, being written far
                # more often: 7,144 of them against 1,647 typed records in the
                # largest transcript here. Finding one was read as "found
                # something", the
                # whole-file fallback never ran, and `_reconcile_detail` then
                # took its legacy branch and returned a 200-character copy of
                # SOME turn's prompt.
                #
                # MEASURED 2026-09-21, replaying this reader at every tool call
                # across the 25 largest transcripts on this machine: with the
                # old condition, 5,347 of 42,095 resolved tool calls were
                # answered from a capped record alone, 1,811 of them from one
                # belonging to another turn. Re-scanning the whole file finds
                # the current turn's typed record in 1,811 of those 1,811.
                #
                # Strictly narrowing: the whole-file scan sees the same capped
                # record the window saw plus whatever typed record precedes it,
                # so the outcome is either the same prompt at full length or a
                # refusal. It can never authorise something the old path
                # refused.
                fh.seek(0)
                return _decide(*_scan(fh.read(), partial_first=False))
            return _decide(*_scan(fh.read(), partial_first=False))
    except OSError:
        return None, _PROMPT_NO_TRANSCRIPT


# ============================================================
# The check at the action point: pre-push hooks and send-email.py
# ============================================================

#: The two variables a Bash tool call's child sees (MEASURED 2026-12-15, see
#: the module docstring).
CLAUDE_ENV = "CLAUDECODE"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
#: A session id is a UUID. Anything else is refused before it reaches a glob,
#: so `*`, `..` or `/` in the variable cannot pick some other file.
_SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DISPATCH = Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "_dispatch.py"
_ANCESTRY_LIMIT = 64


def _parent_and_comm(pid: int) -> tuple[int, str] | None:
    """`(ppid, comm)` from /proc/<pid>/stat; the comm may hold spaces and `)`."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    head, _, tail = stat.rpartition(")")
    fields = tail.split()
    if not head or len(fields) < 2 or not fields[1].isdigit():
        return None
    return int(fields[1]), head.partition("(")[2]


def claude_ancestor(pid: int | None = None) -> int | None:
    """The pid of the nearest ancestor that is Claude Code, or None."""
    pid = os.getppid() if pid is None else pid
    for _ in range(_ANCESTRY_LIMIT):
        if pid <= 1:
            return None
        got = _parent_and_comm(pid)
        if got is None:
            return None
        ppid, comm = got
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""
        if comm == "claude" or "/claude/versions/" in exe:
            return pid
        pid = ppid
    return None


def transcript_for(env: dict) -> Path | None:
    """The session's transcript, found by its id, or None when it is not one file."""
    sid = env.get(SESSION_ENV) or ""
    if not _SESSION_ID_RE.fullmatch(sid):
        return None
    home = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    found = [p for p in (home / "projects").glob(f"*/{sid}.jsonl") if p.is_file()]
    return found[0] if len(found) == 1 else None


#: The content of the record a `!` command leaves (see the module docstring).
_BANG_INPUT_RE = re.compile(r"\s*<bash-input>(.*)</bash-input>\s*", re.DOTALL)
_BANG_WINDOW = 1 << 18  # 256 KiB: the entry is the newest record, so the tail holds it


def _bang_command(transcript: Path) -> str | None:
    """The command of the operator's `!` entry when it is the newest record, else None.

    Walks back from the end of the transcript over records that are neither
    user nor assistant and over harness meta records. The first user or
    assistant record decides: a `!` entry (`rowSource: "local"`, no
    `promptSource`, not a sidechain, `<bash-input>` content) gives its command;
    anything else, a torn line included, gives None.
    """
    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as fh:
            if size > _BANG_WINDOW:
                fh.seek(size - _BANG_WINDOW)
            lines = fh.read().splitlines()
    except OSError:
        return None
    if size > _BANG_WINDOW and lines:
        lines = lines[1:]
    for raw in reversed(lines):
        if not raw.strip():
            continue
        rec = _loads_or_none(raw)
        if rec is None:
            return None
        if rec.get("type") not in ("user", "assistant"):
            continue
        if rec.get("type") == "user" and rec.get("isMeta") is True:
            continue
        message = rec.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (rec.get("type") != "user" or rec.get("rowSource") != "local"
                or "promptSource" in rec or rec.get("isSidechain") is True
                or not isinstance(content, str)):
            return None
        got = _BANG_INPUT_RE.fullmatch(content)
        return got.group(1).strip() if got else None
    return None


def _bang_authorises(dispatch, command: str | None, action: str) -> bool:
    """Whether the operator's own `!` command is itself this action."""
    if not command:
        return False
    if action == "push":
        return dispatch.release_action(command) == "push"
    if action == "send":
        return dispatch.mattermost_send_action(command) == "send"
    return False


def _load_dispatch():
    """The release gate by path, for its own word rules."""
    spec = importlib.util.spec_from_file_location("_heading_dispatch_words", _DISPATCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def authorise(action: str, env: dict | None = None,
              ancestor: int | None | bool = True) -> tuple[bool, str]:
    """Whether `action` ("push" or "send") may run here, and why not.

    Outside a Claude Code session: allowed, untouched. Inside one: allowed only
    when the release gate's reading of the session's latest operator prompt
    (or a word he typed mid-turn) authorises the action. `ancestor=True` means
    "look it up"; a test passes an explicit pid or None.
    """
    env = dict(os.environ) if env is None else env
    if ancestor is True:
        ancestor = claude_ancestor()
    # ANY sign of a session makes it one (HOS-619 review round 1): until then
    # a session id with `CLAUDECODE` unset and no ancestor read as outside.
    # A variable counts by its PRESENCE, not its value (round 2): set to the
    # empty string, it still marks a session.
    if CLAUDE_ENV not in env and SESSION_ENV not in env and ancestor is None:
        return True, "not started from a Claude Code session"
    transcript = transcript_for(env)
    if transcript is None:
        return False, (
            f"this {action} was started from a Claude Code session, and that "
            f"session's transcript could not be found ({SESSION_ENV} is "
            f"{env.get(SESSION_ENV)!r}), so the operator's word cannot be read. "
            "Refused: a session whose word cannot be read does not get to act.")
    dispatch = _load_dispatch()
    if _bang_authorises(dispatch, _bang_command(transcript), action):
        return True, f"the operator's own `!` command runs this {action}"
    prompt, why = _last_operator_prompt_reason(str(transcript))
    if prompt is None and why in (_PROMPT_UNCONFIRMED, _PROMPT_MISMATCH):
        prompt, why, _ = dispatch._await_prompt_records(str(transcript))
    if prompt is not None and dispatch.prompt_authorises(prompt, action):
        return True, "the operator's latest prompt asks for it"
    # The mid-turn word is read only where the release gate reads it: a turn
    # opened by a slash command or by something other than the operator, or a
    # readable prompt that does not ask. Records in flight, a truncated prompt
    # or an unreadable file refuse first, as they do in `check_release_gate`.
    if prompt is None and why not in (_PROMPT_COMMAND, _PROMPT_OTHER_TURN):
        return False, (
            f"this {action} was started from a Claude Code session, and the "
            f"operator's latest prompt could not be read with certainty "
            f"(reader: {why}). Refused; he types the word in a fresh prompt.")
    mid = dispatch._mid_turn_operator_word(str(transcript))
    if mid is not None and dispatch.prompt_authorises(mid, action):
        return True, "the operator asked for it mid-turn"
    return False, (
        f"this {action} was started from a Claude Code session, and the "
        f"operator's latest prompt in that session does not ask for a {action} "
        f"(reader: {why}). Only the operator's own word releases it: he types "
        "it in a fresh prompt, or runs the command himself outside Claude.")


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("push", "send"))
    args = parser.parse_args(argv)
    try:
        ok, why = authorise(args.action)
    except Exception as exc:  # noqa: BLE001 - reported, and refused: fail closed
        print(f"operator word: the check failed ({type(exc).__name__}: {exc}); "
              f"the {args.action} is refused.", file=sys.stderr)
        return 1
    if not ok:
        print(f"{args.action.upper()} REFUSED: {why}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
