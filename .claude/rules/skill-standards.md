---
paths:
  - ".claude/skills/**"
---

# Skill Standards

Last Updated: 2026-12-07
Last Verified: 2026-12-07

Path-scoped rule: it loads when a session touches a file under `.claude/skills/`. Split out of `.claude/rules/development-standards.md` on 2026-12-07 (HOS-521), text unchanged; the evidence standard, the debugging discipline and the script standards stay there and apply to skills too.

MEASURED 2026-12-07 over the session transcripts of the last 30 days: 179 sessions touched a path that loads the development standards and 26 of them touched a skill file, so this text was carried by 153 sessions that had no use for it.

## What every skill must have

Every skill in `.claude/skills/{name}/SKILL.md` must have:

**Frontmatter (YAML between `---` markers):**

Top-level fields (per Anthropic's SKILL.md spec):
- `name` -- kebab-case identifier (required)
- `description` -- what the skill does and when to use it, the key use case first, in the words a user would naturally say, and when not to use it (required). Keep it short: Claude Code loads every listed description into each session. For a skill with `disable-model-invocation: true` write one sentence and "Typed command only", because that description never reaches the model.
- `argument-hint` -- expected input format, e.g., `"[target]"` (recommended)
- `allowed-tools` -- explicit tool list, e.g., `"WebSearch, WebFetch, Read, Bash(.venv/bin/python:*)"` (recommended). Grant the interpreter the body actually runs, and run scripts as `.venv/bin/python scripts/<name>.py`, never a bare `python` or `python3` (operator decision 2026-10-16, engine audit F-1.27)
- `context: fork` -- if the skill needs isolated context (recommended for complex skills)
- `metadata.author` -- `Misha Hanin` (required)
- `metadata.email` -- `misha.hanin@headingos.com` (required)
- `metadata.version` -- semantic version, e.g., `"1.0"` (required)

Invocation control flags (optional, harness-enforced — verified against current Claude Code SKILL.md spec, 2026-05-17):

- `disable-model-invocation: true` -- the model cannot trigger the skill from natural language or as a tool. Only an explicit user-typed slash command fires it. Use for any skill whose description already says "EXPLICIT INVOCATION ONLY" or "NEVER auto-trigger", and for high-blast-radius actions where accidental routing is unacceptable. Adopters include `/prime`, `/osint-advanced`, `/workspace-deep-audit`, `/devil`, `/burst`, `/modem-tune`, `/clear-handover`, and others; for the live set, run `grep -rl "disable-model-invocation: true" .claude/skills/`.
- `user-invocable: false` -- inverse of the above. Hides the skill from the `/` menu so the CEO never invokes it directly, while leaving the model free to trigger it contextually. Use for background-context or internal-only skills that other skills depend on but should not appear as user-facing commands. No current adopters in this workspace.

Both flags are top-level frontmatter fields (siblings of `name`, `description`, `allowed-tools`). They are harness-enforced and supersede any prose policy ("NEVER auto-trigger") written into `description`.

The `x-heading-orchestration:` block (`parallel_safe`, `shared_state`, `triggers`) is retired, operator decision 2026-10-16 (engine audit F-1.29, question 43): its only consumer, the parallel orchestrator rule, was removed on 2026-09-28, so no skill carries it and `scripts/skill-metadata-check.py` no longer requires it.

The `x-` prefix signals "workspace extension, not part of Anthropic's standard SKILL.md spec." Anthropic's tooling ignores unknown frontmatter fields today; the namespaced block keeps that contract intact even if a future release tightens validation. New skills use the `x-heading-*` namespace; as of v0.5.0 the parser (`scripts/skill-metadata-check.py`) accepts only `x-heading-*`; the legacy company-prefixed key was removed.

Example shape:

```yaml
---
name: example-skill
description: What it does, when to use it, when not to. Short.
allowed-tools: "Read, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.0"
x-heading-routing:
  category: Operations
  triggers: ["example phrase", "another trigger"]
  exclusions: ["<signal> -> /<other-skill>"]   # or ["N/A"]
  router: auto                                  # or manual (NEVER auto-trigger skills)
  # label: "/name [args]"                       # only when the Skill cell is not the plain /name
x-heading-capability:
  what: >
    Plain one-to-two-sentence statement of what the skill produces or does.
  how: >
    How to invoke it (slash command + argument-hint) and the typical flow or
    where output lands.
  when: >
    When to use it, and when NOT to (name the alternative skill).
---
```

Capability self-explanation (under `x-heading-capability:` namespaced block, recommended):
- `what` / `how` / `when` -- plain-language folded scalars describing the skill in the operator's own terms. **Nothing renders these fields today** (their dashboard page left with HOS-7, 2026-09-21). Keep writing them anyway, 1-2 sentences each, ASCII-only, grounded in the skill's real behaviour and router exclusions: they are the only place a skill states what it does in prose a person reads rather than in trigger vocabulary a router matches. Whether a terminal surface should render them again is open and unresolved.

Router registry (under `x-heading-routing:` namespaced block, required for every routable skill; F-5.1):
- `category` -- one of `Intel | Communication | Content | CRM | Design | Strategy | Operations`; which registry table the skill's row lands in.
- `triggers` -- list of the router-cell trigger phrases (the Triggers column). 
- `exclusions` -- list of the router-cell disambiguation rules (the Exclusions column), e.g. `["\"world intel\"/\"global\" -> /ceo-intel"]`, or `["N/A"]`.
- `router` -- `auto` (routable from natural language) or `manual` (NEVER auto-trigger / `disable-model-invocation` skills).
- `label` -- OPTIONAL; only when the Skill-column cell is not the plain `/name` (e.g. an arg-hint like `/scrutinize [target] ...`).

**The skill router is GENERATED from these blocks** by `scripts/generate-skill-router.py`, in a two-layer split (F-5.2): a compact always-on policy with a generated collision map for the overlap clusters in `.claude/rules/skill-router.md`, and the full per-category table (Skill | Triggers | Exclusions) in each `reference/skill-router/<category>.md`. Never hand-edit either layer: edit the skill's `x-heading-routing` frontmatter, then run `python scripts/generate-skill-router.py`. CI and pre-commit run `--check` (regen -> diff across BOTH layers), which fails on any content drift, a missing/orphan category file, or a skill missing its block (the last fails with the file path and a paste-ready fix-it snippet). `--flat` prints the legacy flat monolith to stdout for debugging. The one-shot migration that first populated these blocks was removed on 2026-09-28 (commit `f5d8a9b4`, HOS-166) and archived in the data repository in `2026-09-28-decision-map-removals.zip`, under the registry name `system-code`, in `archive/`.

**Body:**
- Size budget (F-5.3): each `SKILL.md` is capped at **500 lines AND 18432 bytes (18 KB)** hard, with a **16384-byte (16 KB) warn** threshold; use the `references/` subdirectory for overflow. `scripts/skill-metadata-check.py` enforces the budget in CI (flagless) and pre-commit (`skill-size-budget` hook) - a HARD violation exits 1 unconditionally; a WARN prints but does not block.
- Phased execution (Phase 0: context loading, Phase 1: execution, Phase 2: synthesis, Phase 3: output)
- Reference files must include: H1 title, "Consumed by" pointer, "Last Updated" date
- Voice rules section matching workspace standards (no em-dash and no `--` as punctuation, product names, required terms)
- NEVER section listing explicit prohibitions

**Skill artifacts:**
- `triggers.json` (**mandatory for routing-sensitive skills**, recommended for all) -- a JSON array of `{ "query": "...", "should_trigger": true|false }` cases, 6-10 positives and 6-10 negatives, with negatives drawn from the skill's documented router exclusions. Regression-tested by `scripts/skill-trigger-test.py` (LLM-judge, advisory). When a skill's triggers or exclusions change, update its `triggers.json` and re-run the harness. Classified the same as the skill. A skill is *routing-sensitive* when it shares trigger vocabulary with another skill or carries a non-trivial exclusions list in `.claude/rules/skill-router.md` -- the surface where a new skill can silently hijack an existing skill's queries. **Growth policy:** any new or re-scoped routing-sensitive skill ships with `triggers.json` in the same change; run `skill-trigger-test.py --changed --strict --threshold 0.85` by hand before shipping (tests only changed skills; surfaces regressions). Nothing runs it as a gate. Tracked, not yet enforced: quarterly consolidation of thin single-use skills into subcommand families (the `/crm`, `/marp` model), and a deterministic keyword pre-classifier feeding the model router if routing precision degrades.
  - **Coverage is now mechanically gated (F-6.1).** `scripts/skill-metadata-check.py` classifies every skill's corpus and exits 1 (UNCONDITIONALLY, so the flagless CI "Skill metadata contract" step and the `skill-size-budget` pre-commit hook both enforce it) when an **auto-routable** skill lacks a valid `triggers.json`. "Auto-routable" means `x-heading-routing.router: auto` AND NOT `disable-model-invocation: true`; a `router: manual` or `disable-model-invocation: true` skill is EXEMPT (it never auto-routes, so a routing corpus is meaningless). A valid corpus is a JSON array of `>= 6` `{query, should_trigger}` cases with `>= 4` positives and `>= 2` hard negatives. Pre-F-6.1 uncovered skills are grandfathered by the committed, only-shrinks `config/triggers-coverage-baseline.json` (regenerated shrink-only via `--write-baseline`: it removes now-covered skills, never adds a newly-shipped one), so a NEW auto-routable skill must ship a corpus. The `skill-creator` plugin is disabled by default in `.claude/settings.json` (operator decision 2026-12-07, HOS-476); to author a skill with it, set `"skill-creator@claude-plugins-official": true` under `enabledPlugins` in the untracked `.claude/settings.local.json` and start a new session. The official `skill-creator` plugin, the one skill-authoring tool here since the engine-local copy was removed on 2026-10-16, scaffolds only `name` and `description`; add every field above and the `triggers.json` corpus yourself, then run `.venv/bin/python scripts/skill-metadata-check.py` before the first commit.

### Post-synthesis brain audit

Any skill that produces a synthesized answer over a source set MUST invoke `/brain-audit` at the end of its synthesis phase and append the returned footer to its output. The audit reports newest-source dates, modality coverage, and source disagreements.

Invocation pattern:

> Invoke `/brain-audit --sources <comma-separated paths> --entity <name>`

If the skill is not entity-scoped (e.g., a multi-section dashboard), omit the entity flag. The audit gracefully degrades to a no-entity footer.

For the live set of composers, ask the tree, never this paragraph: `grep -rl "brain-audit" .claude/skills/ --include=SKILL.md`. A hand-written list here drifted from the tree once already. New synthesis skills MUST adopt the same pattern. A future `scripts/artifact-evaluator.py` check will flag missing composition; until it exists, the grep is the only current answer.
