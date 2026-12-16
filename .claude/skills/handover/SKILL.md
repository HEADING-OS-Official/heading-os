---
name: handover
description: "Save a manual handoff of the current session into `handoff-archive` without running /compact (formerly called /checkpoint). Use it when you want to record the state of the work and be able to come back later with a clean context; to save and clear the context at once, there is /clear-handover. Started by the explicit command /handover OR by a call from outside through the Skill tool. NEVER auto-trigger: an ordinary phrase does not start the skill, because its router is manual and it has no triggers."
allowed-tools: "Read, Bash(date:*), Bash(.venv/bin/python scripts/checkpoint-paths.py:*)"
argument-hint: "[note] | unattended on|off|status"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "3.0"
x-heading-capability:
  what: >
    Writes a manual session handoff (objective, current state, files touched,
    next steps, continuation prompt) to `handoff-archive` so
    the session can be resumed later with clean context. Formerly /checkpoint.
  how: >
    Two ways in. Type /handover [optional note], or call it from outside
    through the Skill tool. An ordinary message never fires it: router mode
    manual, no trigger phrase. One command, `checkpoint-paths.py --write`, takes
    the handoff text on stdin and writes the archive file plus the .latest/
    pointer files the SessionStart inject hook reads. The skill itself never
    runs /compact or /clear; freeing the context is /second-wind's job.
  when: >
    Use before switching tasks, before a risky action, or when the
    threshold menu appears. To save and free the context in one step use
    /second-wind, or /clear-handover to always clear. For
    reflective end-of-session capture use /calibrate; for cross-session memory
    consolidation use /dream.
x-heading-routing:
  category: Operations
  label: /handover [note]
  triggers:
    - NEVER auto-trigger. Explicit `/handover [optional note]` only (formerly `/checkpoint`, which is now the built-in alias of `/rewind`). Saves a manual session handoff to `handoff-archive` without running /compact. `unattended on|off|status` switches unattended mode for this session.
  exclusions:
    - Auto-resume after /compact handled by checkpoint-save.py (PostCompact)
    - reflective end-of-session -> /calibrate
    - cross-session memory consolidation -> /dream
    - save and free the context in one step -> /second-wind
    - save and always clear -> /clear-handover
  router: manual
---


# /handover

Save a manual session handoff without running `/compact` or clearing context.

"/checkpoint" in an older note means this skill. To save and then clear the context, use
`/clear-handover`, which follows this same procedure.

## What this does

- Hands the handoff text to ONE command, `.venv/bin/python scripts/checkpoint-paths.py
  --write`. It writes the combined handoff file to `handoff-archive`, a
  logical name the workspace resolver places.
- The same command writes all FOUR pointer files under `.latest/` in the
  runtime address `runtime:handoff/state`. This session's pair
  `.latest/{session-slug}/{summary.md,prompt.md}` is what the SessionStart
  inject hook reads. This checkout's pair
  `.latest/.checkout/{checkout}/{summary.md,prompt.md}` is what `/prime` and
  `/next` read, so HELM and each YARD see only their own handoff.

## Procedure

### Step 0 - Handle a switch argument first

Split `$ARGUMENTS` on whitespace. If the FIRST token is exactly `unattended`,
this is a switch. It is not a handoff. Anything else is a note, including a word
that merely begins with it. Match the whole token, never a prefix.

Run one of these, then stop. Do not write any file.

```bash
.venv/bin/python scripts/checkpoint-paths.py --unattended on
.venv/bin/python scripts/checkpoint-paths.py --unattended off
.venv/bin/python scripts/checkpoint-paths.py --unattended status
```

Report the command output in one line, then stop. For `unattended on` the
operator is about to leave, so a question here defeats the switch.

The switch applies to this session only. It overrides the environment default
and the yard default in both directions. It needs no cleanup. The state file carries a
session key, and the pruner removes it with the session.

### Step 1 - Get this session's paths

```bash
.venv/bin/python scripts/checkpoint-paths.py
```

It emits `key=value` lines, among them `session_id`, `archive`,
`master_instruction` and `compacted`. A `compacted` value that starts with
`yes` means a compaction came before this handoff. Details from before it may
be missing from your context, so say so in `Current state`.

