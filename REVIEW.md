# Code review rules

The `## Review rules` section below is sent verbatim, and alone, to the branch reviewer (`scripts/review-branch.py`, through `scripts/utils/diff_review.py`), whose prompt supplies the numbered diff, the stated intent and the "Already reported" list the rules refer to. The other sections are for human readers and for `/code-review`.

## Review rules

Review rules. Follow every one.
1. Report only a defect that makes the code do the wrong thing: wrong result, crash, data loss, a security hole, a guard that does not refuse, a resource or process left behind. Style, naming, wording, formatting, missing tests and missing documentation are not defects.
2. Every finding names a file and a line taken from the numbered diff below (the number at the left of a line is its line in the new file). A finding you cannot place on a line is not reported.
3. For each finding say what failure looks like: the concrete input or state, and the wrong outcome it produces.
4. Name the class of the defect as the answer format below asks, so the author can look for siblings of it: when it lists classes, "class" is exactly one name from that list and "detail" holds your own two to five words (for example "unchecked None", "off-by-one", "path escapes root", "exception swallowed"); when it lists none, "class" holds those words.
5. Severity is one of: bug, security, nit. A nit is anything that would not change behaviour; report at most 3 nits.
6. A finding about text the code prints for a person to read and act on by hand, or about a race that needs another process to act in the same moment, is reported at severity nit, unless it can leak private data or let a branch reach main unreviewed. It counts toward the 3-nit cap like any nit.
7. Judge the change against its stated intent below. Code that does what the intent says is not a defect because you would have done it differently.
8. If nothing needs fixing, say so plainly: count 0. Do not invent findings to have something to say.
9. Do not repeat a finding listed under "Already reported".
10. Mark a finding "pre_existing": true when the defect was already there before this change and the change neither introduced it nor made it reachable; it is still reported, so the author knows, but it is not the author's to fix in this change.

## What counts as a failure here

- A private byte reaching the public engine.
- A yard acting on something live.
- A guard that inspects the wrong tree, or fails open.
- An outbound send with no human approval.
- An exception swallowed without a log.

Style, formatting and secrets are left to the pre-commit gates. A reviewer names a file and a line for every claim it makes about behaviour.

## Defect classes

The `class` of every finding is one name from this list; `scripts/utils/diff_review.py` reads it, and a class outside it is recorded as `other` with the reviewer's words kept in `detail`. Derived on 2026-12-11 from the free-text classes of the findings stored under the registry name `branch-reviews`.

- `fails-open`: a guard, check or validation lets through what it exists to refuse, or accepts a missing or invalid value as a pass.
- `wrong-match-or-parse`: text, a key or an identity is matched or parsed wrongly: too broad, too narrow, quote-unaware or ambiguous.
- `boundary-or-time-error`: an off-by-one, a window, length, width or date boundary, a timezone or a deadline is computed wrongly.
- `missing-case`: a case the change has to handle is left out: a file, a state, a source or a step is omitted or never created.
- `stale-or-premature-state`: a value is read before it is ready or after it went stale: a cache, a flag, a snapshot, a retry state.
- `check-then-write-race`: a check and the action it guards are not one step, or concurrent writers lose or corrupt data.
- `uncaught-exception`: an error, or an input of an unexpected type or shape, raises and stops the run where it should be handled.
- `swallowed-failure`: a failure is ignored, discarded or masked, so the run reports success or absence instead of the error.
- `secret-or-private-exposure`: a secret, credential or private byte reaches a log, a file mode, a request or a party it must not reach.
- `path-escapes-root`: a path, symlink or temporary file resolves outside the directory it is confined to, or is shared or predictable.
- `resource-left-behind`: a process, thread, file descriptor or temporary directory outlives the run that made it.
- `injection`: data is executed or interpreted as a command, markup or template because it was not quoted or escaped.
- `other`: none of the above.
