---
name: burst
description: "Force N variants (default 3, range 2-5) of a content artifact on deliberately different axes, one of them the opposite approach; the target is inline or the latest content turn. Typed command only."
disable-model-invocation: true
argument-hint: "[N] [: <inline seed>]"
allowed-tools: "Glob, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.0"
x-heading-capability:
  what: >
    Produces N variants (default 3, range 2-5) of the latest content artifact - each attacking a distinct axis (opener, tone, structure, lens, length), with one mandatory "swing-the-other-way" variant that inverts a defining property.
  how: >
    Explicit invocation only - type /burst, /burst N, or /burst N: <inline seed>. Walks back to the latest assistant content turn (or uses the inline seed), returns the variants plus a recommended pick. Purely conversational, nothing written to disk.
  when: >
    Use to compare directions, escape a stuck draft, or run the convergence pattern (pick one, /burst again). For contrarian critique use /devil.
x-heading-routing:
  category: Operations
  label: /burst [N]
  triggers:
    - 'NEVER auto-trigger. Explicit `/burst [N]` or `/burst [N]: <seed>` only.'
  exclusions:
    - All natural language
  router: manual
---

**Data addresses.** A name in backticks is a logical name, never a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` before the file operation.

# /burst - Force N variants of a content artifact

Manual variation lever. `/burst N` produces N versions of the latest content artifact, each on a distinct axis. One of the N is the mandatory swing variant, which inverts a defining property. Single-shot: after Phase 2 the skill exits and normal posture resumes.

Design spec: `superpowers/specs/2026-05-13-burst-skill-design.md` under `spec-docs` in the data repository (resolve with `.venv/bin/python scripts/data-path.py path spec-docs`).

## Phase 1 - Pre-flight + target identification

Three sub-steps, all silent on success.

### 1.1 Parse N + detect inline form

Read `$ARGUMENTS`:
- Empty -> `N = 3`, target = walk-back (1.3)
- Token 1 is `"2"` through `"5"`:
  - Only one token -> `N = int(token1)`, target = walk-back
  - Followed by `:` -> `N = int(token1)`, target = inline (everything
    after the `:`, stripped)
- Token 1 is not an integer in 2-5 -> print a one-line usage error and stop.
- Inline form with an empty seed after the `:` -> print a one-line usage error and stop.

### 1.2 Set the output language

No tool call. The rewritten artifact's language matches the user's last
message, EN or RU. Axis-header lines stay English in both languages - they
are structural labels, not voice text.

### 1.3 Identify the substantive target

If 1.1 captured an inline seed, use it directly. Skip walk-back.

Otherwise walk back through conversation context (in-LLM, no tool
call) to find the latest **assistant-produced content turn** preceding
the `/burst` invocation. Rules:

- Skip the `/burst` invocation itself, user turns, bare command or status words, and pure acknowledgment turns.
- Skip prior /burst, /devil and /calibrate outputs.
- Accept the first prior assistant turn that contains substantive content.
  Substantive content: a draft, an analysis, a recommendation, a rewritten
  passage, a decision summary, a code block, a translated passage. The full
  assistant turn IS the target; the skill varies it as a single artifact.

If the last 10 assistant turns hold nothing substantive, print a one-line message that names the inline form, and stop.

### 1.4 Cost + time pre-flight gate

Before generating, classify the target:

**Cost-incurring trigger.** If the target involves a paid-API call per variant
(image generation via /image, video generation, audio generation,
paid-API research calls, Perplexity deep-research), STOP and emit:

```
Heads up: producing N variants of this would run N {model} generations at
~${per_unit} each = ~${total} total. Reply "go" to proceed, or revise the
brief first.
```

Wait for explicit "go" / "proceed" / "yes" before producing variants. Auto
mode does NOT override this. Re-quote per `/burst` invocation - approval
does not persist across calls.

**Long-task trigger.** If the target is multi-step per variant (e.g.,
`/burst 5 storyboards`, `/burst 3 long-form articles`, `/burst 4 detailed
proposal sections`), STOP and emit:

```
Heads up: this is N items x ~M min each = ~T min total. Reply "go" to
proceed.
```

Wait for explicit "go" before producing.

**Skip the gate** for text-only fast variants (LinkedIn posts, hooks,
subject lines, email drafts, taglines, single-paragraph rewrites, image
*prompts* without image generation). These are the default /burst payload
and need no warning.

When in doubt, gate it - 5 seconds of confirmation is cheaper than burning
$5+ on an unwanted image batch.

## Phase 2 - Produce N variants + closer

Single assistant response with three blocks in this order.

### Block A - Brief framing (1 line)

```
Varying: "{1-line summary of the target - what content type it is and the core direction the skill understood, e.g., 'a 150-word LinkedIn post about our product category'}"
```

This one-line restate confirms what the skill is varying - prevents
mismatched-target failures.

### Block B - N variants

Generate exactly N variants. N-1 are spread variants attacking distinct
axes; 1 is the mandatory swing variant inverting a defining property.

**Lock the seed; vary the wrapper.** Hold the core message constant across
all variants. Diversify the wrapper (opener, tone, structure, lens, length,
voice, metaphor) - not the meaning. The user wants different ways to say
the same thing, not different things to say. Only diversify the message
itself when the user explicitly asks for "different directions",
"different angles", or "different takes" on the topic.

For each variant:

```
## Variant {i} - {short axis-header, sentence case}

