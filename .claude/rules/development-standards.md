---
paths:
  - ".claude/skills/**"
  - ".claude/rules/**"
  - ".claude/hooks/**"
  - "scripts/**"
  - "tests/**"
  - "reference/**"
  - "**/templates/**"
---

<!-- version: 2.0.0 | last-updated: 2026-09-21 -->
# Development Standards

Last Verified: 2026-09-21

**Data addresses.** A name in backticks below is a LOGICAL name, not a path. Resolve it with `python scripts/data-path.py path <name>` before the file operation and use what it prints.

Quality gates for every workspace artifact (skills, scripts, reference files, rules) and all development work, not just specific features.

## The Evidence Standard

Added 2026-09-02, derived from the 144 commits of the hardening campaign that
ran 24 August to 2 September. Every obligation below is a practice that campaign
used, and each names what holds it. Where nothing mechanical holds it, that is
stated, because a rule that implies enforcement it does not have is the same
defect it exists to prevent.

**The one sentence: a change carries evidence that it can fail.** Not an
argument that the code is right. A measurement at which the code goes red.

### Why this is a rule and not advice

Of the 327 scripts the campaign repaired, 295 already had tests. The tests were
green. So the problem was never missing tests, and "write good tests" would have
prevented almost none of it. Stronger: the campaign wrote 564 test files under
maximum attention and had to rewrite 312 of them in the same campaign, 184 in
one commit named "a suite that passed over the defects it was written to catch".
Discipline is not sufficient here. Machines are.

### The obligations

Obligations 4 to 9 govern a test where one is written, and since HOS-54 one is
written only for failure A or B (Phase 5 of Debugging Discipline below). Every
other fix carries its evidence as a reproduction run that went red before the
fix and green after it, plus a `Fix-Note:` line in the commit message.

1. **Reproduce before repairing.** Never act on a written finding, an audit
   report, or a memory of the code. Open the current file and make the defect
   happen. Four in five findings in that campaign described code that no longer
   existed. *No gate. Judgement.*

2. **Measure, then state, with the date.** A claim in a commit body, a docstring
   or a rule carries `MEASURED YYYY-MM-DD` and the observed before/after. An
   argument is not a measurement. *Held for prose-about-code by
   `scripts/check-path-references.py`, `scripts/dev/check-readme-numbers.py` and
   `scripts/check-version-sync.py`. The scope-claims scan that covered the rest
   of it is no longer run by any live test.*

3. **Fix at the shared root.** This repository's dominant defect shape, 35
   commits, is a fix that landed in one of N copies. Before repairing, ask what
   else in the tree solves the same problem. Extract one function; repoint every
   caller. *No gate. Judgement, and the most expensive one to get wrong.*

4. **One test file per GUARANTEE.** Not per defect. A guarantee is bounded by
   how much system exists; a defect is not, so a file-per-defect rule ties the
   artifact count to the number of incidents that have happened and can only
   grow. MEASURED 2026-09-21: 228 test files to 1380 in twelve weeks, 24 a day,
   437 120 lines of test code against 236 422 lines of the code it tests. A
   second defect in a subject becomes a second test FUNCTION in the file that
   already holds that guarantee, carrying its own pre-fix measurement in its
   docstring. The evidence obligation is unchanged; only the packaging moves.
   Operator decision 2026-09-21, replacing "one test file per defect, named as a
   sentence about it", which was the only one of these twelve obligations
   annotated "*Convention.*" and the only one with no incident behind it
   anywhere in the rules, the documentation or the reference material. The
   sentence-naming convention itself is kept, now for the guarantee.
   *No gate. Judgement.*

5. **Both directions, always.** The case that must be refused AND the case that
   must still pass. A guard that refuses everything satisfies every refusal test
   and breaks every honest caller. *No gate; the anchor is the author's.*

6. **Drive the real entry point, assert the observable consequence.** An exit
   code, bytes not written, a subprocess not spawned, a send not made. Never a
   restated copy of the guard's own condition inside the test: a copy passes
   while the real command still exits 0. *No gate. Judgement.*

