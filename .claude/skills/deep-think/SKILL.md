---
name: deep-think
description: "Decision-analysis document for a complex choice or strategy under uncertainty: the real problem, tested and untested assumptions, options against evidence, a recommendation and what would change it. Use when the user says \"think through this\", \"break this down\", \"reason through\", \"what are we missing\", \"analyze this carefully\", \"help me think about\" or \"deep think\". Do NOT use for a simple question or for a second opinion from other models (use /council)."
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "2.0"
argument-hint: "[problem]"
allowed-tools: "Read, Bash(.venv/bin/python:*)"
x-heading-capability:
  what: >
    Writes a decision-analysis document for a complex choice: the real problem, assumptions marked tested or untested, the options with their evidence, and a maritime-framed Course recommendation with confidence, key risk and course correction.
  how: >
    Run /deep-think <problem>. Depth is quick/standard/deep. Strategic analyses save under thinking-notes.
  when: >
    Use before generating a deliverable when the quality of the decision matters (feeds /create-plan, /meeting-prep, /proposal). For a simple question just answer it; for a second opinion from other models use /council.
x-heading-routing:
  category: Strategy
  triggers:
    - think through this
    - break this down
    - reason through
    - what are we missing
    - analyze carefully
  exclusions:
    - Simple question -> just answer it
  router: auto
---
# Deep Think

Decision-analysis document. It turns a complex choice into a short record that anyone can challenge. The record holds the real problem, its assumptions, the options, their evidence and a recommendation. The reader can dispute any line, because every assumption is named and every fact is cited.

The document records the analysis, not a transcript of thoughts. Do the reasoning first, then write down its result. Depth of reasoning comes from the session's effort setting, not from this skill.

---

## Variables

- `problem` (required): the question, decision, or problem to analyse
- `depth` (optional): `quick` (two options, no Evidence section, cite inline), `standard` (default), `deep` (three or more options, full research, a pre-mortem on the recommended option)
- `context` (optional): additional context, constraints, or files to reference

---

## When to use

Run it when the user asks for it by name or by a trigger phrase. When a request holds a complex decision and did not ask for this skill, suggest `/deep-think` in one line. Do not run it unasked.

---

## Sections of the document

Write the sections of the output format below, in that order. Every section is required, except that `quick` has no Evidence section.

**Corrected assumptions.** When evidence overturns an assumption, update it in the Assumptions list. Mark it `REVISED` with one line on what changed. Do not hide the change.

---

## Elicitation methods (optional)

After the Problem section, you may pull 2-5 named analysis or critique methods from the shared catalog. Apply each one to the options and record its result under Options or Evidence. This helps when the default sections are not biting on a hard, multi-angle problem. Skip it when the standard sections already do the work.

- `.venv/bin/python scripts/elicit.py categories`: the cheap map of method families
- `.venv/bin/python scripts/elicit.py list --category <c>`: methods in a family (e.g. risk, framing, core)
- `.venv/bin/python scripts/elicit.py show "<Method Name>"`: full gist + output pattern

Pick methods that match the problem. Pre-mortem Analysis and Inversion Analysis suit a risky launch. First Principles Analysis and Reframe the Question suit a framing that feels wrong. Second-Order Thinking suits cascading effects. Name the methods you chose. Catalog reference: `reference/elicitation-methods.md`.

---

## Output format

```markdown
## Deep Think: [Problem Statement]

**Heading:** [1-sentence framing of what we're navigating]
**Sea State:** [External conditions affecting this decision: market, timing, competitive, relational]
**Depth:** Quick / Standard / Deep

### Problem
[The decision restated precisely. What are we actually deciding? What is NOT the question?]

### Assumptions
- [Assumption 1]: TESTED ([source]) / UNTESTED
- [Assumption 2]: REVISED ([what changed and why])

### Options
**Option A: [Label].** [Upside, downside, cost]
**Option B: [Label].** [Upside, downside, cost]

### Evidence
[Facts bearing on each option, each with its file path or source.]

### Recommendation
[The chosen option and why it beats the alternatives.]

### What would change the call
- [Fact or event] would favour [Option X]; it tests [assumption].

---

**Course:** [One-sentence recommendation]
**Confidence:** HIGH / MEDIUM / LOW
**Key risk:** [The single thing most likely to make this wrong]
**If wrong, adjust by:** [Specific course correction: what to do, not "reassess"]
```

---

## Session persistence

**When to save:** Standard and Deep analyses that produce strategic decisions: deal positioning, market entry, investor structuring, partnership terms.

**Where to save:** `YYYY-MM-DD-[topic-slug].md` under `thinking-notes` (`.venv/bin/python scripts/data-path.py path thinking-notes`)

**Format:** Include the full document with a header:
```markdown
# Deep Think: [Problem Statement]
> Date: YYYY-MM-DD
> Depth: Standard / Deep
> Course: [recommendation summary]
> Confidence: HIGH / MEDIUM / LOW
> Outcome: [to be updated when the decision plays out]

[Full document below]
```

**When to skip persistence:** Quick analyses consumed immediately by another skill. Tactical rather than strategic decisions.

---

## Rules

1. **Maritime vocabulary for framing, not for every section.** Heading, Sea State, Course and Course Correction go in the bookends. The sections use plain analytical language.
2. **The Course must be actionable.** Not "consider options" or "evaluate further". Give a specific recommended action with a specific next step.

## Knowledge base

After an analysis with persistence, offer this: "Want me to capture the conclusions? The `/odin log` command records them as an episode in Odin's brain (CEO-only). The `/zk distill` command extracts the strategic insights into the knowledge base."
