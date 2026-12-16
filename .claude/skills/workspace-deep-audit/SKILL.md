---
name: workspace-deep-audit
description: "Deep audit of the entire workspace as an 8-section report in markdown and branded HTML, with --vs for a delta against an earlier audit, --mode=quick and --focus. Typed command only."
disable-model-invocation: true
argument-hint: "[--mode={full|quick|focus}] [--focus={skills|rules|deps|security|architecture|observability}] [--vs=<previous_audit_path>]"
allowed-tools: "Read, Write, Edit, Glob, Grep, Bash(.venv/bin/python:*), Bash(git:*), Bash(wc:*), Bash(du:*), Bash(pre-commit:*), Agent, WebSearch, WebFetch"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.1"
x-heading-capability:
  what: >
    The heaviest workspace skill - a comprehensive 8-section deep audit (executive
    summary, inventory matrix, architectural findings, Context7 dependency
    validation, a 34-point best-practices gap score, competitive mapping, and
    prioritized recommendations), rendered as MD plus branded HTML and logged to
    an audit thread.
  how: >
    Explicit invocation only - type /workspace-deep-audit. Read-only against the
    workspace; writes under the registry name `workspace-deep-audit`. Use --mode=quick or
    --mode=focus to narrow scope, and --vs=<prev_audit> for a before/after delta.
  when: >
    Use at a major milestone or when checking ecosystem drift. For a single-skill
    check run scripts/artifact-evaluator.py; to apply fixes use /scrutinize; for
    overdue manual actions use /radar.
x-heading-routing:
  category: Operations
  triggers:
    - 'NEVER auto-trigger. Explicit `/workspace-deep-audit` or "deep audit"/"run a full audit"/"audit the entire workspace"/"do the same deep audit" only. Produces v1/v2-equivalent 8-section comprehensive workspace audit. Flags: `--mode={full\|quick\|focus}`'
    - '`--focus={skills\|rules\|deps\|security\|architecture\|observability}`'
    - '`--vs=<prev_audit>`'
  exclusions:
    - All general "audit" requests without explicit invocation -> /scrutinize
    - single-skill check -> scripts/artifact-evaluator.py
    - specific fix scrutiny -> /scrutinize
  router: manual
---

# Workspace Deep Audit

CEO-only manual gate. Produces the comprehensive 8-section workspace audit on demand, with evidence-backed claims. Never auto-triggers.

**This skill is read-only against the workspace.** It produces output files under the `workspace-deep-audit` registry name and logs to `threads-business` but never modifies any workspace infrastructure (rules, skills, scripts, configs, datastore). Fix-application belongs to `/scrutinize`, not here.

## Arguments

| Arg | Default | Purpose |
|---|---|---|
| `--mode=full` | full | 8-section deep audit (45-90 min run, 5,000-8,000 words) |
| `--mode=quick` | — | 6-section audit, skips competitive + best-practices analysis (~20 min, 2,500 words) |
| `--mode=focus` | — | requires `--focus={subsystem}`; produces single-subsystem deep dive |
| `--focus={subsystem}` | — | `skills` / `rules` / `deps` / `security` / `architecture` / `observability` |
| `--vs=<path>` | — | Delta mode — compare current state against the previous audit at `<path>`; output explicit before/after tables |

## Phase 0 — Scope & Baseline

Parse args. Resolve mode. If `--vs` is set, load the previous audit file and extract its inventory tables for delta comparison. State the scope explicitly to the user:

> Running workspace deep audit. Mode: {mode}. Focus: {focus or "all subsystems"}. Delta vs: {prev_audit or "no baseline"}. Expected runtime: {est_minutes} minutes. Output path: {the resolved `workspace-deep-audit` directory}/{YYYY-MM-DD}_audit_workspace-deep-overview-{version}.md

Confirm before proceeding only if `--mode=full` (the heaviest path). For `--mode=quick` and `--mode=focus`, proceed immediately.

## Phase 1 — Parallel Inventory (up to 7 agents)

