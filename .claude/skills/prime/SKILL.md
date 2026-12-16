---
name: prime
description: "Initialize a working session: load the workspace context, run the health checks, surface what needs attention and recommend skills for the day. Typed command only."
argument-hint: "(no arguments)"
disable-model-invocation: true
allowed-tools: "Read, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.3"
x-heading-capability:
  what: >
    Initializes a working session - loads full workspace context (personal, business, strategy, current data, pipeline, key contacts, datastore index), runs CRM/knowledge/sync/daemon health checks in parallel, surfaces what needs attention, and recommends the day's skills.
  how: >
    Explicit-invocation only (disable-model-invocation) - type /prime. Health block runs in-process via scripts/prime-health-parallel.py; ends by asking what to work on today.
  when: >
    Use once at the start of every working session. Mid-session, for a next-step recommendation use /next; for the daily briefing alone use /dashboard.
x-heading-routing:
  category: Operations
  triggers:
    - NEVER auto-trigger. Explicit `/prime` or "prime" only.
  exclusions:
    - All natural language
  router: manual
---

**Data addresses.** A name in backticks is a logical name, never a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` before the file operation.

# Prime

> Initialize the session. Load full context. Surface priorities. Recommend today's agents.

---

## Read

First, read `.workspace-identity.json` to determine workspace type. `ceo-master` is the only type there is; an absent file means a public clone.

CLAUDE.md is already auto-loaded by the Claude Code harness (visible in the system prompt's `claudeMd` block) - do NOT re-read it.

Load the following files in this order. Each entry is a LOGICAL name, not a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` and read what that prints.

1. `personal-info` - who the operator is
2. `business-info` - the company and its products
3. `strategy` - strategic priorities and arc
4. `current-data` - current metrics, milestones, active workstreams
5. `people` - **read only the "Top 10 Active Contacts (summary)" section.** Full file remains available - Read `people` when a specific named contact requires deeper context.
6. `pipeline` - active deals and investor conversations
7. `workspace-overview` - **read only the H1 + "## Index" section.** Defer the per-section detail to lazy-read when a specific tool, script, or system needs deeper context.
8. `datastore-index` - **read only the H1 + "## Top-Level Structure (summary)" section.** Defer the per-document tables to lazy-read when a specific fact needs validating.

---

## Summary

After reading, provide a structured session brief:

## Setup-wizard status check (first line of brief when incomplete)

If `.workspace-identity.json` is absent (a public clone), run:

`.venv/bin/python scripts/apply-wizard-answers.py --status`

Parse the returned `completion_pct`. If it is `< 100`, prepend this line to the brief above every other section:

> Setup is `<completion_pct>`% complete - `<required.pending + required.skipped>` required questions open. Run /setup-wizard to finish.

Skip entirely when:
- `.workspace-identity.json` exists (the CEO master workspace; any other type makes `--status` exit non-zero anyway), OR
- `--status` exits non-zero, OR
- `completion_pct >= 100`.

### 1. Context Confirmation
Brief statement: who the user is, what the company is, where we are (post-launch, deployments in progress), current operational state. Include workspace type (CEO master or public clone) as detected from `.workspace-identity.json`.

### 2. Pipeline Pulse
Summary of active deals, investor conversations, and partnership discussions from pipeline.md. Flag anything requiring immediate attention.

### 2.1 Previous Session Handoff

Read THIS checkout's pointer: `.venv/bin/python scripts/checkpoint-paths.py` prints its
resolved path as `checkout_summary_pointer`. It is the newest handoff written
from this checkout, by the checkpoint hooks, so HELM and each YARD see only
their own. If the file is absent, skip this section and do not mention
handoffs. Never read `.latest/summary.md` under `runtime:handoff/state` instead:
that machine-wide pointer is retired, and what it holds may be another
checkout's handoff (HOS-158).

The file carries four things this section needs. A `Source:` line names the full
archive. A `Generated:` line gives the ISO timestamp. A `Trigger:` line says what
caused the save. A `## Next steps` list follows them. Present:

> ## Previous session handoff
> Generated: {Generated}
> Trigger: {Trigger}
> Next: {the first bullet under `## Next steps`}
> Full record: {Source}
>
> Resume this work, or start fresh?

On **resume**, read the archive named on the `Source:` line — that file is the
record, and the summary here is a bounded copy of it. On **fresh**, say nothing
further and move on. Archive NOTHING: the handoff already IS the archive, and
`.latest/` holds pointers that the next save overwrites on its own.