7. **A floor under every corpus.** A test whose only assertions sit inside a
   loop over a discovered corpus passes when the corpus is empty. Assert the
   size outside the loop, with the measured number and the date beside it. The
   same obligation applies to a guard: it refuses rather than reporting clean
   when its input collapses. *Held by `scripts/check-test-vacuity.py`
   (pre-commit + CI, ratchet over `config/test-vacuity-baseline.json`).*

8. **Ask the AST, not the text.** A substring scan goes red the moment a fix
   quotes the bad pattern to explain it, which teaches people to stop
   explaining. Roughly 49 commits made this swap. *No gate; a recurring review
   finding.*

9. **Mutation-verify the fix.** Plant deliberate breaks in the SOURCE, never in
   an assertion, and every one must be caught. State the fraction. A survivor is
   resolved as a real gap, an equivalent mutant recorded with its reason, or an
   ambiguous anchor the harness refused to score; it is never made to pass by
   weakening the test. Use `scripts/utils/mutation_harness.py`, which bounds the
   child in wall clock and address space, backs up before the edit and verifies
   the restore against a digest. *No gate: `scripts/canopus.py probe` is
   uncalibrated and must not be wired into one. This is the largest remaining
   piece of the standard that a machine does not hold.*

10. **Name what was NOT fixed and what is NOT claimed.** In its own paragraph,
    not implied by silence. *Governed by `.claude/rules/scope-claims.md`. The
    scan that held it for tool output no longer runs live, so this one is
    judgement again.*

11. **Every gate has a scope and a test.** A `files:` pattern matching nothing
    passes every commit vacuously; a wall no test names has never been observed
    refusing. *Held by `scripts/check-gate-integrity.py` (pre-commit + CI).*

12. **A control fails closed.** A PreToolUse wall that raises now BLOCKS rather
    than advising and stepping aside; reads and edits under `.claude/hooks/`
    stay open so the crash can be diagnosed and repaired. *Held by
    `crashed_wall_block` in `.claude/hooks/_dispatch.py`. No live test covers
    that behaviour any more.*

### Staying in working order

An audit that happens once, late, costs ten days. `scripts/audit-rotation.py`
replaces the campaign with a rotation: it selects a small slice of artifacts, and
records each verdict against the artifact's CONTENT HASH. A file that changes
re-enters the queue by itself; a file that is new enters at the front, because
the inventory is derived from `git ls-files` on every run rather than stored.
`--status` prints the honest share of the tree that carries a verdict against
the bytes on disk right now.

It never audits anything and never calls a model. Selecting and recording are
its whole job, with one addition: once a week `audit-rotation.timer`, installed
by `scripts/install-audit-rotation-timer.sh`, runs
`scripts/audit-rotation.py --file-issue`, which files the next slice as one HOS
backlog issue and never a second while one is open. Since the 2026-09-21 test-suite split no test asserts that separation, so what
keeps a ledger from quietly becoming a standing campaign is a reader.

**A finding is fixed, not filed.** Operator instruction, 2026-09-02. An artifact
whose audit found defects is recorded `open` with one line per finding, each
carrying a severity and an estimate in minutes, and `open` does NOT count toward
coverage. The artifact stays in `--report` until the findings are closed.
Recording a defect and moving on would mark the file done, which is the failure
this rotation exists to prevent, one level above the code it audits.

`--report` is the daily digest: what is open, in severity order, with the total
time. `--notify` sends the same to the operator's own sink, which
`.claude/rules/lethal-trifecta.md` exempts from the send gate because it can
only reach the person who already holds the data. An estimate is a number a
person or an agent wrote down; nothing derives one, and a missing estimate
counts zero rather than being guessed into a total the operator schedules
around.

