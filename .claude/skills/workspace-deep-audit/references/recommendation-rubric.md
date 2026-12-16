# Recommendation Priority Rubric

Consumed by: `.claude/skills/workspace-deep-audit/SKILL.md` Phase 6.
Last Updated: 2026-12-07

Every gap surfaced in Phases 1-5 must be categorized as P0 / P1 / P2 / P3 using the rules below. Each recommendation needs 4 required fields: priority, effort, impact, acceptance criteria.

---

## Priority Definitions

### P0 — Critical Immediate (this sprint, 1-3 days)

A recommendation is P0 if it meets ALL of:

- **Active risk:** the gap is causing harm right now (production breakage, security exposure, compliance hole) OR will cause harm within 7 days if not fixed
- **High-ROI ratio:** effort ≤3 days AND impact is one of: cost reduction ≥30%, security control restoration, blocker for downstream work
- **No dependencies:** can be shipped in current sprint without waiting on external decisions

### P1 — Quick Wins (1-2 weeks)

A recommendation is P1 if it meets ALL of:

- **Measurable improvement:** delivers an observable workspace property change (test pass rate, eval coverage, compliance %, etc.)
- **Effort ≤2 weeks** including testing
- **Bounded scope:** doesn't require architectural decisions or CEO judgment calls

### P2 — Structural Improvements (quarter)

A recommendation is P2 if it meets ANY of:

- **Architectural change** requiring design decisions
- **Effort >2 weeks** for full implementation
- **Multiple subsystems affected** (rule + skill + script + hook)
- **Workflow change** for the CEO (new gate, new approval step)

### P3 — Strategic Shifts (6+ months)

A recommendation is P3 if it meets ANY of:

- **Pivots positioning**
- **Migrates a load-bearing dependency**
- **Adds commercial / external surface**
- **Long-term technology bet**

Never propose an item the operator excluded: the anti-practices table in `references/best-practices-rubric.md` lists them (MCP server, web UI, commercial offering), and mail stays on Exchange with exchangelib, never Microsoft Graph.

---

## Effort Estimation Bands

Bands: Tiny (<1 hour), Small (1-4 hours), Medium (1-2 days), Large (3-7 days), XL (1-2 weeks), XXL (1-2 months).

---

## Output Format

Each recommendation in the audit output:

```markdown
#### {PriorityCode}.{Index} — {Title}

**Effort:** {band} ({hours/days}).
**Impact:** {concrete impact statement}.

**Acceptance criteria:**

- [ ] {criterion 1}
- [ ] {criterion 2}
- [ ] {criterion 3}
- [ ] {criterion 4-7 as needed}

**Dependencies (if any):** {list other recommendations that must ship first}
**Excludable by CEO:** {yes/no — flag P3 items that the CEO may decide to skip entirely}
```

---

## Sort Order

Within the output's Section 7:

1. **By priority** — P0 first, then P1, P2, P3
2. **By impact within priority** — highest impact first
3. **By effort within impact band** — lowest effort first (high-ROI ordering)

Cap output at **25 total recommendations across all priorities.** Beyond 25, the audit produces a "Carry-forward backlog" subsection listing additional items without full breakdown.

---

## Anti-Patterns to Reject

The audit should NOT produce these as recommendations:

1. **Already-shipped work** — don't recommend something currently in production
2. **CEO-excluded items** — don't re-propose P3.2-P3.5 if CEO has explicitly excluded them
3. **Vague aspirations** — "improve testing" with no specific test cases or threshold
4. **Tooling preferences** — "switch from X to Y" without concrete capability gain
5. **Cosmetic refactors** — renaming files / reorganizing folders for aesthetics
6. **Future-feature bets** — "add support for Claude 5 when released" — wait until needed

If a candidate recommendation fits any anti-pattern, drop it rather than recommend it.
