# OSINT, output versus

Consumed by: `.claude/skills/osint/SKILL.md`, output `versus`.

Last Updated: 2026-12-07

Deep competitive analysis on a specific company or vendor, against the user's own company and product. The mode is `company`. Follow `SKILL.md` with the changes this file names; where the two differ, this file wins.

## Variables

company: [Company name — e.g., "a competing vendor", "a state-aligned vendor", "a regional challenger"]

trigger: [Why this analysis now — deal competition, market move, partnership evaluation, investor question]

depth: quick | deep — default: deep

`quick` runs Phase 1 at the Standard depth of `SKILL.md` § Depth Levels and writes the Quick Analysis. `deep` runs it at the Deep depth and writes the Deep Analysis.

## Phase 0: Company context

Read these records as well as the ones `SKILL.md` Phase 0 names.

This skill frames everything through the user's own company, read at run time and never written into this file. Resolve each name with `read <name>` and read what is there:

- `business-info` - the company, its products and how it writes their names, its sector, partners and customers
- `strategy` - priorities, positioning, target markets and priority regions
- `current-data` - live metrics, deployments and proof points
- `pipeline` - active deals and investor conversations
- `voice-guide` - voice and tone
- `skill-data skill=competitor-intel` - the operator's own frame for this skill, if one exists: company lens, section and callout names, region list, proof points, voice notes. Where it is present, take its frame over; the procedure below stays this skill's.

Take the company name, products, sector, priority regions and position from these records. Use them wherever this file says "the company", "the product" or "Priority Region N". A record can be missing or empty. Then name it in the output and say how to fill it: run `/setup-wizard`, or write the file at the address `.venv/bin/python scripts/data-path.py path <name>` prints. Continue with a neutral frame that claims nothing the records do not hold. Never invent a company, a product, a customer or a figure.

Also read:
- `market-intelligence` — Existing competitive data, if the operator keeps one
- `competitor-dossiers` and `deliverable-documents` — any earlier profile or vendor landscape of this company
- `search-domains` — Domain filtering configuration

`[Our product]` below is the company's product as `business-info` names it. With no `business-info`, the comparison columns stay empty for our side and the brief says so; it never fills them from memory.

## Research

If the request names no competitor, ask one question first: "Which company should I compare us against?" Wait for the answer, then continue.

Run the company streams of `SKILL.md` Phase 1, and add one step to them:

- Use `.venv/bin/python scripts/firecrawl.py crawl "[company website]" --limit 10 --include "/product|/pricing|/solution"` to get full product and pricing pages. Before the first firecrawl call, run the VPN pre-flight gate in `reference/vpn-preflight.md` and wait for an explicit answer.

## Evidence grading

Grade the evidence and keep the case file as `SKILL.md` Phase 1.5 says. The case file is `[competitor-slug].md` under `intel-cases`. Two rules are added:

Surface the grade next to the claim, especially in Product Comparison, Their Weaknesses, and Financial health signals. A competitor weakness graded Hypothesized must not be sold as Confirmed.

## The brief

The brief follows one of the two outlines below, not `references/output-format.md`. Phase 3 of `SKILL.md` applies to it.

## Quick Analysis (1 page)

- Who they are (one paragraph)
- What they offer vs. what [Our product] offers
- Their weakness that matters most for our current situation
- Recommended positioning in 2-3 sentences
- One thing the operator should know right now

---

## Deep Analysis

### Company Profile
- HQ, ownership, revenue, market cap (if public)
- Employee count, leadership
- Recent strategic moves (last 12 months)
- Financial health signals

### Product Comparison

The rows are the capabilities that buyers in the company's sector compare. Take them from `business-info` and `strategy`. Fall back to these rows when the records name none:

| Capability | [Competitor] | [Our product] | Advantage |
|------------|-------------|----------|-----------|
| Architecture | | | |
| Core capability | | | |
| AI/ML capabilities | | | |
| Deployment model | | | |
| Scalability | | | |
| Data control and compliance | | | |
| API/Integration | | | |

### Geographic Overlap
- Where they operate vs. where the company operates or plans to operate (`strategy`)
- Regions where we'll compete directly
- Regions where they can't operate (geopolitical or regulatory barriers)

### Their Strengths (Honest Assessment)
- What they do well
- Where they have advantages we need to respect
- Their installed base / switching cost moat

### Their Weaknesses (Exploitable)
- Technical gaps
- Strategic missteps
- Geopolitical liabilities
- Financial vulnerabilities
- Market positioning gaps

### Win Strategy
- How to position against them in a head-to-head evaluation
- Key messages for each buyer audience that `strategy` names (for example a technical buyer, an executive buyer, an investor)
- Objection handling: what they'll say about us, and our response
- The killer argument (one sentence that ends the comparison)

### Recommended Actions
- Immediate: what to do right now
- Medium-term: how to position over the next 6 months
- What to watch: signals that indicate their next move

## Save and audit

The three paragraphs below replace steps 1 to 4 of `SKILL.md` Phase 4. This output writes one file: it has no research notes file and no HTML report. In step 6, scan the saved brief only.

**Output:** Competitor intelligence brief. Actionable, honest, and specific to the company's current situation. Name any company record Phase 0 found missing.

**Save the brief** as `[competitor-slug]/YYYY-MM-DD_competitor-intel-[quick|deep].md` under `competitor-dossiers`. Resolve the directory with `.venv/bin/python scripts/data-path.py path competitor-dossiers`, create the `[competitor-slug]` folder when it does not exist, and give the operator the full path of the saved file. The brief is internal: it stays in the data repository.

**Post-synthesis audit (required).** Per `.claude/rules/skill-standards.md`, this skill synthesizes over a source set. After writing the brief, run `/brain-audit --sources <the brief + any cited intel/datastore files> --entity "<competitor>"`. Append the returned footer, which carries newest-source dates, modality coverage, and source disagreements.

## Voice

- Honest, direct, specific. Product names styled exactly as `business-info` and the competitor write them.

## NEVER

The last line is stricter than the sharing line of `SKILL.md` § NEVER, and it wins.

- Invent a capability, customer or figure for either side
- Sell a Hypothesized weakness as Confirmed
- Share the brief outside the company: it is internal