**Night repairs, morning acceptance.** `scripts/night-repair.py --approve` turns
the open findings into a batch the operator approved, cut at a time budget.
`--run` starts a headless session over it. Three bounds, held by the code with no
test since 2026-09-21: the prompt carries no word from the release gate's own
authorising lists, imported from the hook so a word added there tomorrow is
checked tonight; the batch is consumed before the session starts, so a crash
cannot repeat a half-done pass; and the session writes nothing to the rotation
ledger, because an agent that repairs and then certifies its own repair is
marking its own homework. Read `scripts/night-repair.py` before you change any
of them. Its prompt must ask for what Phase 5 below requires: a reproduction run and a
`Fix-Note:` line, and a test only for failure A or B. It leaves the tree dirty. The operator reads the diff and the evidence, and their
word closes the finding.

Nothing here is armed by default. The weekly timer runs only after the operator
runs its installer: arming it is an explicit operator action, not a consequence
of this rule existing.

## Before Building Anything

1. **Research first.** Use Context7 (`python scripts/context7.py`) to validate against the latest documentation for any library, framework, or platform being used. Never rely solely on training data.
2. **Depth of reasoning.** How deeply to reason is set by the effort level, not by this line. Use `/deep-think` only for a genuine choice between several options (architecture, a trade-off with no obvious winner), where the written decision analysis it produces is the deliverable.
3. **Check what exists.** Search the workspace for existing patterns, utilities, and conventions before creating new ones. Reuse `scripts/utils/` modules. Follow established skill/script patterns.

## Restraint

Scope discipline for every workspace edit: add the minimum that solves the problem, and touch only what the task requires. One point is specific to this workspace:

- Remove imports, variables, and helpers that your change orphaned. Leave pre-existing dead code in place. Surface it instead: name it in your summary to the CEO, or log it to the relevant thread. Do not delete it.

### Carve-out: mandatory fixes override restraint

Restraint limits scope. It never excuses skipping a fix the workspace already requires. Two obligations override it:

- **Security findings.** Open items in the registry name `security-findings` (`python scripts/data-path.py path security-findings`) for files you are about to touch are fixed FIRST, before the requested change, per the global security rule in `~/.claude/CLAUDE.md`.
- **Review findings.** Every Important finding of a code review or `/scrutinize` (a bug or vulnerability the change introduced or made reachable) is fixed before declaring done. A nit or a pre-existing finding is recorded on the issue as a named residue, never sent back for a fix round (operator decision 2026-12-13, HOS-611).

A mandatory fix that reaches into adjacent code is not a restraint violation. When it widens the diff, say so explicitly in your summary so the wider change stays visible. If restraint and a security control genuinely conflict, the security control wins and the conflict is surfaced to the CEO.

## Debugging Discipline

Applies whenever a script errors, a daemon misbehaves, output is wrong, or a previously working tool starts failing.

The rule: **do not hypothesise about a bug until you can reproduce it on demand.** Staring at code is not debugging. A fast pass/fail signal is. Skip a phase only when you can explicitly justify it.

### Phase 1 -- Build a feedback loop (this is the work)

Before forming any theory, build the fastest deterministic way to make the bug appear and disappear. Everything downstream just consumes that signal. Try, in rough order:

1. A reproduction run at the seam that reaches the bug: a command, or a one-off invocation outside `tests/`, that shows the defect. A test file only when the defect is failure A or B (Phase 5).
2. Re-run the script with a fixed fixture input, diffing stdout against known-good output.
3. Hit a daemon's health surface (`scripts/daemon-fleet-health.py`) or replay its state file.
4. A throwaway harness that calls the suspect function directly.
5. For intermittent bugs: loop the trigger many times, add stress, narrow timing windows. The goal is a higher reproduction rate, not a clean one-shot.

Then sharpen the loop itself -- faster, more deterministic. A 2-second deterministic loop is a debugging superpower; a 30-second flaky one is barely better than nothing.

**If you genuinely cannot build a loop, stop and say so.** List what you tried. Ask the CEO for the environment, a captured artifact (log dump, state snapshot, screen recording with timestamps), or permission to add temporary instrumentation. Do not proceed to guesswork.

### Phase 2 -- Reproduce