This section covers a session started cold. After a compaction, a `/clear`, or a
`--resume`, `.claude/hooks/checkpoint-inject.py` injects the same handoff at
SessionStart. The compaction summary in context is fresher than the pointer.
Do not repeat it.

### 2.4-2.19 Parallel Health Block

Run the health checks in parallel via one helper:

```bash
.venv/bin/python scripts/prime-health-parallel.py
```

**Run it from the launch directory, the engine clone; never `cd` into the data repository, which has no `scripts/`.** The scripts resolve all data themselves. If the helper errors, debug it in place. Never the bare `python`. On this machine it is the system 3.12 without the pinned packages. MEASURED 2026-10-01: it made the Memory panel print `orphans NOT checked`, because the system interpreter lacked a package the memory panel needed.

This single invocation runs every check in the `CHECKS` registry of `scripts/prime-health-parallel.py` in parallel. It prints each check under its own banner, in the order /prime expects. The registry is the source of truth for the list. The first checks are Session hooks armed, CRM health, Knowledge health, Memory file scan, the Hindsight memory server, Email-Intel state and Threads archive-scan. Then come the daemon checks, Odin cadence, Ops-radar, Reminders due, the Dream-shadow worklist, component updates, the Lific board and the document version registry. Several panels print nothing when they have nothing to say.

After the parallel block prints, render the **Active Threads panel**. This part is not in the parallel script, because it must read the per-thread files:

1. Read the live set from disk:

   ```bash
   .venv/bin/python scripts/thread.py list --status active
   ```

   Each line is `[status] <type>/<slug> - <title> (last_touched: DATE)`. A quiet
   thread carries a suffix: `[quiet until DATE]` for a dated pause, or
   `[quiet indefinitely]` for a freeze with no end date. Never surface a thread
   that carries either suffix. If the command prints nothing, no threads are
   open: skip the panel silently and continue.

2. For each thread, read its `## Open follow-ups` section from
   `.venv/bin/python scripts/thread.py show <slug>`, where `<slug>` is the part after
   `<type>/` in the list line.
3. Count unchecked `- [ ]` items.
4. Render as:

```text
## Active Threads (N)

Business (M):
  - <title> - last <DATE> [K follow-ups open]
  ...

Personal (P) [CEO-ONLY]:
  - <title> - last <DATE> [K follow-ups open]
  ...
```

The archive-scan results from the parallel block above feed this section: if candidates exist, surface them with "Archive candidates: <list>. Run `.venv/bin/python scripts/thread.py archive-scan --apply` to archive." If no candidates and no error, render no panel (silent success).

A failing health check in the parallel block never blocks the others; one failure is reported inline and /prime continues.

### 3. Upcoming Events & Deadlines
From current-data.md: any events, meetings, or deadlines in the next 30 days.

### 4. Strategic Heading
Current strategic heading and any drift signals visible from context.

### 5. Data Freshness
Check context file headers for `> Last verified: YYYY-MM-DD` dates. Flag any context file older than 30 days as stale. Note if DataStore has key documents loaded or is still sparse.

Also check sync output files. Three of them count: `exchange-calendar-cache` and `exchange-email-cache` (`.venv/bin/python scripts/data-path.py path exchange-calendar-cache`, and the same for the other), and the email-intelligence `state.json` (`.venv/bin/python scripts/data-path.py path email-intel-state`). Flag any whose mtime is older than 48 hours RED, with the literal label "SYNC STALE". The line format is:

> SYNC STALE: exchange-calendar-cache upcoming.md last refreshed Ndays ago — run `.venv/bin/python scripts/sync-exchange.py` (or expected automation has stopped).

If all sync files are fresh, the section reports "Sync data: fresh (all <48h)."

### 5.1 Terminal Entry Points

The operator asks "how do I see X from here". Answer with a command he can type.
Read `references/terminal-entry-points.md` first. It carries fifteen rows, each
run when it was added, each naming what the command leaves out, and the three actions
no command reaches. Do not print the table unprompted, and never run a row here.

### 6. Available Skills

1. Suggest the 2-3 most contextually relevant skills for today, drawing on the pipeline pulse and active threads loaded earlier.
2. For a state-aware next-step recommendation mid-session, point the CEO at `/next`. It reads what just happened and names the logical next command.

### 7. Ready

Confirm ready to execute. Ask: "What are we working on today?"
