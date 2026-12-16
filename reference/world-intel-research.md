# World intelligence research

Consumed by: `.claude/skills/ceo-intel/SKILL.md` and `.claude/skills/intel-briefing-newsletter/SKILL.md`, § Phase 1: Research (Parallel).
Last Updated: 2026-12-07

The research pass both world-intelligence skills run before they write. "The company" and `[Priority Region N]` are what Phase 0 of the calling skill resolved. Moved here from the two skill bodies on 2026-12-07, in the wording of `/intel-briefing-newsletter`.

Before searching, read `search-domains` for domain filtering configuration and the Stream-to-Topic Mapping table.

Run these searches in parallel to gather live intelligence. For each stream, use `allowed_domains` from the matching topic group(s) and always apply the Blocked Domains list as `blocked_domains`. A group that `search-domains` does not have is skipped for that stream:

1. **Geopolitics & Security** - WebSearch for major world events, conflicts, policy changes
   - `allowed_domains`: Geopolitics & Defense group
2. **Cybersecurity** - WebSearch for cyber incidents, threat actors, vulnerabilities, breaches
   - `allowed_domains`: Cybersecurity + General Tech groups
3. **[Priority Region 1]** - WebSearch for the developments there that touch the company's sector
   - `allowed_domains`: [Priority Region 1] + Geopolitics & Defense groups
4. **[Priority Region 2]** - WebSearch for the priority region and regional developments
   - `allowed_domains`: [Priority Region 2] + Geopolitics & Defense groups
5. **[Priority Region 3]** - WebSearch for sector, infrastructure and investment developments
   - `allowed_domains`: [Priority Region 3] + the group matching the company's sector
6. **Markets & Sector** - WebSearch for capital markets and the company's own industry trends
   - `allowed_domains`: Markets & Finance + the group matching the company's sector
7. **Perplexity Deep Research** - Run with domain filtering:
   ```bash
   .venv/bin/python scripts/perplexity-research.py --domains "reuters.com,bbc.com,ft.com,bleepingcomputer.com,darkreading.com,therecord.media" "current world events [focus area] cybersecurity [company sector] markets [current month] [current year]"
   ```

Also fetch World Monitor for aggregated intelligence:
- https://worldmonitor.app/
- https://tech.worldmonitor.app/
- https://finance.worldmonitor.app/

After WebSearch returns article URLs, batch-scrape top articles via `.venv/bin/python scripts/firecrawl.py batch` for full content instead of relying on search snippets. Before the first firecrawl call, run the VPN pre-flight gate in `reference/vpn-preflight.md` and wait for an explicit answer.
