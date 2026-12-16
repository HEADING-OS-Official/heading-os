---
name: devil
description: "Force N severity-tagged contrarian critique points (default 5, range 1-10) against a position; the target is inline or the latest substantive claim. Typed command only."
disable-model-invocation: true
argument-hint: "[N] [: <inline claim>]"
allowed-tools: "Glob, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.1"
x-heading-capability:
  what: >
    Forces exactly N severity-tagged (BLOCKER/HIGH/MEDIUM/LOW) contrarian critique points against a target claim or decision, each from a distinct angle - a manual sycophancy-breaker, no fixes, no hedging.
  how: >
    Explicit-invocation only (disable-model-invocation). Type /devil for 5 points, /devil N for N (range 1-10), or /devil N: <inline claim>. Single-shot, conversational, nothing persisted.
  when: >
    Use to pressure-test a recent decision cheaply. For external model views (Kimi by default; Gemini, Grok and ChatGPT on opt-in) use /council; for a multi-phase principal-engineer review use /scrutinize.
x-heading-routing:
  category: Operations
  label: /devil [N]
  triggers:
    - 'NEVER auto-trigger. Explicit `/devil [N]` or `/devil [N]: <claim>` only.'
  exclusions:
    - All natural language
  router: manual
---

**Data addresses.** A name in backticks is a logical name, never a path. Resolve it with `.venv/bin/python scripts/data-path.py path <name>` before the file operation.

# /devil - Force N contrarian critique points

Manual sycophancy-breaker. `/devil N` produces exactly N severity-tagged adversarial points against a target position, from distinct angles, in committed prose. Single-shot: after Phase 2 the skill exits and normal posture resumes.

Design spec: `superpowers/specs/2026-05-13-devil-skill-design.md` under `spec-docs` in the data repository (resolve with `.venv/bin/python scripts/data-path.py path spec-docs`).

## Phase 1 - Pre-flight + target identification

Three sub-steps, all silent on success.

**Optional angle priming.** Before you identify the target, you may consult the shared method catalog to widen the attack surface beyond the default angle pool. Draw from the `risk`, `competitive`, and `framing` families: `.venv/bin/python scripts/elicit.py list --category risk` returns Pre-mortem Analysis, Failure Mode Analysis, and Assumption Audit. Use a method only to sharpen a real cut; never let it manufacture a point that violates the honesty floor. Skip this entirely when the angles are already obvious. Catalog: `reference/elicitation-methods.md`.

### 1.1 Parse N + detect inline form

Read `$ARGUMENTS`:
- Empty -> `N = 5`, target = walk-back (1.3)
- Token 1 is `"1"` through `"10"`:
  - Only one token -> `N = int(token1)`, target = walk-back
  - Followed by `:` -> `N = int(token1)`, target = inline (everything
    after the `:`, stripped)
- Token 1 is not an integer in 1-10 -> print a one-line usage error and stop.
- Inline form with an empty claim after the `:` -> print a one-line usage error and stop.

### 1.2 Set the honesty-floor label

<!-- Russian on purpose: the honesty-floor label for a Russian message. -->
No tool call. The label follows the language of the user's preceding
message: `Моя честная оценка` for Russian, `My honest assessment` for
English.

Severity tags (BLOCKER / HIGH / MEDIUM / LOW) stay English in both languages -
they are technical labels, not voice text.

### 1.3 Identify the substantive target

If 1.1 captured an inline target, use it directly. Skip walk-back.

Otherwise walk back through conversation context (in-LLM, no tool call)
to find the latest substantive decision/claim preceding the `/devil`
invocation. Rules:

- Skip the `/devil` invocation itself.
- Skip bare command words (`ok`, `yes`, `approved`, `go`, `proceed`,
  `thanks`).
- Skip prior /devil outputs (turns with N severity-tagged points).
- Accept the first prior turn (assistant OR user) containing an
  actionable decision, recommendation, claim, or position.

If the last 10 turns hold nothing actionable, print a one-line message that names the inline form, and stop.

## Phase 2 - Produce N adversarial points + closer