If the script is unavailable, stop and say so: the write in Step 2 needs it too.

### Step 2 - Write the handoff with one command

Read `references/handoff-template.md` first. It holds the section list, in
order, and the self-check: every operator message of this session has one line
under `## Operator messages`, with its status. Then pass the whole text on stdin
through a quoted heredoc, so no backtick in it is executed.

Check `handoff_mode` in the paths output of Step 1. When it is `assembled`, use
the template's "Assembled mode" section instead. You write the short part.
`--write` adds `## Session records (assembled by the script)` and the
`Generated:`, `Session:` and `Trigger:` lines. When it is `full`, or absent,
write the full template as before.

```bash
.venv/bin/python scripts/checkpoint-paths.py --write <<'HANDOFF'
# Handoff - manual checkpoint
...the sections from the template...
HANDOFF
```

The script adds what the model must never write. That is the `Master instruction:` and `Compacted before this handoff:` header lines, the pinned items (`/pin`) as `## Pinned items`, the continuation prompt and the list of archived prompts.

It then writes both pointer pairs from the archive, the master line first in
each. A non-zero exit names what is wrong: fix it and run the command again.

#### Cold read before the write

The next session reads the handoff with no memory of this one. Test the
handoff that way before the write. `/clear-handover` and `/second-wind`
inherit this step.

1. Write the handoff text to `goldfish/<stamp>-handoff-draft.md` under the
   directory that `.venv/bin/python scripts/data-path.py scratch` prints.
2. Dispatch the `goldfish` agent in mode `reader`, per Phase 1 of
   `.claude/skills/goldfish/SKILL.md`. Use this audience: "a new Claude session
   that resumes this work with no memory of this conversation".

   In `assembled` mode, the draft holds your short part only. Run
   `.venv/bin/python scripts/checkpoint-paths.py --facts`, which writes nothing,
   and save its output beside the draft as `<stamp>-handoff-records.md`. Pass
   that file as `--context`, and use the audience and the three extra checks of
   § Cold read in assembled mode of `references/handoff-template.md`.
3. Triage the findings per `.claude/skills/goldfish/references/triage.md`.
   Apply every FIX to the draft. Put every ESCALATE item under
   `## Open issues`.
4. Add one line at the end of `## Current state`:
   `Cold read: <n> findings, <f> fixed, <e> escalated.`
5. Write the draft: `.venv/bin/python scripts/checkpoint-paths.py --write [--kind K] < <draft file>`.

`/second-wind` and `/clear-handover` run items 1 to 4 as their Step 0, before
the start stamp. The reason: the agent replies only after a turn ends. Their
Stop hook checks the archive at the first turn end after the stamp.

A missing cold read never blocks the write. If the agent type is not loaded,
or the reply is `INCOMPLETE`, write `Cold read: not run (<reason>)` and
continue to step 5. Run no re-review here.

### Step 3 - Respond to the user

Reply with:

1. Full path of the archive file written (the script's `wrote` line)
2. Confirmation that the script updated this session's pointer pair and the shared pair
3. One-line current state summary
4. Recommendation: "Run `/second-wind` if you want to free context now. Otherwise nothing else happens - the checkpoint stays on disk for resume."

Do NOT continue implementation, do NOT call `/compact`, do NOT clear the session. Wait for the user's next instruction.

## Unattended mode, the menu and handoff freshness

Read `references/unattended-and-freshness.md` when the question is about the threshold menu, `/second-wind`, handoff freshness, unattended mode or its environment defaults.

The switch belongs to the operator. The assistant never lowers it.

At the end of unattended work, declare the plan finished:

```bash
.venv/bin/python scripts/checkpoint-paths.py --done "plan X: 7 of 7 items"
```

The Stop hook reads session state, never prose. `--done` also prints the session's `Unattended:` line. Copy that line verbatim into the final report and, in a yard, into the closing Lific comment.

## NEVER

- Never invoke `/compact` automatically as part of this skill
- Never clear context as part of this skill
- Never proceed with the next task unless the user explicitly says so after seeing the checkpoint report
- Never write the archive or a pointer file by hand - `--write` writes all five, and a hand-written pointer can disagree with its archive
- Never write into another session's pointer directory
