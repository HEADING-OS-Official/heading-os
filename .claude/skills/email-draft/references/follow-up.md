# Email draft, mode follow-up

Consumed by: `.claude/skills/email-draft/SKILL.md`, mode `follow-up`.

Last Updated: 2026-12-07

Draft a personalized follow-up email after a specific meeting or conversation. First read the sources that `SKILL.md` § Read before drafting names. In `voice-guide`, read the email section for openings, closings and tone by audience.

## Variables

- The arguments after the mode word: who, where you met, what was discussed, and any other context

## Context Loading

Also read `pipeline` (check if there's an active deal with this company).

## Instructions

Parse the input for these details (ask only if truly critical info is missing):
- **Who:** Name, title, company
- **Met at:** Event or meeting context (default: recent meeting)
- **Discussed:** Key topics from the conversation
- **Their interest:** What they care about, what caught their attention
- **Next step:** What was agreed as the follow-up action
- **Tone:** warm-peer (default) | formal | enthusiastic

## Email Structure

1. **Opening** - Reference the specific meeting/event and a memorable detail from the conversation. No "I hope this finds you well." No "It was a pleasure meeting you." Start with something real.

2. **The Thread** - Briefly restate the most relevant point from the discussion using Voss-style labeling where appropriate (reference `reference/voss-negotiation.md`). Summarize their position or concern accurately to earn a "That's Right" moment. Show you understood their world, not only their words. Connect to something concrete - a capability, a deployment, a market insight. Keep it to 2-3 sentences.

3. **Value Add** - Offer one piece of value they didn't ask for but would appreciate. This could be:
   - A relevant data point from the company's market intelligence
   - A connection to someone in the company's network
   - An insight about their market or challenge
   - An invitation to see something (demo, deployment, technical deep-dive)

4. **Next Step** - Restate the agreed next action with a specific timeline. "I'll send the technical overview by Thursday" not "Let's stay in touch."

5. **Close** - Brief and warm. "Talk soon." / "Looking forward to this." / "Let's move on this."

## Rules

- **Under 150 words.** Follow-ups are not proposals. Say less.
- **One ask maximum.** Don't pile on requests.
- **Reference the conversation specifically.** Generic follow-ups get ignored.
- **Match the tone to the relationship.** CEO-to-CEO is peer-level. Government is respectful of hierarchy. Partner is collaborative.
- **Sign off as:** the operator's name, title and company, as `personal-info` gives them
- **If the contact exists in people.md**, reference any relationship history or communication preferences noted there.
- **If there's an active deal in pipeline.md**, be aware of the deal stage and frame accordingly.

## Output

Produce the email draft, then note:
- Suggested subject line
- Any people.md or pipeline.md updates that should be made based on this interaction

## CRM Auto-Log

After drafting the follow-up email:
1. Look for this contact's CRM file in the top-level `*.md` of `crm-contacts`, never in a subdirectory.
2. If the file exists, add an interaction log entry: the date, type Email, and a short summary.
3. Update `last_touch` in the YAML frontmatter to today's date
4. If no file exists but the contact is significant: ask the operator if they want to create one with `/crm add`
5. Update any active commitments in the CRM file if this follow-up addresses them

## NEVER

- NEVER send the follow-up. This skill drafts only — outbound send is always human-gated (lethal-trifecta control). Present the draft for review; the CEO sends (or approves a queued send) explicitly.
- NEVER fabricate what was discussed at the meeting/event — if the context is thin, ask rather than invent specifics.
