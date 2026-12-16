# Keynote Deck

Consumed by: `.claude/skills/pitch/SKILL.md`, mode `keynote`.

Last Updated: 2026-12-07

Produce a presentation deck for an event, VIP meeting, or government engagement.

## Variables

event: [Event name — industry conference, regional expo, security summit, government meeting, investor presentation, etc.]

audience: [Who is in the room — executives, government officials, investors, technical decision-makers]

topic: [Core message or presentation theme]

duration: [Presentation length in minutes — this determines slide count]

context: [Any specific context, asks, or goals for this presentation]

---

## Phase 0: Company context

Run Phase 0 of `SKILL.md` first. It reads the company records and this mode's frame.

Also read:
- `market-intelligence` — Market data for relevant sections, if present
- `geopolitical-landscape` — Regional context for the audience, if present
- `datastore-index` — If the document contains specific facts or numbers, validate against source documents

**Slide count guideline:** 1 minute per slide for technical/detailed content; 2 minutes per slide for storytelling/high-level. Calculate accordingly.

---

## Phase 1: Opening Hook (2-3 slides)

Three beats: a single powerful statement, statistic or story opening; the tension, why this audience should care; the promise of what they will leave knowing.

**Voice note:** open with a story or a counterintuitive observation, as `voice-guide` describes the operator's style — never "Today I'm going to talk to you about..."

---

## Phase 2: The Problem (2-3 slides)

Frame the problem in terms this specific audience experiences, using the buyer pains `business-info` and `strategy` record:
- For operators and enterprises: the operational and regulatory pain the product removes
- For government: control, dependency and compliance risk
- For investors: market opening, timing, structural opportunity

---

## Phase 3: The Solution (3-4 slides)

Tell the company's platform narrative from `business-info` as a capability story, not a product tour: its one-line promise, what changes for the audience, and the architectural principle that sets it apart.

---

## Phase 4: Proof (2-3 slides)

Pull the current proof points at runtime from `current-data` (deployments, alliances, partner-network and team figures) rather than hardcoding them — those numbers drift. Typical shape:
- Lead production deployment(s) and their status
- Commercial deployments in progress
- Strategic alliances
- Partner network breadth (named partners + reseller count)
- The team: headcount and hiring rigor

With no `current-data`, leave each proof slide as a bracketed placeholder and say so.

---

## Phase 5: The Future (1-2 slides)

The expansion sequence `strategy` sets, the category the company is building, and the world when its promise is the standard.

---

## Phase 6: Close + Call to Action (1-2 slides)

The one thing the audience should do or think after leaving, a clear and specific ask or invitation, and the presenter's contact or next step.

---

## Deliverables

For each slide provide:
- **Slide title**
- **Key message** (one sentence — what the audience should take from this slide)
- **Content** (bullets, data points, visual suggestion)
- **Speaker notes** (what the presenter says — written in the operator's voice, not formal notes)

**Output:** Complete presentation script and slide structure, with any missing company record named at the top. The operator reviews, refines, and presents.

## Voice Rules

- The operator's voice from `voice-guide`. Product names styled exactly as `business-info` writes them.

## NEVER
- Invent a deployment, a partner, a customer or a figure
- Present a placeholder as a fact
