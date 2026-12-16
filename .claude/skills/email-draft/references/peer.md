# Email draft, mode peer

Consumed by: `.claude/skills/email-draft/SKILL.md`, mode `peer`.

Last Updated: 2026-12-07

Draft CEO-level correspondence to a partner, peer executive, or key institutional contact. First read the sources that `SKILL.md` § Read before drafting names.

## Variables

to: [CEO/executive name, title, company]

subject_area: [Core subject — e.g., "partnership expansion proposal", "post-MWC follow-up", "strategic alignment meeting"]

objective: [What this communication should achieve]

context: [Background on the relationship and situation]

tone: formal | warm-peer | urgent — default: warm-peer

---

## Instructions

Before drafting, also read:
- In `voice-guide`, the CEO-to-CEO notes as well as the Email section
- `pipeline` — Check if this relates to an active partnership discussion
- `datastore-index` — If the letter contains specific facts or numbers, validate against source documents

Draft a CEO-to-CEO communication that:
- Opens as a peer - not a vendor writing to a client, not a subordinate writing up
- Gets to the point in the opening paragraph
- Is direct about the objective without being transactional
- Demonstrates that the operator understands the other CEO's business and interests
- Proposes a concrete next step or decision point
- Closes with the captain's tone - decisive, warm, forward-looking

**Voss layer:** Apply per `.claude/rules/voss.md`. Skill-specific hooks: accusation audit on sensitive topics, normative leverage (reference their stated values/public commitments), next steps as calibrated questions. Full framework: `reference/voss-negotiation.md`.

**Length:** 150-300 words. CEOs don't read long emails.

After the draft, provide:
- Subject line options (2)
- One flag: anything that requires extra care given the relationship

## NEVER

- NEVER send the letter. This skill drafts only — outbound send is always human-gated (lethal-trifecta control). The CEO sends or approves explicitly.
- NEVER invent shared history or commitments with the counterpart CEO — if the relationship context is thin, ask.