Single assistant response with three blocks in this order.

### Block A - Brief framing (1 line)

```
Adversarial pass on: "{1-line summary of the target - claim, decision, or recommendation as the skill understood it}"
```

This one-line restate confirms what the skill is critiquing - prevents
mismatched-target failures.

### Block B - N numbered adversarial points

For each point 1..N:

```
## Point {i}: [SEVERITY] {short topic line, sentence case}

**{2-5 word bolded title phrase}.** {One or two sentences attacking the
target from a distinct angle. The angle is named implicitly by the topic
line. No proposed alternative. No fixes. No "you could solve this by". No
counter-offers. No silver lining. No hedging ("on the other hand", "some
would argue", "this might be a concern in certain cases"). Land the cut
and stop.}
```

`SEVERITY` is one of: `BLOCKER`, `HIGH`, `MEDIUM`, `LOW`.

**Length contract.** Default is one sentence to name the weakness, plus
optionally one more sentence to make the case. Two sentences is the
ceiling, not the floor. Drifting into 3+ sentence paragraphs is critique
theatre; if a single point needs a paragraph, it is probably two points
fused together - split them.

Severity assignment:
- `BLOCKER` - if true, makes the target unworkable (hard constraint
  violation, regulatory failure, contradicts locked decision).
- `HIGH` - serious failure mode that should change target's shape
  (scales poorly, hits a known anti-pattern, misses a major stakeholder).
- `MEDIUM` - real concern the owner should weigh (cost/timing tradeoff,
  partial coverage, second-order side effect).
- `LOW` - defensible-but-minor objection (visible but probably will not
  change the decision).

Angle diversity:
- Each point attacks from a distinct angle. Angle pool: correctness,
  scope/coverage, cost/effort, timing/sequencing, alternatives/
  opportunity-cost, second-order effects, stakeholder/political risk,
  technical-debt accumulation, security/compliance, observability/
  maintenance.
- No two points should attack the same angle with different framing.
- If fewer than N distinct defensible angles exist, invoke the honesty
  floor (Block C).
- Sort by severity descending. Within same severity, sort by angle
  priority (correctness > scope > cost > timing > others).

### Block C (conditional) - Honesty floor message

Only if M < N (fewer points produced than requested):

```
/devil honesty floor: I could only produce {M} substantive points from
distinct angles. The remaining {N-M} would be strawmen or repetition.
Padding to N would defeat the purpose. If you want me to stretch
anyway, reply "force N" and I'll surface the weakest cuts with explicit
"weak: " prefixes.
```

If M == N, this block is absent. Block D follows Block B directly.

### Block D - Closer (single line)

```
Reply with point numbers to address, or any other message to continue normally.
```

That is the full Phase 2 output. Nothing else - no preamble, no
explanation of what /devil is, no commentary.

## Post-output behaviour (non-Phase, by design)

After Phase 2 the skill EXITS. No Phase 3 gate.

Whatever the user replies next is normal-posture conversation:

- `force N` (the honesty-floor escape hatch) -> produce the additional
  N-M weak points with explicit `weak: ` prefixes in the topic line and
  `LOW` severity tags. This is the only post-output reply that maps to a
  specific re-engagement contract.

## NEVER

1. Never fabricate weak points to hit N. The honesty floor exists
   precisely to prevent this - padding-for-severity-theatre is the
   reverse failure mode of sycophancy.
2. Never invent constraints, stakeholders, or technical limitations that
   are not in the target's actual context. Adversarial honesty over
   adversarial creativity.
3. Never persist the adversarial pass to disk or write to memory, settings, skills or rules.
4. Never enter an always-on mode or auto-route from natural language.

## Voice rules

- Workspace terminology per `.claude/rules/terminology.md`.

## Examples

Two worked examples (clean N=M pass + honesty-floor M<N pass): `examples.md` in the data repository at `$(.venv/bin/python scripts/data-path.py path skill-examples skill=devil)/examples.md`. Read for output-shape and honesty-floor wording templates. A public clone does not have it; the output format above is then the whole template.
