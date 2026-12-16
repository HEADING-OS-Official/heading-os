---
name: voss
description: "Negotiation and conversation coaching on Christopher Voss's FBI method: a situation playbook with an accusation audit, calibrated questions, labels and a scenario map. Use when the user says \"voss\", \"negotiate\", \"prepare for negotiation\", \"tactical empathy\", \"how do I handle this conversation\", \"difficult conversation prep\", \"accusation audit\", \"prepare me for this call\", \"negotiation playbook\", or asks for help with a sensitive or high-stakes conversation."
argument-hint: "[counterpart] [situation]"
allowed-tools: "Read, Write, Edit, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.1"
x-heading-capability:
  what: >
    Produces a situation-specific tactical playbook for a high-stakes
    conversation using Voss's FBI method - counterpart profile, accusation
    audit, calibrated questions, labeling scripts, scenario maps, Ackerman plan.
  how: >
    Run /voss [counterpart] [situation]. Loads people, pipeline, and any CRM
    file, then saves the playbook under negotiations.
  when: >
    Use to prepare for a negotiation, difficult talk, or sensitive call. Note
    the Voss principles also run always-on across all outbound comms via the
    voss rule; this skill is the deep per-conversation prep.
x-heading-routing:
  category: Strategy
  triggers:
    - negotiation prep
    - tactical empathy
    - accusation audit
    - difficult conversation
    - negotiation playbook
  exclusions:
    - N/A
  router: auto
---

**Data addresses.** A name in backticks is a logical name, never a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` before the file operation.

# Voss Tactical Coaching Engine

Prepare a situation-specific tactical playbook for any important conversation, using Christopher Voss's FBI negotiation methodology.

## Variables

counterpart: [Who - name, title, company, role in this conversation]

situation: [What the conversation is about]

goal: [What you want to achieve - primary and secondary outcomes]

tension: [What makes this difficult or high-stakes - optional but valuable]

---

## Instructions

Before building the playbook, read:
- `reference/voss-negotiation.md` - Full Voss methodology reference
- `voice-guide` - Ensure playbook language matches the operator's authentic voice
- `people` - Check if counterpart is listed; load relationship history
- `pipeline` - Check if this relates to an active deal or partnership
- `business-info` - Company positioning relevant to this conversation

If the counterpart has a CRM file in `crm-contacts`, read it for interaction history, communication preferences, and notes.

If a meeting-prep output exists for this counterpart, read it for additional context.

---

## Phase 1: Intelligence & Profiling

- **Counterpart profile:** who they are and what drives them, and their likely negotiator type (Analyst, Accommodator or Assertive). Add their probable emotional state, their constraints and what "success" looks like from their side.
- **Power dynamics:** who needs whom more, and the positive, negative and normative leverage available.

---

## Phase 2: Accusation Audit

List every negative thing the counterpart might think or feel about the operator, the company, or this situation. Be brutally honest. Craft a preemptive label for each item. Order from most to least severe, and address the worst first.

---

## Phase 3: Calibrated Questions

Generate 8-12 situation-specific questions, all in "How" or "What" format:

- **Opening** (discover their world): 3-4 questions on their situation, needs and constraints
- **Mid-conversation** (guide toward your outcome): 3-4 questions that make your solution their idea
- **Closing** (advance to next step): 2-3 questions that secure commitment without forcing "yes"
- **Fallback** (when the conversation derails): 2 questions to reset

---

## Phase 4: Tactical Playbook

- **Opening Strategy:** the starting voice tone (FM DJ / Positive / Assertive), the first words, and the accusation-audit items for the first 2 minutes.
- **Mirroring Map:** phrases the counterpart is likely to use, which ones to mirror, and when to go silent after a mirror.
- **Labeling Scripts:** 5-7 pre-built labels for probable emotions.
- **"That's Right" Pathway:** the summary, paraphrase and label that get them to "That's right" in this conversation.
- **Black Swan Hypotheses:** 2-3 hidden factors, each with a question to surface it and a signal that would confirm it.
- **Ackerman Plan** (if price/terms involved): target number, opening offer at 65% of target, three raises to 85%, 95% and 100%. End on a precise non-round number with a non-monetary item.

---

## Phase 5: Scenario Mapping

- **Best Case:** the flow when it goes well, and how to secure commitment with "How" questions when they agree.
- **They Push Back:** the two most likely objections, each with a calibrated-question response. Plan the "How am I supposed to do that?" deployment.
- **They Go Silent** and **They Get Aggressive:** the two scripts of the reference, fitted to this counterpart.
- **Walk-Away:** the criteria for when to stop, and a graceful exit that keeps the door open.

---

## Output

Produce the tactical playbook in this exact structure. Write it in a tone the operator can quickly scan and internalize - direct, practical, no filler.

**Save to:** `YYYY-MM-DD-{counterpart-name-slug}.md` under `negotiations` (resolve with `.venv/bin/python scripts/data-path.py path negotiations`)

After creating the playbook:
1. Check if a CRM file exists for the counterpart in `crm-contacts`
2. If yes: add a Note entry logging that a Voss tactical playbook was prepared, with date and context
3. If no: suggest creating one if the counterpart is significant

---

## NEVER
- Generic advice that could apply to anyone - every element must be specific to this counterpart and situation
- Corporate negotiation jargon - use Voss's language naturally
- Passive suggestions - this is a tactical playbook, not a theory lecture
- Round numbers in any pricing or terms recommendations
- "Win-win" framing - find what each side actually needs instead
