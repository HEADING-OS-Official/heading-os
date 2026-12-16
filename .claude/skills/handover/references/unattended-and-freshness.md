# Handover: unattended mode, the menu and handoff freshness

Consumed by: `.claude/skills/handover/SKILL.md`, § Unattended mode, the menu and handoff freshness.
Last Updated: 2026-12-07

What happens around a handoff and is not a step of writing one: the threshold menu and `/second-wind`, the handoff freshness count, unattended mode, how an unattended stretch ends, and the environment defaults. Moved here from the skill body on 2026-12-07, word for word.

## Freeing the context: the menu and /second-wind

The Stop hook shows one menu at the first threshold (35%) and a last call at the
second (40%), each once. The menu offers `/second-wind` and "Continue as is".
`/second-wind` writes a handoff like this skill does. The hook then sends
`/clear` when nothing runs in the background. It sends `/compact` when `/loop`,
cron, `/goal`, background agents or monitors run. Claude Code compacts by itself near
60% (`CLAUDE_CODE_AUTO_COMPACT_WINDOW` 635000). Spec:
`2026-10-14-second-wind-design/spec.md` under the registry name `drafts`.

Read `mode-mechanics.md` in the data repository at
`$(.venv/bin/python scripts/data-path.py path skill-design-references skill=checkpoint)/mode-mechanics.md`.
The directory keeps the skill's former name.
A public clone does not have it, and this file is then the whole account.

## Handoff freshness

A second trigger, separate from the menu (HOS-315, approved 2026-11-01): the
menu stays one showing and a last call. At each Stop in HELM the hook counts
the events since this session's newest handoff. Four kinds count: merge
commits on the main clone's `main`, Lific issues this session created or
moved, prompts it archived, and messages the operator typed. Background-task
reports, briefs and relayed words are not his. At 3 events or 60 minutes of work, whichever comes
first, the handoff is stale. A silence counts as at most 5 minutes of work.

- Neither mode prints a message or blocks a Stop over freshness (HOS-384, 2026-11-19); the age shows on the status line only.
- The status line shows the age: `handoff 42m/3ev`, yellow once stale.
- Never in a yard (`HEADING_OS_YARD=1`): handoffs there are not HELM's.

A source that cannot be read counts as nothing and is named once. Thresholds:
`CLAUDE_HANDOFF_FRESH_EVENTS` (default 3) and `CLAUDE_HANDOFF_FRESH_MINUTES`
(default 60); an invalid value gives the default.

## Unattended mode

Unattended mode decides what happens when the session pauses and nobody answers.
It is OFF by default in HELM and ON by default in a yard, whose agent starts
with `HEADING_OS_YARD=1` (operator decision 2026-10-14). The switch and its
record survive `/clear`.

```bash
.venv/bin/python scripts/checkpoint-paths.py --unattended on
```

The slash command `/unattended on|off|status` is a shorter route to the same
switch. It runs the command above and nothing else.

At every pause, at any context level, the Stop hook then waits instead of asking. The wait
shows a countdown in the HERDR label, so a still terminal is visibly a wait and
not a hang. Type anything inside it, and the turn goes back to you within one
poll. Stay silent for the whole wait, and the hook tells the assistant to carry
on.

Use it for work that runs past the time you are at the keyboard: overnight, or
across a weekend.

At the threshold menu the same wait applies. The menu stays on screen, and the
countdown runs in the HERDR label. Stay silent, and the assistant runs
`/second-wind` by itself; the hook then sends `/clear` or `/compact`. After
`/clear` the new session continues from the handoff's `## Safe resume` block.
Outside HERDR nothing can be sent, so the work continues and Claude Code's own
compaction frees the context near 60%.

The switch belongs to the operator. The assistant never lowers it.

The status line names its state on every render: `⏵ unattended` or
`⏸  manual`. Read it there. Turn the mode off yourself when you want the window
back:

```bash
.venv/bin/python scripts/checkpoint-paths.py --unattended off
```

**Nothing lowers the switch except you.** The bounds below stop a stretch. They
hand the turn back and leave the mode on, so your next instruction resumes it.

### How a night ends

The assistant declares the plan finished. This is the primary signal, and it is
explicit. Run this at the end of the work:

```bash
.venv/bin/python scripts/checkpoint-paths.py --done "plan X: 7 of 7 items"
```

The Stop hook reads session state. It never reads prose. So an assistant that
writes "the work is finished" and stops has told the mechanism nothing, and the
next pause continues it again. The continuation message names this command at
every pause for that reason.

`--done` also prints the session's `Unattended:` line, for example
`Unattended: continued on its own 12 time(s), ...; last stop: ...`. Code writes
it from session state, and every handoff header carries it too. Copy it
verbatim into the final report and, in a yard, into the closing Lific comment
(operator decision 2026-10-14).

Your next instruction clears the marker on its own. You do not run a command to
resume.

A stuck run ends on its own. Three continued turns in a row with no tool call
stop the stretch, because a turn that only writes text has moved nothing.

The ceiling is the backstop, for the case where the marker never arrives. It
stops a stretch after 100 continuations. Measure one night before you move that
number with `CLAUDE_HANDOFF_UNATTENDED_MAX`.

**A stopped stretch is silent by design.** The hook records why it stopped, and
when, in the session state. The ceiling stop and the no-progress stop also send one
Telegram notice, when you configured a target; the done marker sends none. Read that state with
`--unattended status`.

The plain continuation stays quiet whenever something else already drives the
Stop event. Three signals claim it. A scheduled `/loop` wakeup claims it.
In-flight background work claims it. A ralph-loop that names this session
claims it. The threshold menu still shows, and names what runs.

`/second-wind` reads `/goal` from this session's transcript: a typed `/goal`
command with a condition, not cleared since. An active goal makes it send
`/compact`, because `/clear` removes the goal.

Environment defaults, for the whole workspace rather than one session:

```json
"env": {
  "CLAUDE_HANDOFF_UNATTENDED": "1",
  "CLAUDE_HANDOFF_UNATTENDED_WAIT": "10",
  "CLAUDE_HANDOFF_UNATTENDED_POLL": "2",
  "CLAUDE_HANDOFF_UNATTENDED_MAX": "100"
}
```

**A wait outside 1 to 60 seconds is ignored, and you get 60.** This is not a
clamp. `env_int` returns the DEFAULT on any invalid value, so `WAIT=600` gives
60. `WAIT=0` also gives 60, not the nothing you asked for. Measured
2026-08-20. Raise the hook's own registered timeout first if you need a longer
grace period. Read `mode-mechanics.md` for the cost of a long wait.

**The wait can also be SHORTER than you set.** The hook bounds the grace period
against its own registered timeout, so a Stop that already spent time on other
work grants less. The continuation prints the number it actually gave you.
