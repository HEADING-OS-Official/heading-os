# Investor Pitch

Consumed by: `.claude/skills/pitch/SKILL.md`, mode `investor`.

Last Updated: 2026-12-07

Produce full investor pitch deck content — narrative, slide structure, and speaker notes.

## Variables

investor_type: strategic | venture | sovereign_fund | angel | corporate_vc

round_context: [What stage, what amount, what use of funds]

audience: [Specific investor or investor type — any known context]
format: deck_outline | full_content | speaker_notes_only — default: full_content

---

## Phase 0: Company context

Run Phase 0 of `SKILL.md` first. It reads the company records and this mode's frame.

Also read:
- `growth-playbook` — valuation mechanics + growth model (CRITICAL for investor narrative), if present
- `market-intelligence` — Market size, growth, competitive shifts, if present
- `geopolitical-landscape` — Regional and regulatory opportunity, if present
- `datastore-index` — If the document contains specific facts or numbers, validate against source documents

A pitch is only as good as its facts. With no `business-info` and no `current-data`, deliver the structure with every fact as a bracketed placeholder. Say at the top which records are missing.

---

## Phase 1: The Investment Narrative (Story First)

The best pitches tell a story that makes the investment feel inevitable. Draft the core narrative arc from the records:

**[Problem]** → **[Structural Moment]** → **[Why Us / Why Now]** → **[Proof]** → **[Scale Path]** → **[The Ask]**

- **Problem:** the pain the company's buyers live with, as `business-info` and `strategy` describe it, in one or two sharp sentences.
- **Structural Moment:** the shift that opens the window now (a market exit, a regulation, a technology change), from `strategy` and `market-intelligence`. [$X]B addressable across [N] markets.
- **Why Us / Why Now:** the company's differentiation, in its own words from `business-info`. Why no one else can take this window.
- **Proof:** [Lead deployment or customer] live [date]. [Second] in progress. [Alliances]. [Team size].
- **Scale Path:** [Region or segment sequence]. Land-and-expand through [entry product] → full platform. [Channel model]. [$X]M ARR → [$Y]B valuation at [Z]x.
- **The Ask:** [Amount] for [use of funds] to execute [specific milestones].

---

## Phase 2: Slide-by-Slide Structure

For each slide provide: slide title, key message (one sentence), content bullets (3-5), and speaker note.

1. **Cover** — Company name, tagline, presenter
2. **The Problem** — the buyers' pain, made concrete
3. **The Structural Moment** — why the window opens now
4. **Market Opportunity** — market size, growth and the fastest region. Read them from `$(.venv/bin/python scripts/data-path.py path skill-data skill=investor-pitch)` or `market-intelligence`. When neither holds them, say so plainly and stop that part. Leave the figure out or as a placeholder; never invent a number.
5. **Our Solution** — the product and its promise, from `business-info`
6. **Product** — modules, use cases and architecture, from `business-info`
7. **Traction** — deployments, customers and alliances, from `current-data`
8. **Go-to-Market** — the region or segment sequence of `strategy`; the channel model
9. **Competitive Landscape** — the alternatives `strategy` and `market-intelligence` name
10. **Our Position** — the one place only this company holds
11. **Business Model** — [pricing unit] license or subscription, recurring support, ARR path
12. **The Milestones** — Year 1 to Year 3, each as [$X]M ARR / [$Y]M
13. **The Team** — principals and tenure, from `business-info` or `people`
14. **The Ask** — amount, use of funds, the milestone it buys
15. **Why Now, Why Us** — the close

---

## Phase 2.5: Structural pass (optional)

For a long deliverable, you may run the `/editorial-review` structural checklist over the assembled narrative before you finalize it. It verifies the investor-narrative arc, claim-to-evidence linkage, and that the ask is set up rather than sprung. Reference: `reference/editorial-review.md`. The prose-level voice pass (`humanization.md`) runs as usual after. Skip when the draft is short or already tight.

---

## Phase 3: Data Appendix

Prepare supporting data slides:
- Full market breakdown (global, regional, by segment)
- Detailed competitive matrix
- Financial model assumptions
- Technology architecture (for technically sophisticated investors)

---

**Output:** Full pitch deck content, with any missing company record named at the top. The operator reviews, adapts tone for the specific investor, and presents.

## Voice Rules

- Story first, numbers precise (per `voss.md`: $347,850, not $350,000). Product names styled exactly as `business-info` writes them.

## NEVER
- Invent a figure, a customer, a deployment or a team member
- Present a placeholder as a fact
