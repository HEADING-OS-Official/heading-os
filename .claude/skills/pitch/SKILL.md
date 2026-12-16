---
name: pitch
description: "Deck and update content from the user's own company records, in three modes. investor: a fundraising deck for new investors (\"investor pitch\", \"pitch deck\", \"fundraising deck\"). update: a progress update to existing investors (\"investor update\", \"board update\", \"shareholder update\"). keynote: a speaking deck for a conference or event (\"keynote\", \"conference slides\", \"speaking deck\"). Do NOT use to render PPTX (use /pptx-generator), for a markdown deck (use /marp) or for meeting prep (use /meeting-prep)."
argument-hint: "[investor|update|keynote] [investor type, period or event and topic]"
allowed-tools: "Read, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.0"
x-heading-capability:
  what: >
    Writes the content of a deck or an investor update from the company's own
    records: an investor pitch for a fundraise, a progress update for people
    already invested, or a keynote script for an event, each with its structure
    and speaker notes or metrics, and no invented figure.
  how: >
    Run /pitch <investor|update|keynote> followed by the investor type, the
    period, or the event and topic. The mode decides which procedure in
    references/ runs. The result is text for the operator to review; nothing is
    rendered or sent.
  when: >
    Use before an investor meeting, for a quarterly or milestone update, or for a
    speaking slot. To render slides as PPTX use /pptx-generator; for a markdown
    deck use /marp; for a brief on a named counterpart use /meeting-prep.
x-heading-routing:
  category: Strategy
  label: /pitch [investor|update|keynote]
  triggers:
    - investor pitch
    - pitch deck
    - fundraising deck
    - investor update
    - board update
    - quarterly update
    - keynote
    - event presentation
    - conference slides
    - speaking deck
  exclusions:
    - N/A
  router: auto
---

**Data addresses.** A name in backticks is a logical name, never a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` before the file operation.

# Pitch

One skill, three modes. Phase 0 below is common to all three. The rest of each mode's procedure is in its reference file.

## Mode selector

1. If the first argument is `investor`, `update` or `keynote`, use that mode. Pass the remaining arguments to it.
2. Otherwise infer the mode from the request. Raising money or meeting new investors is `investor`. A progress report to people already invested is `update`. A talk at an event, or to a government or VIP audience, is `keynote`.
3. If more than one mode still fits, ask one question that names the modes. Then wait.

## Modes

- `investor`: read `references/investor.md` and follow it.
- `update`: read `references/update.md` and follow it.
- `keynote`: read `references/keynote.md` and follow it.

## Phase 0: Company context

Run this phase before the mode's own procedure.

This skill frames everything through the user's own company, read at run time and never written into this file. Resolve each name with `read <name>` and read what is there:

- `business-info` - the company, its products and how it writes their names, its sector, partners and customers
- `strategy` - priorities, positioning, target markets and priority regions
- `current-data` - live metrics, deployments and proof points
- `pipeline` - active deals and investor conversations
- `voice-guide` - voice and tone
- the operator's own frame for the mode, if one exists: `skill-data skill=investor-pitch` for `investor`, `skill-data skill=investor-update` for `update`, `skill-data skill=keynote-deck` for `keynote`. It holds the company lens, section and callout names, region list, proof points and voice notes. Where it is present, take its frame over; the procedure of the mode file stays this skill's.

Take the company name, products, sector, priority regions and position from these records. Use them wherever the mode file says "the company", "the product" or "Priority Region N". A record can be missing or empty. Then name it in the output and say how to fill it: run `/setup-wizard`, or write the file at the address `.venv/bin/python scripts/data-path.py path <name>` prints. Continue with a neutral frame that claims nothing the records do not hold. Never invent a company, a product, a customer or a figure.

Then read the "Also read" list of the mode file.
