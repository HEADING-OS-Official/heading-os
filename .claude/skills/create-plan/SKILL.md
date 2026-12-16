---
name: create-plan
description: Design a structured implementation plan for a non-trivial change before any code is written - objective, scope, critical files, step sequence, success criteria, and risks. Use before significant additions or multi-file work. Trigger when the user says "create plan", "plan for [change]", or "design the approach". Do NOT use to execute an existing plan (use /implement).
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.2"
argument-hint: "[describe what to plan]"
allowed-tools: "Read, Glob, Grep, Bash(.venv/bin/python:*)"
x-heading-capability:
  what: >
    Researches the workspace and produces a thorough implementation plan
    document - Spec Core, current state, proposed changes, step-by-step tasks,
    and success criteria - ready for /implement to execute without ambiguity.
  how: >
    Run /create-plan [describe what to plan]. Writes the plan to
    YYYY-MM-DD-{name}.md under plans; it plans only and never makes the changes.
  when: >
    Use before any significant or structural workspace change. To carry the
    plan out use /implement; to stress-test it before approval use /scrutinize.
x-heading-routing:
  category: Operations
  triggers:
    - create plan
    - plan for [change]
    - design the approach
  exclusions:
    - Execute plan -> /implement
  router: auto
---
# Plan

Create a detailed implementation plan for changes to this workspace.

## Variables

request: $ARGUMENTS (describe what you want to plan — new command, new workflow, structural change, template update, etc.)

---

## Instructions

- **IMPORTANT:** You are creating a PLAN, not implementing changes. Research thoroughly, then output a comprehensive plan document.
- Create the plan in the `plans` directory (resolve with `.venv/bin/python scripts/data-path.py path plans`) with filename: `YYYY-MM-DD-{descriptive-name}.md`
  - Use today's date
  - Replace `{descriptive-name}` with a short, kebab-case name (e.g., "add-guest-research-command", "restructure-outputs", "create-outreach-workflow")

---

## Research Phase

Before writing the plan, investigate:

- The five context homes: `context-position`, `context-reference`, `context-entity`, `context-matter`, `context-measurement` — background on the user and project
- If modifying outputs: explore the output homes (`.venv/bin/python scripts/data-path.py group output-dirs`) and examples

---

## Plan Format

Write the plan using the **exact structure in `references/plan-template.md`**, a fill-in template. Its Spec Core fields are defined in `reference/templates/spec-core.md`.

The two header lines tie the plan to the rest of the chain. A reader then reaches the request, the plan, the issue and the merge commit from any one of them. `Master instruction` is the absolute path `.venv/bin/python scripts/prompt-archive.py latest` prints for this session, the prompt the plan executes. `Issue` is the Lific identifier (`lific search "<the gist>"`). When either does not exist, write `none, <why>` rather than leaving the line out. `Deviations from Plan` reads "none yet" until execution departs from the plan text.

The reference also carries the **wave-grouping rules** for parallel execution, plus a wave example. Those rules cover `### Wave N (parallel)` against `### Wave N`, `####` step headings, global step numbering, and the ban on mixing wave and bare-step formats. Read it before you write the plan. Reproduce the structure verbatim, and replace every `<placeholder>` with specific content.

---

## Quality Standards

- **Verification follows the test policy:** the Validation Checklist names a reproduction run (command and expected output) for each change. A plan adds a test only for failure A or B of Phase 5 in `.claude/rules/development-standards.md`. Every other change ships with a `Fix-Note:` line, and the rule wins over any habit of planning a test step.

---

## Report

After creating the plan:

1. Summarise the plan and list the open questions that need user input.
2. Provide the full absolute path to the plan file: `YYYY-MM-DD-{name}.md` under `plans`
3. Remind user to run `/implement <that absolute path>` to execute
4. Offer a pre-approval scrutiny: `"Plan ready. Run /scrutinize before approval? (recommended for high-stakes or structural plans)"`

---

## Voice

- Every step traces to a Spec Core capability; no speculative scope.

## NEVER

- Never implement changes from this skill — it plans only; execution is `/implement`.
- Never write the plan with an empty Non-Goals or a vague (non-testable) Success Signal.
