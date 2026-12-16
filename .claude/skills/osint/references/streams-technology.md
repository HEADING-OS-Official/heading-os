# OSINT Research Streams - MODE: TECHNOLOGY

Consumed by: `.claude/skills/osint/SKILL.md` Phase 1 when target mode resolves to `technology`.

Last Updated: 2026-12-07

**Use resolved plan from Phase 0.5** - substitute `canonical.name`, `canonical.aliases`, `canonical.category`, `vendors[].name`, `vendors[].github_org`, and `communities[].identifier` into the queries below where `[technology]` appears. If a field is unresolved, fall back to the literal target string.

7 streams. Execute in parallel. Write the search queries for each stream yourself, from its name and the resolved plan. The lines under a stream are the calls, domain groups and records this workspace adds to it.

**Stream 1 - Product Architecture & Capabilities**
- Perplexity: `.venv/bin/python scripts/perplexity-research.py "[technology] architecture capabilities technical analysis"`

**Stream 2 - Patent & IP Landscape**

**Stream 3 - Technical Community Signals**

**Stream 4 - Hiring & Talent Signals**
- Analyze job postings for architecture and technology stack clues

**Stream 5 - Standards & Protocols**

**Stream 6 - Comparison & Alternatives**

**Stream 7 - Market Adoption**
- WebSearch with the sector domain group in `search-domains` that matches the company's own category (`business-info`): "[technology] deployment adoption customer use case"