Run the loop. Watch the bug appear across multiple runs. Capture the exact symptom for later verification.

### Phase 3 -- Hypothesise

Generate 3-5 ranked, falsifiable hypotheses before testing any of them -- single-hypothesis debugging anchors on the first plausible idea. Each states a prediction: "If X is the cause, changing Y makes the bug disappear." Show the ranked list before you start probing.

### Phase 4 -- Instrument

One variable at a time. Each probe maps to a specific prediction from Phase 3. Prefer a debugger or REPL; fall back to targeted logs at the boundaries that distinguish hypotheses. Never "log everything and grep." Tag every debug log with a unique prefix (`[DEBUG-a4f2]`) so cleanup is one grep. For performance regressions logs usually mislead -- measure a baseline and bisect instead.

### Phase 5 -- Fix, and by default NO regression test

**The default is inverted here, and the inversion is the rule rather than a permission.** A fix ships with NO test unless the defect belongs to one of exactly two failures. The test is the exception that must be argued, not the obligation that must be waived. Operator decision 2026-09-21 under HOS-54.

The two failures, and nothing else earns a test:

- **Failure A.** A private byte reaches the public engine repository. Git history, clones and crawlers make it permanent.
- **Failure B.** The two repositories merge, or a yard acts on something live. This turns failure A from an accident into a mechanism.

The reason is not speed, although speed is what forced the question. Tests are the right instrument for exactly these two because **neither can be noticed by working.** Every other defect in this workspace is noticed within a minute by the one operator sitting at it, and is repaired the same session; for those, he is the instrument, and a better one. MEASURED 2026-09-21: 1380 test files holding 29 254 checks, 55 per product file, 437 120 lines of test code against 236 422 lines of the code it tests, and a push gate at 380.16 s. In his own words, the sentence the whole design derives from: **"This workspace exists for me, the CEO, to work in, not for running tests in it."**

When the defect DOES belong to A or B, it becomes a new test FUNCTION in the file that already holds that guarantee, carrying its own pre-fix measurement in its docstring. Not a new file; see obligation 4. Write it before the fix, watch it fail, apply the fix, watch it pass, then re-run the Phase 1 loop against the original scenario.

A test that is written verifies **behaviour through the public interface, not implementation detail.** If renaming an internal function breaks the test, the test was wrong -- it was coupled to structure, not behaviour.

**The knowledge does not disappear with the test, and that is the other half of this change.** Every fix shipping without one carries a single line in the commit message:

    Fix-Note: <what broke> | <what fixed it> | <why no test>

Greppable for good (`git log --grep 'Fix-Note:'`), and it costs a sentence rather than four hundred lines of pytest. Operator decision 2026-09-21: **"Knowledge is not lost!"** *Held by `scripts/check-fix-note.py` at the `commit-msg` stage, which fires on a `fix:` or `emergency:` subject touching `scripts/` or `.claude/hooks/` with no test function added. It reads the subject line, so a fix labelled `chore:` is not asked for a note; that limit is stated in the script's own docstring rather than left to be discovered.*

**One exception path, and only one.** A test the operator named is briefed as `Tests: exception HOS-N, <file>`, and `scripts/herdr-brief.py` accepts it only when that exact pair is listed in `config/test-exceptions.yaml`, its only source, where only the operator adds an entry; an unlisted one is refused. *No gate holds who adds an entry; HELM reviews the diff of config/test-exceptions.yaml at merge.*

**And the ceiling, because an inverted default alone holds only until the first night somebody decides their case is special.** `config/test-budget.json` carries three numbers, on test files, test functions and lines of test code. Each may only fall, automatically and for free; a RAISE is refused unless the commit message declares it. *Held by `scripts/check-test-budget.py` (pre-commit) and `scripts/check-test-budget-raise.py` (commit-msg).* Three dimensions and not one, because a files-only cap turns new files into new functions and a files-and-functions cap turns them into functions that grow.

### Phase 6 -- Cleanup and post-mortem

