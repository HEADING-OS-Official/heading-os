# Investor Update

Consumed by: `.claude/skills/pitch/SKILL.md`, mode `update`.

Last Updated: 2026-12-07

Draft a progress update for existing investors — quarterly or milestone-triggered.

## Variables

period: [Q1 2026 / Q2 2026 / Post-Event / Post-Milestone / etc.]

investor: [Investor name or "all investors" — use `people` for context]

highlights: [Key developments to feature]

challenges: [Honest challenges to acknowledge — an update that hides them loses trust]

ask: [Any specific asks or decisions needed from investors — if none, leave blank]

---

## Phase 0: Company context

Run Phase 0 of `SKILL.md` first. It reads the company records and this mode's frame.

Also read:
- `people` — Investor relationship context
- `growth-playbook` — Metrics that matter for valuation story (ARR, NRR, GM, CAC), if present
- 3-5 varied sent emails from `exchange-email-cache`, loaded into `<examples>` per `reference/voice-examples.md`, when that cache exists
- `datastore-index` — If the document contains specific facts or numbers, validate against source documents

With no `current-data`, the metrics table keeps its rows with empty cells, and the draft says at the top that the record is missing. Never fill a cell from memory.

---

## Structure

**Subject: [Company] Update — [Period] | [One-line headline]**

**Opening (1 paragraph):**
The operator's personal note — where the company is, the read of the conditions it operates in. Honest, direct, warm.

**Key Metrics:**
| Metric | This Period | vs. Last Period | Target |
|--------|------------|----------------|--------|
| Revenue / ARR | | | |
| Active deployments or customers | | | |
| Pipeline (qualified) | | | |
| Team size | | | |
| Markets active | | | |

Use the metrics `current-data` and `growth-playbook` track; these rows are the fallback.

**The Milestones:**
What we said we'd do → What we did. No spin. Real numbers.

**What's Working:**
2-3 specific wins with evidence.

**What's Challenging:**
1-2 honest challenges.

**Next 90 Days:**
3 specific commitments with measurable outcomes.

**Ask (if any):**
Specific, direct.

**Closing:**
Brief, confident, forward-leaning.

---

**Output:** A draft investor update for the operator's review, 1-2 pages: honest, metric-driven, in the operator's voice. It is never sent from this skill.

## Voice Rules

- The operator's voice from `voice-guide`. Precise numbers. Product names styled exactly as `business-info` writes them.

## NEVER
- Invent a metric, a milestone or a win
- Send the update: the operator sends it after review
