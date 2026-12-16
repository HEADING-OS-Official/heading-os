<!-- version: 3.4.0 | last-updated: 2026-12-07 -->

# Memory Discipline: Source of Truth, Fetched on Demand

Last Updated: 2026-12-07
Last Verified: 2026-09-04

Always-active rule. The workspace's files are its memory; the context window is only a cache of pointers into it.

**A pointer is not a fact.** A `MEMORY.md` index hook, a recalled snippet, a skill's cached summary, a `CLAUDE.md` bullet: each is an ENTRY POINT to a record. Pointers lag their file and the file can lag the primary source, so acting on the stale layer gives an answer that is confident and wrong.

## Fidelity: open the record before acting

Before any CONSEQUENTIAL action, open and read the authoritative record, not the pointer that surfaced it. Consequential means the action touches a commitment, promise or agreement (what was owed, to whom, by when); a decision or its rationale; a fact, number, price, quantity or measurement; a deadline, date-as-state or schedule; a relationship, or a person's stated position; the live state of an ongoing matter (a negotiation, deal, plan, task).

Freshness order when layers disagree: **primary source > full record file > index hook / recalled snippet.** When a pointer contradicts its record, flag the drift; never paper over it. When a task touches a domain you hold records for, FETCH them first, and answer a consequential question from the record, never from the hook alone. Trivial, no-stakes conversation is exempt: the trigger is consequence, not volume, never "re-read everything every turn".

**Where memory lives.** Hindsight is the main memory: facts, decisions, conversation history, synthesized knowledge. Rules of conduct stay resident files loaded every session; work documents stay files in git, which Hindsight mirrors and searches; engine code stays with the code graph.

**Ask Hindsight first, for records**, before the directory: in a session through the `hindsight-main` MCP server's query tools (`recall`, `reflect`, `list_documents`, `get_document`) or the plugin's `hindsight_search_knowledge_pages`; from a terminal, `hindsight memory recall main "<what you are after>"`. Engine code is the code graph's (`codegraph_explore`), never Hindsight's. The local memory index stays beside it: `scripts/memory-index.py`, `/recall` and the per-prompt pointers are unchanged.

A Hindsight hit is still a POINTER: open the document a recalled fact names before acting on it. `check_hindsight_first` in `.claude/hooks/_dispatch.py` refuses the session's first lookup aimed at the records until one Hindsight query has been ATTEMPTED; an attempt that errors unlocks, so nothing can wedge, and a machine with no Hindsight key file gets no wall. A write tool (`retain`, `create_*`, `delete_*`) never unlocks it.

**When Hindsight does not answer, answer from its snapshot, and say so.** The per-prompt hook falls back by itself; in a session or a terminal:

    python3 scripts/hindsight-snapshot.py query "<what you are after>"
    python3 scripts/hindsight-snapshot.py lookup "<what you are after>"   # Hindsight first, then the snapshot

Mark every answer from it "from snapshot of <date>": nothing newer is in it, and a gap there is not a gap in memory. Documents mirrored from files are not in it, because the files are.

**A memory to keep is a FILE in `auto-memory/`** (registry name `auto-memory`), its frontmatter `written_by` naming who typed it, `operator` or `helm`; the file sync mirrors it into Hindsight, so the file is the record. Only a memory with no file behind it uses `scripts/hindsight-remember.py`; its command line and contract, what the daily snapshot copies and how sessions are retained are in `reference/memory-discipline-detail.md` § Hindsight: the snapshot, the write half and the remember command.

**Offer to remember**: end an answer that settles something a later session will need with one line, "Remember: <the memory in one sentence>?".

## Economy: conduct stays resident, Hindsight holds everything else

The rules of conduct are the files in `.claude/rules`, loaded every session. Add rules there, never into `MEMORY.md`, and never deliver them through a hook. Auto-memory is never pruned; deletion happens only on an explicit instruction from the operator. Before editing the instruction chain or `MEMORY.md`, read § Economy of `reference/memory-discipline-detail.md` (the orphan rule, the weekly gate, the index's two budgets, what consolidation means); `/memory-hygiene` and `/dream` open it as a matter of course.
