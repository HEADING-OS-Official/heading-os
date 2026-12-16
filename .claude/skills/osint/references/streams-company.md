# OSINT Research Streams - MODE: COMPANY

Consumed by: `.claude/skills/osint/SKILL.md` Phase 1 when target mode resolves to `company`.

Last Updated: 2026-12-07

**Use resolved plan from Phase 0.5** - substitute `canonical.name`, `canonical.aliases`, `canonical.parent`, `social.x_handle`, `people[].name`, and `competitors[].name` into the queries below where `[company]` appears. If a field is unresolved, fall back to the literal target string.

10 streams. Execute in parallel. Write the search queries for each stream yourself, from its name and the resolved plan. The lines under a stream are the calls, domain groups and records this workspace adds to it.

**Stream 1 - Corporate Identity & Ownership**
- If possibly public: WebSearch with Markets & Finance domains: "[company] SEC filing annual report shareholders"

**Stream 2 - Financial Intelligence**
- WebSearch with Markets & Finance domains: "[company] revenue earnings financial results funding valuation"
- Perplexity: `.venv/bin/python scripts/perplexity-research.py --domains "bloomberg.com,ft.com,reuters.com,wsj.com,cnbc.com,crunchbase.com,pitchbook.com" "[company] financial performance revenue funding valuation"`

**Stream 3 - Technology Stack & Product**

**Stream 4 - Leadership & Key People**
- Cross-reference names against `crm-contacts` and `people`

**Stream 5 - Legal, Regulatory & Compliance**
- If relevant: WebSearch with Geopolitics & Defense domains: "[company] government contract sanctions"

**Stream 6 - Digital Footprint & Technical Indicators**

**Stream 7 - News & Press Intelligence**
- WebSearch with General Tech domains: "[company] news announcement launch"
- WebSearch with the sector domain group in `search-domains` that matches the company's own category (`business-info`): "[company] product launch partnership"

**Stream 8 - Competitive Positioning & Market**
- Perplexity: `.venv/bin/python scripts/perplexity-research.py "[company] competitors market position market share strengths weaknesses"`

**Stream 9 - Partnership Ecosystem**
- Check if company appears in `pipeline` or `people`

**Stream 10 - Market Sentiment & Analyst Coverage**
- If public: WebSearch with Markets & Finance domains: "[company] price target analyst upgrade downgrade"