Before declaring done: the original repro no longer reproduces; the `Fix-Note:` line is in the commit message, or, where the defect belonged to failure A or B, the new test function passes; every `[DEBUG-...]` line is removed; throwaway harnesses are deleted; the correct hypothesis is stated in the commit message. Then ask what would have prevented the bug. If the answer is a structural change, surface it to the CEO or log it to the relevant thread -- do not silently fix beyond scope (see Restraint).

## Skill Standards

Moved on 2026-12-07 (HOS-521) to `.claude/rules/skill-standards.md`, path-scoped to `.claude/skills/**`, so it loads only in a session that touches a skill: frontmatter, the router registry, the size budget, `triggers.json`, and the post-synthesis brain audit. Read that file before you create or change a skill from a session that has not touched one.

## Script Standards

Every Python script in `scripts/` must follow:

**Naming convention:**
- `kebab-case.py` for CLI scripts invoked via `python scripts/name.py ...`. Example: `scripts/generate-dashboard.py`, `scripts/classification-health.py`.
- `snake_case.py` for (a) anything in `scripts/utils/` (library modules always), and (b) any script imported as a Python module from elsewhere in the workspace. Hyphens are illegal in Python module names; `from scripts.marp-render import ...` is a syntax error. Example: `scripts/marp_render.py`, `scripts/browser.py`.
- Before renaming any script, run `grep -r "from scripts.{name}"` across the workspace. If any Python file imports it, it must stay snake_case.

**File structure:**
- Shebang: `#!/usr/bin/env python3`
- Module docstring with Usage examples
- Workspace imports: `sys.path.insert(0, str(Path(__file__).resolve().parent.parent))`
- Use `from scripts.utils.workspace import get_workspace_root` (not manual path resolution)
- Use `from scripts.utils.colors import GREEN, YELLOW, RED, CYAN, GRAY, BOLD, RESET`
- Use `from scripts.utils.api import load_api_key` for single API keys; `load_env()` for multi-variable `.env` reads (Exchange credentials, OAuth configs)
- Use `pathlib.Path` objects, not string paths
- `argparse` for CLI interface
- `if __name__ == "__main__":` guard
- No hardcoded paths -- use workspace utility functions

**Structure for long scripts (>500 lines):**
Use `# ===` section banners to delimit major blocks (Config, State Management, Data Sources, Processing, Output, etc.). Phase-based execution (Phase 0/1/2/3) is the SKILL convention and does not apply to scripts - scripts run to completion in a single pass and use section banners for navigability.

Example:
```python
# ============================================================
# Configuration
# ============================================================
class Config: ...

# ============================================================
# State Management
# ============================================================
class StateManager: ...
```

**Scheduled tasks (systemd-user timers) MUST survive reboot.** Every scheduled task in this workspace -- every existing timer and every future one -- ships as a systemd-user timer built to fire after an unattended reboot, never as a session-scoped `CronCreate` task (those are NOT durable -- see `reference/scheduled-tasks.md`, which took this content out of `.claude/rules/skill-router.md` on 2026-08-20). Reboot survival requires all THREE mechanisms, and an installer must include every one (copy an existing sibling installer such as `scripts/install-router-accuracy-timer.sh`, which already bakes them in -- do not hand-roll a partial one):

1. **`Persistent=true`** in the `.timer` unit -- runs a fire missed while the machine was off, on the next boot.
2. **`systemctl --user enable`** with `WantedBy=timers.target` in the unit -- the timer starts at boot.
3. **`loginctl enable-linger "$USER"`** in the installer -- user units run without an interactive login session. This is the one most often forgotten; without it a user timer stays silent after an unattended reboot.

Make reboot survival an explicit Constraint + Validation item in any plan that adds a timer, and verify after install: `systemctl --user is-enabled <name>.timer` = `enabled`, `loginctl show-user "$USER"` shows `Linger=yes`, and the rendered `~/.config/systemd/user/<name>.timer` contains `Persistent=true`. Timer/service templates live in `scripts/templates/systemd/` and carry no geographic literal -- timezone via the `{{TZ}}` substitution token the installer fills from `HEADING_OS_TZ`.