Dispatch parallel inventory agents per `references/inventory-streams.md`. Each agent is read-only, returns inline JSON-shaped summary, writes nothing. Concurrency cap: 5 per wave — if all 7 streams needed, batch as 5 + 2. Dispatch each wave in one message. When a result has not arrived, say which streams are outstanding and continue when each arrives. Dispatch the second wave after the first wave's results are in.

The seven streams: skills, rules, hooks, scripts, dependencies with Context7 validation, the knowledge and data stores, and security posture.

## Phase 2 — Architectural Analysis

Read directly (not via agents — needs synthesis judgment):

- `CLAUDE.md` and all `.claude/rules/*.md`
- `.claude/hooks/_dispatch.py` and any check function the audit needs to surface
- `scripts/utils/workspace.py` (identity oracle)
- `scripts/utils/observability.py` (observability layer)
- 3-5 sample SKILL.md files representing different categories
- `config/routing-map.yaml` (propagation contract)

Produce:

- Updated layer map (rules → skills → scripts → filesystem → hooks)
- Coupling/cohesion verdict
- Skill orchestration maturity verdict
- Multi-user architecture verdict (if applicable)
- Hook topology verdict
- Three biggest architectural risks with severity

## Phase 3 — Context7 Validation

For every line in `requirements.txt`, run a Context7 lookup. Categorize as CRITICAL (outdated 10+ minors or with security implications), HIGH (1+ major behind), MEDIUM (routine bump), or CURRENT.

Pattern: run `.venv/bin/python scripts/context7.py "<package>" --list`. It prints the matching libraries and up to five versions that Context7 holds for each. Report a package with no version in that output as UNVALIDATED. Cache results within the audit session — same package referenced multiple places only fetched once.

Produce: 4-section validation table (CRITICAL, HIGH, MEDIUM, NEW dependencies).

## Phase 4 — Best Practices Gap Analysis (skip on `--mode=quick`)

Score the workspace against the 34-point 2026 best-practices rubric in `references/best-practices-rubric.md`, which holds the six categories.

Each point gets LEAD / MATCH / GAP / N/A. Compute total LEAD%, MATCH%, GAP%, N/A%. If `--vs` is set, also produce the v(prev)→v(current) delta column.

**Refresh the rubric** if `references/best-practices-rubric.md` is older than 90 days by checking its `Last Updated` field. If stale, run a one-shot WebSearch sweep against the canonical Anthropic, OWASP, and observability blog sources listed in the rubric. Surface any new best practices, propose rubric additions inline, and proceed with the current rubric.

## Phase 5 — Competitive Mapping (skip on `--mode=quick`)

Cross-reference workspace against the 14-platform competitive baseline in `competitive-baseline.md`, in the data repository at `$(.venv/bin/python scripts/data-path.py path skill-survey-references skill=workspace-deep-audit)/competitive-baseline.md`. A public clone does not have it: say so and skip this phase. Identify:

- Unique strengths (what no public competitor does)
- Category gaps (what every competitor does that workspace lacks)
- Positioning recommendation (best-fit category for current state)
- Anthropic validation signal (does Anthropic's official guidance/cookbook validate the pattern?)

**Refresh the baseline** if that file is older than 90 days. Same refresh discipline as the rubric.

## Phase 6 — Prioritized Recommendations

For every gap surfaced in Phases 1-5, generate a recommendation:

- **Priority:** P0 / P1 / P2 / P3 per `references/recommendation-rubric.md`
- **Effort estimate:** time to ship (hours / days / weeks)
- **Impact:** specific named outcome
- **Acceptance criteria:** 3-7 bullets defining done

Sort by priority within each band, then by impact within priority. Cap output at 25 recommendations — beyond that, the audit produces a "rolling work" backlog instead of an actionable list.

## Phase 7 — Output Rendering

Produce the artifact at `$AUDIT` (resolved below) per `references/output-template.md`. Version naming convention:

- First audit on a given date: `{YYYY-MM-DD}_audit_workspace-deep-overview.md`
- Subsequent same-date audits: append `-v2`, `-v3` etc.
- Post-rollout / delta audits: append `-post-rollout` or `-vs-{baseline-date}`

Resolve the destination by name first. The `data-path-redirect` hook does NOT
cover Bash. A bare relative path in a shell command therefore resolves under the
ENGINE clone. That writes a CEO deliverable into the public repository:

```bash
cd "$(git rev-parse --show-toplevel)"
AUDIT_DIR="$(.venv/bin/python scripts/data-path.py path workspace-deep-audit)"
AUDIT="$AUDIT_DIR/{file}.md"
```

`references/output-template.md` resolves the same name; keep the two in step.

Render to HTML:

```bash
.venv/bin/python scripts/regenerate-docs-html.py "$AUDIT"
```

Sanitize:

```bash
.venv/bin/python scripts/sanitize-text.py "$AUDIT" --scan
```

Verify both `.md` and `.html` files exist before declaring done.

## Phase 8 — Audit Thread Logging

Append a log entry to the active audit thread (or open one if none exists) at `{YYYY-MM-DD}-workspace-deep-audit-*.md` under `threads-business`. Use `/thread` skill semantics. Entry format:

```
### {YYYY-MM-DD} - Deep audit run. Mode: {mode}. Headline: {1-sentence summary}. Total LEAD/GAP: {X}/{Y}. Top P0 items: {3 names}. Output: {path}.
```

## Output Validation Gates (Before Declaring Done)

- [ ] Output `.md` file exists at the declared path
- [ ] Output `.html` file exists alongside it
- [ ] `sanitize-text.py --scan` returns "Clean - no hidden characters found"
- [ ] All inventory counts in the report match shell output (run a spot-check on 3 random metrics)
- [ ] Every recommendation in Phase 6 has all 4 required fields (priority, effort, impact, acceptance criteria)
- [ ] If `--vs` was used, every section that had a baseline now shows explicit v(prev)→v(current) deltas
- [ ] Word count fits the mode envelope: full ≥5,000, quick 2,000-3,500, focus 1,500-3,000
- [ ] Audit thread entry appended

## Voice Rules

- Write the report in the operator's working language; the template is English.

## NEVER

- NEVER modify any workspace file during audit. This is read-only. Fix-application is `/scrutinize`'s job.
- NEVER skip Context7 validation. If Context7 is unreachable, report the gap explicitly and proceed with what can be validated.
- NEVER reuse a cached best-practices rubric older than 90 days without surfacing the staleness in the output.
- NEVER fabricate competitor information. The 14-platform baseline is sourced and version-stamped; if competitor data is needed beyond the baseline, run live WebSearch and cite.
- NEVER write the report while a dispatched agent is outstanding.
- NEVER trigger this skill recursively. If a recommendation surfaces "run a deeper audit on subsystem X," that's a `--mode=focus` invocation by the CEO, not an inline re-entry.

## Failure Modes

| Failure | Detection | Recovery |
|---|---|---|
| Parallel agent timeout | Agent returns blank or error | Re-dispatch single agent serially; if still fails, mark that stream as INCOMPLETE in output |
| Hidden char scan fails | sanitize-text.py reports findings | Auto-fix via sanitize-text.py + re-scan; if persists, surface and stop |
| `--vs` baseline malformed | Cannot extract baseline tables | Report degraded mode (no deltas), proceed with absolute numbers only |

## Confirmation Line

Before declaring the audit complete, present:

> Audit complete. Mode: {mode}. Output: {path} ({word_count} words). HTML: {html_path}. Total best-practice score: {LEAD%} LEAD / {GAP%} GAP. Top P0 items: {list}. Audit thread updated: {thread_path}.

If `--vs` was used, also include:

> Delta vs {baseline_date}: LEAD {prev}% → {current}% ({delta}). GAP {prev}% → {current}% ({delta}). {N} items moved from GAP to LEAD. {M} new items surfaced.
