# OSINT Research Streams - MODE: PERSON

Consumed by: `.claude/skills/osint/SKILL.md` Phase 1 when target mode resolves to `person`.

Last Updated: 2026-12-07

**Use resolved plan from Phase 0.5** - substitute `canonical.name`, `canonical.aliases`, `canonical.current_org`, `social.x_handle`, `social.github_username`, and `affiliations[].organization` into the queries below where `[person]` appears. If a field is unresolved, fall back to the literal target string.

8 streams. Execute in parallel. Write the search queries for each stream yourself, from its name and the resolved plan. The lines under a stream are the calls, domain groups and records this workspace adds to it.

**Stream 1 - Professional Identity**
- Check `crm-contacts` for existing CRM file

**Stream 2 - Career History & Trajectory**
- Perplexity: `.venv/bin/python scripts/perplexity-research.py "[person] career history professional background companies roles"`

**Stream 3 - Public Presence & Thought Leadership**

**Stream 4 - Board Seats & Advisory Roles**

**Stream 5 - Publications & Academic**

**Stream 6 - Digital Footprint**

**Stream 7 - News & Media Mentions**

**Stream 8 - Network & Relationships**
- Cross-reference against `people` and `pipeline`