**In-process APScheduler jobs MUST NOT be dropped for lateness.** The reboot rule above governs OS-level timers. Its in-process sibling governs jobs inside a daemon: APScheduler's `misfire_grace_time` defaults to 1 second, so a job whose due moment slips past that is DISCARDED with only a journal warning. Measured on 2026-07-30 before this rule existed, a 2-hour Exchange sync ran twice in twenty four hours instead of twelve times while systemd reported the daemon healthy, and a 1-minute heartbeat lost 1059 of 1440 runs. Tick latency, not load, is the cause.

Construct every scheduler with the shared defaults, never per job:

```python
from scripts.utils.scheduler_defaults import JOB_DEFAULTS
scheduler = AsyncIOScheduler(timezone=get_default_tz(), job_defaults=JOB_DEFAULTS)
```

Passing the options to `add_job` instead is what failed the first time (in a daemon since removed by HOS-7): later jobs on that scheduler silently kept the 1 second default. A scheduler-level default is inherited by jobs registered later, by authors who never read this rule; a per-job argument is not. A guard used to fail any scheduler under `scripts/` built without `job_defaults`, and any whose `job_defaults` was a dict LITERAL omitting `misfire_grace_time`; since the 2026-09-21 test-suite split nothing live does, and the check is now a reader's. Even then it had a stated limit, which the reader inherits: a spread, a call, or an unrecognised name (`job_defaults=build()`, `{**base}`) passes unexamined, because source inspection cannot settle it. So pass the constant by name and nothing else.

## Reference File Standards

Every file in `reference/` must include:

- H1 title on line 1
- One-line description
- "Last Updated: YYYY-MM-DD" date (when the content last changed)
- Clear section organization with `##` headers

For files with operational or cadence content (publishing schedules, meeting policies, time-budget rules), also include a "Last Verified: YYYY-MM-DD" date. `Updated` advances when content changes; `Verified` advances when the content has been re-confirmed as accurate even if no edits were needed. Both dates older than 90 days on a cadence file is a signal to re-check practice before relying on the document.

Skill reference files in `.claude/skills/{name}/references/` additionally need:
- "Consumed by:" pointer to the skill that uses them

## Validation Gates (Before Declaring Done)

1. **Hidden character scan:** `.venv/bin/python scripts/sanitize-text.py {file} --scan` on every new/modified file
2. **Python syntax check:** `.venv/bin/python -m py_compile {script}` for all Python files
3. **Frontmatter validation:** Verify YAML parses correctly, all required fields present
4. **Size budget:** `.venv/bin/python scripts/skill-metadata-check.py` enforces <= 500 lines AND <= 18432 bytes per `SKILL.md` (warn >= 16384 bytes), in CI + the `skill-size-budget` pre-commit hook
5. **Documentation propagation:** Update `GETTING-STARTED.md` under `templates` (per documentation propagation rule). On the CEO workspace, also update `workspace-overview`.
6. **Context7 validation:** For any code using external libraries or APIs, fetch current docs via Context7 and validate patterns
7. **Artifact evaluation:** Run `.venv/bin/python scripts/artifact-evaluator.py --path {artifact}` on new skills, scripts, reference files, and rules. Use `/implement --evaluate` to integrate the feedback loop into implementation

## Live Tool/API Validation

When integrating external tools, APIs, or services:

1. **Test before documenting.** WebFetch each endpoint with a real query. Record actual HTTP status, response format, and whether useful data comes back.
2. **Document access method accurately.** WORKING / BLOCKED / REQUIRES_AUTH / CLI-only. Never mark a tool as "WORKING" without testing it.
3. **Update on failure.** If a previously working tool starts failing, update the registry immediately and switch to the fallback chain.
4. **Never auto-update from upstream.** External tool registries (like awesome-osint) change constantly. New entries must be validated before adding. Human approval required.