{Full rewritten artifact. Same content type and rough length as the
original unless the axis itself is "length" or "length-reduction". The
rewritten artifact must be drop-in replaceable - the user should be
able to paste it where the original sat.}
```

#### Axis pool for spread variants

Pick distinct axes - never produce two variants on the same axis. If only K-1 spread axes are defensible, pick the next-best axis rather than repeating an axis with different framing.

- **Opener style** - swap the first 1-3 sentences for a different hook
  (hook -> statement, question -> declaration, anecdote -> data point).
- **Tone** - shift the register (analytical -> conversational, founder
  voice -> operator voice, technical -> narrative).
- **Structure** - reorder the spine (problem-solution -> solution-
  problem, three-act -> one-cut, bullet list -> running prose).
- **Lens** - reframe through a different angle (technical -> commercial,
  market -> personal, abstract -> specific case study).
- **Length** - tighten or expand (50% shorter or 2x). Only one length
  variant per pass.
- **Voice** - shift posture (committed -> exploratory, declarative ->
  question-led, internal -> external voice).
- **Metaphor system** - swap the controlling metaphor (maritime ->
  mechanical, financial -> biological, military -> craft).

#### Swing-variant rules

- The swing variant is mandatory and explicit. Label it:
  `## Variant {N} - swing: <opposite approach description>`
- The swing inverts a defining property of the original. If long-form
  explanatory, the swing is a one-line provocation. If data-led, the
  swing is anecdote-led. If enthusiastic, the swing is sceptical.
- Even when the swing fails the user's purpose, its presence forces
  explicit perspective-checking. That is its job.

#### Sort order

- Variants 1..N-1: spread variants ordered by axis adjacency to the
  original. Closest-to-original first, most-distant-axis last among
  the spreads.
- Variant N: always the swing variant.

### Block C - My pick + closer

```
My pick: Variant {X} - {one-line reason in 8-15 words, committed prose,
naming the axis or property that makes it the strongest fit for the
target context}.

Reply "use variant N" to converge (next /burst will walk back to your choice), or any other message to continue normally.
```

Recommend one specific variant, never a hedge. On a tie, pick the variant closer to the original on the axis that matters most.

That is the full Phase 2 output. Nothing else - no preamble, no
explanation of what /burst is, no commentary.

## Iteration patterns to expect

Match the rhythm. The user who ran `/burst 5` four times in a row is
likely to keep wanting N=5. Do not silently drop to the N=3 default. Treat each `/burst` as a fresh invocation, with distinct
variants, labelled, and a pick. But read the cadence and pace with it.

## Post-output behaviour

After Phase 2 the skill exits. A reply such as `use variant N` is a normal turn, and the next `/burst` walks back to it.

## NEVER

1. Never produce variants that are near-duplicates of the original.
   Surface variations (one word, one comma) are contract failures.
2. Never invent a statistic, price, date, or source to make a variant land.
   A data-led axis with no figure to hand emits a named placeholder plus a
   `[NEEDS FIGURE: ...]` line. It says so in the pick. `voice.md` forbids
   fabricated facts, statistics, names, and sources. A variant is prose the
   operator may ship (an invented statistic in `examples.md`, fixed
   2026-08-23).
3. Never persist variants to disk or write to memory, settings, skills or rules.
4. Never enter an always-on mode or auto-route from natural language.

## Voice rules

- Workspace terminology per `.claude/rules/terminology.md`.

## Examples

Worked examples cover text-only burst (no gate) and cost-incurring burst (gate fires). They live in `examples.md` in the data repository at `$(.venv/bin/python scripts/data-path.py path skill-examples skill=burst)/examples.md`; a public clone does not have it.
