#!/usr/bin/env python3
"""Relay one of the two bare M030.1 words into a pane, never into typed text.

Usage:

    .venv/bin/python scripts/herdr-relay.py <yard pane> "commit"
    .venv/bin/python scripts/herdr-relay.py <helm pane> "commit, merge and delete w7-hos12-example"
    .venv/bin/python scripts/herdr-relay.py <pane> "commit" --timeout 600
    .venv/bin/python scripts/herdr-relay.py --check-merge w7-hos12-example
    .venv/bin/python scripts/herdr-relay.py --notify-high-merge w7-hos12-example --merge-sha <sha> --issue HOS-12
    .venv/bin/python scripts/herdr-relay.py --notify-review-stop w7-hos12-example --issue HOS-12 --level max --elapsed-min 45

`<pane>` is a Herdr TUI pane id (`w37:p1`) or a herdr-core terminal (`t4`);
`herdr_agent.backend_for` picks the version from its form.

The only sanctioned way HELM relays those words (HOS-296). A bare
`herdr agent prompt <pane> <text>` types into the pane whatever
is already in its input line: on 2026-11-01, twice, the relayed merge sentence
joined text the operator was typing in HELM's pane and had not sent.

So this script sends only when BOTH hold, re-checked every 5 seconds:

* the pane's `agent_status` is `idle` or `done` (`herdr_agent.pane_status`;
  under herdr-core a finished Claude turn stays `done`, MEASURED 2026-11-18);
* its input line is empty (`herdr_agent.read_input_line`). An input line that cannot be read counts as NOT
  empty: fail closed.

While either fails it waits, printing one line each time the reason changes,
up to `--timeout` seconds (default 1800). When the input line has been
unreadable for 120 s without a break (HOS-388: on 2026-11-19 one unchanged
reason printed once and the relay then sat silent until the operator typed),
it does three things once per run and keeps waiting: it saves the visible
screen to a `relay-unreadable-<pane>-<UTC stamp>` text file in the checkout
scratch, prints one line saying so, and sends one notice to the operator's own
Telegram sink. It still never types while that line cannot be read. The typed text itself is never
printed. A window remains between the last readiness check and the send: the
session lookup and the transcript sizing run in it (HOS-598: the earlier
"immediately before" overclaimed).

It refuses any text other than `commit` or `commit, merge and delete <branch>`
(the full yard branch name), so it can never carry a brief; briefs stay `scripts/herdr-brief.py`'s.
After sending, delivery is confirmed in the addressed session's own transcript
by `herdr-brief.py`'s `verify_delivery`, limited to the bytes written after the
send, because the same bare word already sits in older records. Under the TUI it
is limited as well to the transcript of the session herdr reports for the pane;
when herdr reports none, nothing is sent. herdr-core reports no session id, so
there the relay first requires `hc get` to show `claude-code` on the terminal
and a git checkout under its current folder (else exit 5, nothing sent), and
the check reads every transcript of that checkout. Accepted risk: under
herdr-core a second Claude session in the same checkout could satisfy the
delivery check; the workspace runs one session per checkout (HELM and each
yard).

HELM ONLY: a session carrying `HEADING_OS_YARD` is refused before anything
else is read, and `require_main_clone` refuses any other checkout after the
text check.

THE RELAY JOURNAL (HOS-380), herdr-core only. Under herdr-core the relay
types its word with `hc keys` (HOS-385), so it arrives untagged, as under the
TUI; the journal is still written, and the release gate's envelope path stays
for any enveloped word. Immediately before
the send this script appends `{"id", "at", "sender", "target", "text"}` to
`.claude/.relay-journal.jsonl` in HELM's main clone, and right after it
`{"id", "outcome": "sent" | "failed"}`; `check_release_gate` accepts an
enveloped word only against a `sent` entry. No sender (`HC_TERMINAL_ID`), no
target address from `hc get`, or an append that fails or writes short: exit 5,
nothing sent. The delivery token is the plain record under both versions.

Into HELM's OWN pane (the merge sentence), run it in the background and end the
turn: while HELM waits on it in the foreground its pane is `working`, so the
relay would only time out. NOT measured, under either version: the status
reported for a Claude Code pane whose turn ended with a background shell still
running; if it is not `idle` or `done`, this relay times out (exit 6) and sends
nothing.

Exit codes: 0 sent and verified; 2 refused text or not HELM (under herdr-core
also a text holding uppercase or `_`, which `hc keys` cannot type); 3 herdr could not
send; 4 delivery not verified; 5 no checkout or transcript directory for the
pane, no session id (TUI) or not a Claude session in a checkout (herdr-core),
or (herdr-core) no sender, no target address or no journal entry written;
6 timed out waiting; 7 the pane is gone; 8 the merge sentence refused because
the branch head it would merge is not reviewed (below). `--check-merge`: 0
approved, 2 refused input, 8 refused by the gate. `--notify-high-merge`: 0 sent,
or nothing to send (normal or low); 2 refused input or not a commit with two
parents; 3 not sent, git unable to verify the sha or read the paths included.
`--notify-review-stop` (HOS-627): 0 sent; 2 refused input, nothing sent (a
branch outside the yard alphabet, `--issue` not `HOS-<digits>`, `--level` not
medium, high or max, `--elapsed-min` not a number >= 0); 3 not sent.

THE MERGE GATE (HOS-591). `commit, merge and delete <branch>` is relayed only
when, for the head `refs/heads/<branch>` points at in this relay's own main
clone (the full yard branch name, never a Herdr TUI workspace id, which is not
a branch and is refused): the last round
of the branch's store under registry name `branch-reviews` whose `error` is null
reviewed that head and is not partial (HOS-617: no added line cut); no blocking finding is open over all
its rounds; and a `security` record, written by HELM with `review-branch.py
--security`, names that head with the verdict `clean`; and a `code_review`
record, written by HELM with `review-branch.py --code-review` after its
`/code-review` run (HOS-597), names that head with the verdict `clean`, a
`level` the class accepts (see RISK TIERS AND REVIEW CLASSES), the gate's own
fork point as `fork` and the current `LANE_POLICY` as `lane_policy` (HOS-625);
every class needs it (HOS-627 fix round 3: no class skips /code-review).
HOS-598: the rounds counted (the last complete whole-branch round and every
complete one after it) must start at the fork point of `main` and the head,
chain head to diff base, carry the review rules and end at the head, so a
round narrowed with `--base` or run without the rules covers nothing; a
blocking finding HELM recorded with `review-branch.py --record <key>
<round:index> --answer CONTEST --verdict wrong|intended|irrelevant
--helm-checked yes` no longer blocks; a later finding that re-raises it
blocks until HELM records that one too (review round 7). One HELM recorded
as fixed after reading the fix (`--record <key> <round:index> --answer FIX
--verdict fixed --helm-checked yes --head <the full sha of the head HELM read
the fix at>`) no longer blocks at that head and at every later head whose
commits since leave the finding's file untouched (HOS-611); a commit that
changes, deletes or renames that file opens it again, and a fixed record
without `--head` clears nothing (review rounds 8, 9 and 13, I1). The branch is one name of the yard
alphabet (`yard_code.YARD_BRANCH`: a-z 0-9 and `-`). It is checked once right after `require_main_clone`, and again on every pass of
the wait loop that takes the input lock, before that pass's readiness check,
so a head that moved during the wait is checked against its own record and
time spent in the gate cannot sit between the last readiness check and the
send. That last check is NOT immediately before the send: the readiness check,
the session lookup and the transcript sizing still run after it, and HELM
merges in a later turn, so the branch can move after it. The relay therefore
prints the head it approved, `Merge approved: <branch> at <sha>`, flushed, just
before sending, and HELM merges that sha only as THE CLOSE below says. When
the send surely did not happen after that line (exit 5, or anything raised
before the typing call started), it prints `Merge NOT relayed: <branch>; the
approval above is void.` When anything is raised once typing has started, or
herdr reported a failure (exit 3), which a send timeout also produces after
the text may have arrived, it prints `Merge relay outcome unknown: <branch>;
...` instead. `--check-merge <branch>` runs the same gate on
the recorded verdicts, types nothing, sends no notice, and prints the same
approval line (exit 0) or refuses: exit 2 for a name the merge sentence cannot
carry, a pane or text given with it, or a yard session; exit 8 for the gate's
refusal. A refusal says in red on stderr which condition failed and the
command that satisfies it, types nothing, sends no Telegram notice and exits 8.
An unreadable, malformed or unresolvable store, or a branch that does not
resolve, is a refusal.

RISK TIERS AND REVIEW CLASSES (HOS-594, HOS-627). The gate also computes the
branch's tier from every path `git diff --name-status --no-renames <fork>
<head>` names that `risk_tier.inert_paths` does not find inert (a modified
`.py` file whose change is comments or blank lines only, no directive comment
touched; this clone's copy of the module, never the branch's; HOS-627 fix
round 3: never a path main changed since the fork, or one the Official
manifest names under `cut:` at the head or at main's tip), low when none
is left, `(N inert file(s) left out)` added to the line
(`scripts/utils/risk_tier.py`, reading through git the AGENTS.md list and the unit
templates of the head judged and of main, HOS-618 and HOS-620) and prints
`Tier: <tier> (<reasons>)`, every reason escaped by `diff_review.label`, before its
approval or refusal line. Operator decision 2026-12-11, quoted in HOS-594: "High-risk
changes do not wait for him. They get the reinforced review (best eval config
plus per-finding verification plus /security-review) and one Telegram line
after the merge." HELM's reading, proposed by HELM in the HOS-594 brief: the
best eval config is the first round, astra-rules, the default; per-finding
verification is the `/code-review max` verdict at the head, until HOS-590
delivers its verifier agent; `/security-review` is the security record. Every
tier needs those already. A path set that cannot be read is high. The class,
printed as `Class: <class> (<reasons>)` right after `Tier:`, is the first of
these that applies (`risk_tier.review_class`):

* critical: the tier is high (computed on the non-inert paths, or forced high
  by a read failure), or a changed path is under `FAST_LANE_BARRED_PREFIXES`
  or equal to `FAST_LANE_BARRED_FILE`. It needs a `code_review` record at max
  and one thing more: a complete round at the head, among the trailing rounds
  that saw it, whose `config` is `opus-rules`, not failed, not partial
  (HOS-617), `rules` true, that read the whole branch: `scope` "whole branch",
  `base` and `diff_base` the fork point, as `review-branch.py <branch> --config
  opus-rules --full` records it; a round chained from an earlier round does
  not count.
* bounded: every changed path (at least one) is inert (HOS-627 fix round 3:
  the inert class is gone, so no branch merges without /code-review), or
  `risk_tier.eligible` with the inert paths skipped finds the change
  small (at most `FAST_LANE_MAX_LINES` added plus removed lines, at most
  `FAST_LANE_MAX_FILES` files, no binary, symlink, submodule or mode change).
  It needs a record at medium, high or max.
* standard: every other branch. It needs high or max.

A bounded branch whose store holds more than `FAST_LANE_MAX_ROUNDS`
non-failed rounds is standard; with `FAST_LANE_ON` False every branch that is
not critical is standard. The record's `level` is checked against the class
before its head, verdict, fork and policy, and a refusal that offers to
record a run again without a new run names the STORED level, so a run is
never recorded at a level it did not run at. A record whose verdict is
`incomplete` (a run stopped at its hard stop, step 7 of § 5 of
autonomous-work.md) refuses until a clean run replaces it. The suggested run
names the class's level (max, medium, high) and the whole range only; for
critical it names the critical paths in its note, never as targets after the
range (HOS-627 fix round 3, finding 6). `--notify-high-merge <branch>
--merge-sha <sha> --issue <id>` computes the tier again from the merge commit
(the diff from the merge base of its two parents to its second parent, as the
gate judged it) and, only when it is high, sends one line to the operator's
own sink (the A4 target below) naming the branch, the sha, the issue and the
reasons. It computes the tier over every changed path, inert ones included
(HOS-627): a notice errs toward sending, and the gate's class is not its
business. `--notify-review-stop <branch> --issue HOS-N --level <level>
--elapsed-min <m>` sends, to the same own-sink target, exactly `HEADING OS:
/code-review <level> of <branch> (<issue>) stopped at its hard stop twice,
after <m> min; the merge waits for your word.` (HOS-627, step 7 of § 5 of
autonomous-work.md).

There is no flag to skip the gate; a merge that must go
through without it is done by hand and said. The bare word `commit` is not
gated: it is sent before the review.

THE CLOSE (HOS-597), as HELM runs it with this script; written here because
this file ships wherever the gate does:

1. Relay `commit` into the yard's pane; the yard commits its staged tree.
2. `.venv/bin/python scripts/review-branch.py <branch> --intent-file <brief>`;
   the yard answers each finding FIX, CONTEST or ESCALATE.
3. Record the yard's `/security-review` verdict for the head:
   `review-branch.py --security <key> --head <sha> --security-verdict clean`.
4. Read the `Class:` line of `--check-merge` (HOS-627). Inert: no
   `/code-review`. Otherwise run `/code-review <level> --max-findings all
   <sha of main>...<head sha>` at the class's level (critical max, standard
   high, bounded medium), for critical with the critical paths after the
   range, inside the time bounds of step 7 of § 5 of autonomous-work.md, have
   the yard answer the findings graded important, write the note (run date,
   cap, findings and their answers) to a file, and record
   `review-branch.py --code-review <key> --head <sha> --code-review-level
   medium|high|max --code-review-verdict clean --elapsed-min <m> --agents <n>
   --findings-important <n> --findings-other <n> --note "$(cat <note file>)"`;
   a run stopped at its hard stop is recorded `incomplete`, which never
   passes. A new head needs steps 2 and 3
   again; for step 4, either a new run, or HELM's decision, written in the
   note, that the fix touches only the lines its findings named, recorded
   for the new head without a new run, at the level that run used (allowed
   only while the current class accepts that level; when the class has
   turned standard since a medium run, a new `/code-review high` run is
   needed). Never `clean` for a new head without one of the two, and never a
   level the run did not use.
5. Relay `commit, merge and delete <branch>` into HELM's own pane, in the
   background, and end the turn; read the `Merge approved:` line from the
   task's output. A `Merge NOT relayed` line after it voids it; after a
   `Merge relay outcome unknown` line step 6 decides.
6. On the merge sentence, however it arrived, run `--check-merge <branch>`
   immediately before merging. Any non-zero exit stops the merge. Read its
   `Tier:` and `Class:` lines; for class critical, run `review-branch.py <branch> --config
   opus-rules --full --intent-file <brief>` first (a whole-branch round:
   one chained from an earlier round does not count) and answer its findings as in step 2, then run
   `--check-merge` again. Its sha must
   equal the relay's approved sha when the relay printed one, and
   `git rev-parse refs/heads/<branch>` must still equal it. Then
   `git diff --name-only` in the main clone: when it names any file, stop
   before merging and post the named files on the issue, because the merged
   tree tested would not be the one committed; never stage or undo HELM's
   own edits to get past it, and never send it to the yard. Then
   `git diff --cached --name-only` in the main clone: when it names any
   file, stop the same way, posting the named files on the issue and staging
   or undoing nothing, because a merge over a staged index would test and
   commit HELM's own staged files as the merge (HOS-607). Then
   `git merge --no-ff --no-commit <that sha>`, never the branch name;
   `scripts/check-push-ratchets.py`. First `git rev-parse MERGE_HEAD`: when
   it fails or prints anything but the approved sha, run `git merge --abort`,
   post both shas on the issue and stop (HOS-607). Then
   `scripts/run-tests.py --staged` on the merged tree; when it or the
   ratchets fail, `git merge --abort` and stop. First `git rev-parse
   MERGE_HEAD` again: when it fails or prints anything but the approved sha,
   run `git merge --abort`, post both shas on the issue and stop (HOS-607).
   Then the merge commit. When the merged tree raises a ceiling of
   config/test-budget.json, its message carries the branch's
   `Test-Budget-Raise:` lines, copied from its commits. A commit-message
   hook's refusal is fixed in the message and the commit retried, never a
   reason to abort; a release-gate "do not yet agree" is retried after
   `git diff --cached`; any other refusal, or a third release-gate refusal,
   is `git merge --abort` and stop. Then the worktree removal and
   `git branch -d <branch>`.
7. After every merge, `--notify-high-merge <branch> --merge-sha <sha> --issue
   <id>`, the sha from `git rev-parse HEAD` right after the merge commit. It
   computes the tier over every changed path, inert ones included, and sends
   nothing for normal or low (HOS-627 fix round 3, finding 4: a branch whose
   only high paths were inert merged as low and sent no notice). Push stays
   the operator's.

A4 (HOS-432). Whenever this script stops with exit 5, 6 or 7, after printing
its reason, it sends one notice to the operator's own Telegram sink
(TELEGRAM_BRIDGE_OPERATOR_ID when set, else the first of NOTICE_TARGET_VARS):
`HEADING OS: the relay stopped before typing "<word>" into <pane>: <reason>.
Exit <code>.` Exit 2 (refused text, a yard, bad arguments) sends nothing.
`telegram_notify.notify` refuses any target that is not an own sink.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.utils import herdr_agent as HA  # noqa: E402
from scripts.utils.branch_review_store import (  # noqa: E402
    StoreMalformed, StoreUnreadable, check_rounds, coverage_problem, failed, open_blockers, partial, read_store,
    store_key, fork_point as shared_fork_point,
)
from scripts.utils.clone_guard import main_clone_path, require_main_clone  # noqa: E402
from scripts.utils.colors import GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils import telegram_notify  # noqa: E402
from scripts.utils.data_path import DataPathError, checkout_scratch_dir  # noqa: E402
from scripts.utils.diff_review import label  # noqa: E402
from scripts.utils.paths import DataRootError, load_env  # noqa: E402
from scripts.utils.risk_tier import (  # noqa: E402
    CLASS_LEVELS, CLASS_SUGGESTED, LANE_POLICY, changed_paths, inert_paths, manifest_cut_paths, read_context,
    review_class, tier,
)
from scripts.utils.yard_code import YARD_BRANCH  # noqa: E402

COMMIT_WORD = "commit"
# HOS-598: the branch is one name of the ONE yard alphabet, `yard_code.YARD_BRANCH`.
MERGE_SENTENCE = re.compile(rf"commit, merge and delete ({YARD_BRANCH})")
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PANE_PASSES = ("idle", "done")
POLL_S = 5
DEFAULT_TIMEOUT_S = 1800
UNREADABLE_NOTICE_S = 120
UNREADABLE_PREFIX = "input line unreadable"
NOTICE_TARGET_VARS = ("CHECKPOINT_TELEGRAM_TARGET", "OPS_RADAR_TELEGRAM_TARGET",
                      "ODIN_CADENCE_TELEGRAM_TARGET")
JOURNAL_REL = Path(".claude") / ".relay-journal.jsonl"
#: The reason `wait_until_ready` last stopped on (exit 6 or 7), for the A4 notice.
_wait_stop = {"reason": ""}
# HOS-597: the head the last passing merge_gate call approved, per branch; main()
# prints it before the send so HELM merges exactly that sha.
_approved_head: dict[str, str] = {}
# HOS-594: the risk tier merge_gate computed for each branch, (tier, reasons), for main() to print.
_tier: dict[str, tuple[str, list[str]]] = {}
#: HOS-594: the review configuration whose complete round at the head a high-risk branch also needs.
SECOND_CONFIG = "opus-rules"
# HOS-627: the review class merge_gate computed for each branch, (class, reasons), for main() to print.
_class: dict[str, tuple[str, list[str]]] = {}
# HOS-627: how many changed paths of each branch the tier left out as inert, for the `Tier:` line.
_inert_count: dict[str, int] = {}
#: HOS-625: the most non-failed review rounds a branch may hold and still stay inert or bounded (HOS-627).
FAST_LANE_MAX_ROUNDS = 2
#: HOS-627: the verdict of a /code-review run stopped at its hard stop; stored, and never satisfies the gate.
INCOMPLETE = "incomplete"
#: HOS-627: the levels `--notify-review-stop` names.
REVIEW_LEVELS = ("medium", "high", "max")


def _load_brief():
    """`scripts/herdr-brief.py` by path: its send and delivery check, not copies."""
    spec = importlib.util.spec_from_file_location("herdr_brief", ROOT / "scripts" / "herdr-brief.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def allowed(text: str) -> bool:
    return text == COMMIT_WORD or MERGE_SENTENCE.fullmatch(text) is not None


def _git_main(*args: str, text: bool = True) -> subprocess.CompletedProcess:
    """git in the relay's OWN main clone, never the cwd. Raises what main_clone_path and subprocess raise.

    `text=False` gives bytes, for output that may hold a path git cannot decode as UTF-8 (HOS-594).
    """
    return subprocess.run(["git", "-C", str(main_clone_path(ROOT)), *args],
                          capture_output=True, text=text, timeout=30)


def _git_main_bytes(*args: str) -> subprocess.CompletedProcess:
    """`_git_main` with bytes output, the runner `risk_tier.changed_paths` is given."""
    return _git_main(*args, text=False)


def branch_head(branch: str) -> str | None:
    """The sha `refs/heads/<branch>` points at in the relay's own main clone; None when no such branch exists.

    HOS-598 (K008): it handles nothing. A clone that cannot be resolved, a git
    that cannot run or times out, and a git that fails otherwise (any exit but
    0 and the 1 of `--verify --quiet` on a missing ref) raise, and the caller
    says which it was rather than "no such branch".

    Contract (M039, review round 11, finding 18): git-rev-parse(1) of git
    2.56.1, read 2026-12-12, says only that `--verify --quiet` exits "with
    non-zero status silently" for a name that is not a valid object. MEASURED
    2026-12-12 on git 2.56.1: exit 1 for a name that resolves to nothing, 128
    outside a repository.
    """
    proc = _git_main("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
    head = proc.stdout.strip()
    if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", head):
        return head
    if proc.returncode == 1:
        return None
    raise RuntimeError(f"git rev-parse exited {proc.returncode}: {proc.stderr.strip()[:300]}")


def fork_point(head: str) -> str | None:
    """The merge-base of `refs/heads/main` and `head` in the relay's own main clone.

    None when the two share no history (git exits 1 with nothing on either
    stream; review round 2, N10); raises when git cannot say.
    """
    return shared_fork_point(_git_main, head)


def merge_gate(branch: str) -> str | None:
    """None when `branch`'s current head may be merged, else which condition failed and the command that satisfies it.

    HOS-591. Passes only when, for the head `refs/heads/<branch>` points at now:
    the last round of the branch's review store whose `error` is null reviewed
    that head and is not partial (`partial`, HOS-617: no added line was cut;
    a round older than `truncated_added` must not be truncated), no blocking finding is open over all rounds,
    a `security` record names that same head with the verdict `clean`, and a
    `code_review` record names that same head with the verdict `clean` (HOS-597).
    HOS-598: the rounds counted must also cover that head from the fork point
    of main and the head, chained round to round, all with the review rules
    (`coverage_problem`); a finding HELM recorded as contested and checked no
    longer blocks, and one HELM recorded as fixed after reading the fix at a
    head (`--record ... --verdict fixed --helm-checked yes --head <sha>`) no
    longer blocks at that head, or at this one when the commits since leave the
    finding's file untouched, asked through `_git_main` (review rounds 8, 9 and
    13, I1; HOS-611). A missing, unreadable or malformed store is a refusal,
    never a pass. On a pass the approved head is kept in `_approved_head[branch]` for
    main() to print.
    HOS-627: the tier is computed on the changed paths `risk_tier.inert_paths` (this clone's copy, never the
    branch's) does not find inert, low when none is left; a tier forced high without reading paths stays high.
    The class (`risk_tier.review_class`, fork point to head) is kept in `_class[branch]`: critical needs a
    `code_review` record at max and the complete opus-rules round; bounded (an all-inert branch included,
    HOS-627 fix round 3) needs medium, high or max; standard high or max. A bounded branch whose store
    holds more than `FAST_LANE_MAX_ROUNDS` non-failed rounds is standard. A record
    must carry its `level`, the gate's fork point as `fork` and the current `LANE_POLICY` as `lane_policy`;
    one with the verdict `incomplete` (a run stopped at its hard stop) refuses.
    """
    _approved_head.pop(branch, None)
    _tier.pop(branch, None)
    _class.pop(branch, None)
    _inert_count.pop(branch, None)
    review_cmd = f".venv/bin/python scripts/review-branch.py {branch} --intent-file <brief>"
    try:
        head = branch_head(branch)
        fork = fork_point(head) if head is not None else None
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        # CloneGuardError and DataRootError are RuntimeErrors too.
        return (f"git could not answer for {branch} in the main clone ({type(exc).__name__}: {exc}), so its "
                f"head cannot be checked. Repair that first.")
    if head is None:
        return (f"no branch refs/heads/{branch} resolves in the main clone, so its head cannot be checked. "
                f"Give the full yard branch name, never a Herdr workspace id; if the branch was merged or "
                f"deleted meanwhile, there is nothing to merge.")
    if fork is None:
        return (f"{branch} at {head[:12]} shares no history with main, so no review round can cover it from a "
                f"fork point. It is not a yard branch of this repository; nothing is merged.")
    paths: list[str] = []
    inert: set[str] = set()
    try:
        # HOS-618: the templates of the head judged and of main's tip, so a unit main gained after the fork counts.
        # Review-branch round 1 (1:1): only the resolved sha is passed to git, never the name `refs/heads/main`;
        # a main that does not resolve makes the tier high.
        main_tip = branch_head("main")
        if main_tip is None:
            _tier[branch] = ("high", ["main's tip could not be read (refs/heads/main resolves to no commit in "
                                      "the main clone)"])
        else:
            paths = changed_paths(_git_main_bytes, fork, head)
            # HOS-627: the inert paths (comment-only .py changes, this clone's own risk_tier) are left out of the
            # tier; `inert_paths` turns every failure into "not inert", so nothing here is lighter on an error.
            inert, _ = inert_paths(_git_main_bytes, fork, head)
            inert &= set(paths)
            # HOS-627 fix round 3. Finding 2: inert is certified fork to head, but the merge lands on main's
            # tip, so a path main changed since the fork is never inert (a failure raises into the handler
            # below). Finding 3: a comment can be a `cut:` anchor of the Official manifest, so a path it names
            # at the head or at main's tip is never inert; a manifest that cannot be read leaves nothing inert.
            inert -= set(changed_paths(_git_main_bytes, fork, main_tip))
            if inert:
                try:
                    inert -= manifest_cut_paths(_git_main_bytes, [head, main_tip])
                except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
                    print(f"{YELLOW}herdr-relay: the Official manifest could not be read, so no path is left "
                          f"out as inert ({type(exc).__name__}: {exc}){RESET}", file=sys.stderr)
                    inert = set()
            rest = [p for p in paths if p not in inert]
            _inert_count[branch] = len(inert)
            if rest:
                _tier[branch] = tier(rest, git_run=_git_main_bytes, revs=[head, main_tip])
            else:
                # Review-branch round 1 (1:1): the reads `tier` makes still run, so an unreadable AGENTS.md or
                # unit template forces the tier high here too, and a forced high is critical however inert.
                _, _, unread = read_context(_git_main_bytes, [head, main_tip])
                _tier[branch] = (("high", unread) if unread else
                                 ("low", ["every changed path is inert" if paths else "no changed path"]))
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        # Fail toward the reinforced review: a tier that cannot be read is high.
        _tier[branch] = ("high", [f"the changed paths or the unit templates could not be read "
                                  f"({type(exc).__name__}: {exc})"])
    # HOS-627: the class from this clone's own risk_tier, fork point to head: a high tier (a forced one included)
    # is always critical, and `eligible` turns every git failure into standard with its reason. The round limit
    # is applied below, once the store is read.
    klass, class_why, focus = review_class(_git_main_bytes, fork, head, _tier[branch][0], _tier[branch][1],
                                           paths, inert)
    key = store_key(branch)
    security_cmd = (f".venv/bin/python scripts/review-branch.py --security {key} --head {head} "
                    f"--security-verdict clean")
    try:
        state = read_store(key)
    except (StoreUnreadable, ValueError, DataPathError, DataRootError) as exc:
        return f"the review store of {branch} cannot be read ({exc}). Repair it, then run: {review_cmd}"
    if state is None:
        return f"{branch} has no stored review. Run: {review_cmd}"
    try:
        rounds = check_rounds(state.get("rounds"))
        done = [r for r in rounds if not failed(r)]
        # HOS-625, HOS-627: a third non-failed round makes a bounded branch standard.
        if klass == "bounded" and len(done) > FAST_LANE_MAX_ROUNDS:
            klass, class_why = "standard", [f"{len(done)} non-failed review rounds, more than the "
                                            f"{FAST_LANE_MAX_ROUNDS} a bounded branch may hold"]
        _class[branch] = (klass, class_why)
        accepted = CLASS_LEVELS[klass]
        cr_level = CLASS_SUGGESTED.get(klass, "max")
        if not done:
            return f"{branch} has no completed review round. Run: {review_cmd}"
        last = done[-1]
        # HOS-598 review round 5 (D4): the fork first, so a branch that merged main is told to review whole.
        if last.get("base") != fork:
            return (f"the last completed review round of {branch} started at {str(last.get('base'))[:12]}, not at "
                    f"the fork point {fork[:12]} of main and the head. "
                    f"Run: {review_cmd} --full")
        if last.get("head") != head:
            return (f"the last completed review round of {branch} saw {str(last.get('head'))[:12]}, "
                    f"not the current head {head[:12]}. Run: {review_cmd}")
        # HOS-617: refused only when an added line was cut (`truncated_added`), or when the round is older
        # than that field and was cut at all; a cut removed or context line left every added line reviewed.
        if partial(last):
            return (f"the last completed review round of {branch} was partial: at least one added diff line "
                    f"longer than the size limit was cut (or the round predates the record of which kind was "
                    f"cut), and a rerun cuts it again. The yard shortens the line, or HELM reviews it by hand "
                    f"and decides, then run: {review_cmd}")
        gap = coverage_problem(rounds, head, fork)
        if gap is not None:
            return f"the review rounds of {branch} do not cover its head: {gap}. Run: {review_cmd} --full"
        try:
            # Review round 9 (I1 d), HOS-611: a fixed record is judged at this head, through this clone's git.
            still = open_blockers(rounds, head=head, repo=main_clone_path(ROOT), git_run=_git_main)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            # `open_blockers` keeps a fixed record open on any git failure; finding the main clone can still fail.
            return (f"cannot tell which blockers are open ({type(exc).__name__}: {exc}). "
                    f"Run: {review_cmd}")
        if still:
            # HOS-608 index 5: a fixed record never clears a finding with `ambiguous_paths`
            # (`fix_still_holds`), so name those by round:index and advise only the dismissing verdicts.
            # `open_blockers` returns the stored finding dicts themselves, so identity finds the address.
            where = {id(f): f"{rn}:{i}" for rn, r in enumerate(rounds, 1)
                     for i, f in enumerate(r.get("findings", []) or [], 1)}
            ambiguous = [where.get(id(f), "?") for f in still if f.get("ambiguous_paths")]
            amb_note = "".join(
                f" {a}: this finding names an ambiguous path, so a fixed record never clears it; record wrong, "
                f"intended or irrelevant with evidence." for a in ambiguous)
            return (f"{len(still)} blocking finding(s) are still open on {branch}.{amb_note} The yard fixes them, "
                    f"then run: {review_cmd}; or, for one the yard contested and HELM checked, run: "
                    f".venv/bin/python scripts/review-branch.py --record {key} <round:index> --answer CONTEST "
                    f"--verdict wrong|intended|irrelevant --helm-checked yes --note <evidence>; or, for one HELM "
                    f"read as fixed: .venv/bin/python scripts/review-branch.py --record {key} <round:index> --answer "
                    f"FIX --verdict fixed --helm-checked yes --head <the full sha of the head HELM read the fix "
                    f"at> --note <what HELM read> (round:index from --findings {key}; the record clears it at "
                    f"that head and at every later head whose commits leave the finding's file untouched)")
        sec = state.get("security")
        if not isinstance(sec, dict):
            return f"no /security-review verdict is recorded for {branch}. After reading it, run: {security_cmd}"
        if sec.get("head") != head:
            return (f"the recorded /security-review verdict of {branch} is for {str(sec.get('head'))[:12]}, "
                    f"not the current head {head[:12]}. After reading the new one, run: {security_cmd}")
        if sec.get("verdict") != "clean":
            return (f"the recorded /security-review verdict of {branch} at {head[:12]} is "
                    f"{sec.get('verdict')!r}, not 'clean'. Once it is clean, run: {security_cmd}")
        level, reasons = _tier[branch]
        critical = klass == "critical"
        # HOS-627 fix round 3 (findings 1 and 5): every class needs its /code-review record.
        refused = _code_review_problem(branch, key, head, fork, klass, class_why, accepted, cr_level, focus,
                                       state.get("code_review"))
        if refused is not None:
            return refused
        if critical:
            # HOS-594, HOS-627: the one requirement a critical branch adds: a complete round of the second
            # configuration, with the review rules, at this head among the trailing rounds that saw it,
            # that read the WHOLE branch: scope "whole branch" with base and diff_base the fork point, as
            # `--full` records it. A round chained from an earlier round read only the fix since that
            # round, so it does not count (/code-review max of 9ca2bb05, finding 0).
            trailing = []
            for r in reversed(rounds):
                if r.get("head") != head:
                    break
                trailing.append(r)
            second = [r for r in trailing if not failed(r) and (r.get("config") or "") == SECOND_CONFIG
                      and not partial(r) and r.get("rules") is True
                      and r.get("scope") == "whole branch" and r.get("base") == fork
                      and r.get("diff_base") == fork]
            if not second:
                return (f"critical branch ({shown(class_why)}; tier {level}: {shown(reasons)}): it needs a "
                        f"complete {SECOND_CONFIG} round of the whole branch from the fork point {fork[:12]} at "
                        f"the head {head[:12]}; run .venv/bin/python scripts/review-branch.py {branch} --config "
                        f"{SECOND_CONFIG} --full --intent-file <brief>, then answer its findings")
    except (StoreMalformed, TypeError, KeyError, AttributeError) as exc:
        return f"the review store of {branch} is malformed ({type(exc).__name__}: {exc}). Run: {review_cmd}"
    _approved_head[branch] = head
    return None


def _code_review_problem(branch: str, key: str, head: str, fork: str, klass: str, class_why: list[str],
                         accepted: tuple[str, ...], cr_level: str, focus: list[str], cr: object) -> str | None:
    """None when the `code_review` record `cr` satisfies class `klass` at `head`, else the refusal (HOS-597, HOS-625,
    HOS-627). `accepted` are the levels the class takes, `cr_level` the one the gate suggests, `focus` the critical
    paths the suggested run's note names (fix round 3, finding 6: never as targets, which may narrow the run)."""
    cr_cmd = (f".venv/bin/python scripts/review-branch.py --code-review {key} --head {head} "
              f"--code-review-level {cr_level} --code-review-verdict clean --elapsed-min <m> --agents <n> "
              f"--findings-important <n> --findings-other <n> [--tokens <n>] --note \"$(cat <note file>)\"")
    # HOS-627 fix round 3 (finding 6): the whole range only, since a path after it may narrow the run to those
    # files; the critical paths are named in the note text. A path may hold a control character (HOS-618).
    focus_note = (f"; its focus, named here and not as targets: {', '.join(label(p) for p in focus)}"
                  if focus else "")
    cr_run = (f"/code-review {cr_level} --max-findings all <sha of main>...{head} (main's sha from `git "
              f"rev-parse main` in the main clone at the time of the run{focus_note}; "
              f"a finding graded important, which {branch} introduced or made reachable, goes to the yard even on a "
              f"line {branch} did not change; one graded pre_existing is recorded on the issue and left on a "
              f"separate open issue or the deferred fix yard's issue, where the merge does not close it)")
    cr_when = ("clean when every finding relayed to the yard is fixed on this head or contested with "
               "evidence; findings recorded as pre_existing do not block it; the note gives the run date, "
               "the --max-findings cap used, the findings count and how each was answered")
    need = " or ".join(accepted)
    if not isinstance(cr, dict):
        return (f"no /code-review {cr_level} verdict is recorded for {branch} (class {klass}: {shown(class_why)}). "
                f"After running {cr_run} and answering its findings ({cr_when}), run: {cr_cmd}")
    recorded = cr.get("level")
    # HOS-627: a run stopped at its hard stop is stored, and refuses until a clean run replaces it.
    if cr.get("verdict") == INCOMPLETE:
        return (f"the recorded /code-review {recorded} run of {branch} at {str(cr.get('head'))[:12]} stopped at its "
                f"hard stop (incomplete); run it again per step 7 of § 5 of autonomous-work.md, and after a second "
                f"stop the merge waits for the operator's word")
    # HOS-625 /code-review max of 633d9f63, finding 1: the level is checked against the CURRENT class before
    # the head, verdict, fork and policy, and a re-record offered without a new run carries the STORED level,
    # so a medium run on a branch that has since turned standard is never re-recorded at another level.
    if recorded is None:
        # Records made before the level was a field: the gate then accepted only `/code-review max` (HOS-597).
        # Review-branch round 2 (2:1): a re-record without a new run is offered only for the head and the clean
        # verdict the stored record names; a record for another head, or not clean, needs a new run.
        if cr.get("head") == head and cr.get("verdict") == "clean":
            return (f"the recorded /code-review verdict of {branch} at {head[:12]} has no level (it was "
                    f"recorded before the level was a field, when the gate accepted only a /code-review max "
                    f"run). If that run was /code-review max, record it again with its level: "
                    f"{cr_cmd.replace(f'--code-review-level {cr_level}', '--code-review-level max')}; "
                    f"otherwise after {cr_run} ({cr_when}), run: {cr_cmd}")
        return (f"the recorded /code-review verdict of {branch} has no level and is for "
                f"{str(cr.get('head'))[:12]} with the verdict {cr.get('verdict')!r}, not a clean one for the "
                f"current head {head[:12]}, so it cannot be recorded again. After a new {cr_run} ({cr_when}), "
                f"run: {cr_cmd}")
    if recorded not in accepted:
        return (f"the recorded /code-review level of {branch} is {recorded!r}, and a {klass} branch "
                f"({shown(class_why)}) needs {need}, so that run cannot be recorded again. After a new "
                f"{cr_run} ({cr_when}), run: {cr_cmd}")
    same_run_cmd = cr_cmd.replace(f"--code-review-level {cr_level}", f"--code-review-level {recorded}")
    if cr.get("head") != head:
        return (f"the recorded /code-review verdict of {branch} is for {str(cr.get('head'))[:12]}, "
                f"not the current head {head[:12]}. After {cr_run}, run: {cr_cmd}; or, only when the fix "
                f"since that head touches only the lines its findings named, HELM's decision that it needs "
                f"no new run, written in the note ({cr_when}), record the same run at its level "
                f"{recorded}: {same_run_cmd}")
    if cr.get("verdict") != "clean":
        return (f"the recorded /code-review verdict of {branch} at {head[:12]} is "
                f"{cr.get('verdict')!r}, not 'clean'. Once the findings of that /code-review {recorded} run "
                f"are answered ({cr_when}), run: {same_run_cmd}")
    if cr.get("fork") != fork:
        return (f"the recorded /code-review verdict of {branch} was made against the fork point "
                f"{str(cr.get('fork'))[:12]}, not {fork[:12]}. After {cr_run} ({cr_when}), run: {cr_cmd}")
    if cr.get("lane_policy") != LANE_POLICY:
        return (f"the recorded /code-review verdict of {branch} was made under lane policy "
                f"{cr.get('lane_policy')!r}, not the current {LANE_POLICY}. Record the same run again at its "
                f"level {recorded}: {same_run_cmd}")
    return None


def shown(reasons: list[str]) -> str:
    """The tier's reasons joined for a terminal or a Telegram line, each through `diff_review.label` (HOS-618, w323 nit 3).

    A reason carries a path, or git's stderr about one, and a path may hold a
    control character or a byte that is not UTF-8.
    """
    return "; ".join(label(r) for r in reasons)


def print_tier(branch: str) -> None:
    """HOS-594: `Tier: <tier> (<reasons>)` on stdout, flushed, when merge_gate computed one for `branch`, with
    "(N inert file(s) left out)" when the tier left any out (HOS-627); then `Class: <class> (<reasons>)` when
    merge_gate set one."""
    found = _tier.get(branch)
    if found is not None:
        left = _inert_count.get(branch, 0)
        print(f"Tier: {found[0]} ({shown(found[1])})" + (f" ({left} inert file(s) left out)" if left else ""),
              flush=True)
    # HOS-627: the class right after, only when merge_gate got far enough to set it.
    found = _class.get(branch)
    if found is not None:
        print(f"Class: {found[0]} ({shown(found[1])})", flush=True)


def refuse_merge(branch: str, reason: str) -> int:
    """HELM's own refusal: red on stderr, nothing typed, no Telegram notice, exit 8."""
    print_tier(branch)
    print(f"{RED}herdr-relay: REFUSED the merge of {branch}: {reason} Nothing sent.{RESET}", file=sys.stderr)
    return 8


def journal_path() -> Path:
    """HELM's relay journal, in the main clone of the relay's OWN checkout, never the cwd."""
    return main_clone_path(ROOT) / JOURNAL_REL


def append_journal(record: dict) -> None:
    """One JSON line by one `os.write` on an O_APPEND file, as `_record_release` does.

    Raises OSError when the file cannot be written or the write comes back
    short; the caller decides what that means.
    """
    blob = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(journal_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(fd, blob)
    finally:
        os.close(fd)
    if written != len(blob):
        raise OSError(f"relay journal wrote {written} of {len(blob)} bytes")


def pane_session(pane: str) -> str | None:
    """The Claude session id herdr reports for `pane`, None when it cannot be told.

    From `herdr agent list`: each agent carries `pane_id` and
    `agent_session: {"kind": "id", "value": <uuid>}`, and the value names the
    session's transcript file (MEASURED 2026-11-01 on this yard's own pane).
    """
    try:
        found = HA.agents()
    except HA.HerdrUnavailable as exc:
        print(f"{RED}herdr-relay: agent list unreadable: {exc}{RESET}", file=sys.stderr)
        return None
    for agent in found:
        if agent.get("pane_id") != pane:
            continue
        session = agent.get("agent_session")
        if isinstance(session, dict) and session.get("kind") == "id":
            value = session.get("value")
            if isinstance(value, str) and SESSION_ID.fullmatch(value):
                return value
        return None
    return None


def not_ready(pane: str) -> str | None:
    """None when the pane may receive the word, else why not. Raises PaneGone."""
    try:
        status = HA.pane_status(pane)
    except HA.HerdrUnavailable as exc:
        return f"pane status unreadable: {exc}"
    if status not in PANE_PASSES:
        return f"pane {pane} is {status}"
    try:
        typed = HA.read_input_line(pane)
    except Exception as exc:  # any failure to read means "not known empty"
        return f"input line unreadable: {type(exc).__name__}: {exc}"
    if typed:
        return "text typed but not sent in the input line"
    return None


def notice_unreadable(pane: str) -> None:
    """Snapshot the screen, say so on stdout, and send one self-notification.

    Every failure is reported in red on stderr and the wait goes on.
    """
    snapshot = None
    try:
        text = HA.screen_text(pane)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = checkout_scratch_dir() / f"relay-unreadable-{pane}-{stamp}.txt"
        path.write_text(text, encoding="utf-8")
        snapshot = path
    except Exception as exc:  # noqa: BLE001 - a missed snapshot never stops the wait
        print(f"{RED}herdr-relay: the screen snapshot could not be saved "
              f"({type(exc).__name__}: {exc}).{RESET}", file=sys.stderr)
    print(f"{YELLOW}herdr-relay: still waiting after 120 s: the input line of {pane} "
          f"cannot be seen. Snapshot: {snapshot if snapshot else 'not saved'}.{RESET}",
          flush=True)
    # HOS-618 (w323 finding 6): the same own sink as every other relay notice.
    target = operator_target("notice")
    if not target:
        return
    # HOS-620: the target is checked against telegram_notify's own-sink allowlist before the send.
    try:
        own = telegram_notify._normalise(target) in telegram_notify.own_targets()
    except Exception as exc:  # noqa: BLE001 - an allowlist that cannot be read sends nothing
        print(f"{RED}herdr-relay: the own-sink allowlist could not be read ({type(exc).__name__}: {exc}), "
              f"so no notice was sent.{RESET}", file=sys.stderr)
        return
    if not own:
        print(f"{RED}herdr-relay: REFUSED. The notice target is not one of the operator's own sinks "
              f"(telegram_notify.own_targets()), so no notice was sent.{RESET}", file=sys.stderr)
        return
    message = (f"HEADING OS: the relay has waited 2 minutes to type a word into {pane} and "
               f"cannot see its input line. It keeps waiting; a new message in that terminal "
               f"may redraw the screen (not measured).")
    try:
        sent = telegram_notify.notify(target, message)
    except Exception as exc:  # noqa: BLE001 - notify reaches load_env, which can raise
        print(f"{RED}herdr-relay: the Telegram notice failed "
              f"({type(exc).__name__}: {exc}).{RESET}", file=sys.stderr)
        return
    if not sent:
        print(f"{RED}herdr-relay: the Telegram notice was not sent (see the telegram_notify "
              f"log line).{RESET}", file=sys.stderr)


def operator_target(what: str) -> str:
    """The operator's own sink: TELEGRAM_BRIDGE_OPERATOR_ID when set, else the first of NOTICE_TARGET_VARS.

    Loads `.env` first; "" (said in red on stderr) when none is set.
    `telegram_notify.notify` still refuses any target that is not an own sink.
    """
    try:
        load_env()
    except Exception as exc:  # noqa: BLE001 - the target may already be in the environment
        print(f"{RED}herdr-relay: .env not loaded for the {what} ({exc}).{RESET}", file=sys.stderr)
    target = os.environ.get("TELEGRAM_BRIDGE_OPERATOR_ID", "").strip() or next(
        (os.environ[var].strip() for var in NOTICE_TARGET_VARS if os.environ.get(var, "").strip()), "")
    if not target:
        print(f"{RED}herdr-relay: no Telegram target is set, so no {what} was sent.{RESET}", file=sys.stderr)
    return target


#: Telegram caps a message at 4096 characters; the reasons are cut to fit below it.
NOTICE_REASONS_MAX = 3000


def notify_high_merge(branch: str, sha: str, issue: str) -> int:
    """HOS-594, step 9.8 of section 5 (step 7 of THE CLOSE): one line to the operator's own sink after a high-risk merge.

    The tier is computed the way the merge gate computed it: from the paths
    the branch changed since its fork point, the diff from the merge base of
    the merge commit's two parents to its second parent (review-branch round 1,
    1:2: `<sha>^1..<sha>` could differ from what the gate judged), against
    the AGENTS.md lists and the unit templates of both parents, read through git. Normal or low: says so and
    sends nothing, exit 0. High: sends `HEADING OS: high-risk merge ...`, exit
    0 when sent, 3 when not. Exit 2 when `sha` is not a commit with exactly two
    parents in the main clone. Exit 3, nothing sent, when git cannot verify the
    sha or read the paths, or cannot read AGENTS.md or a unit template at
    either parent while no path is high on what did read (review-branch round
    1, 1:1, and HOS-620: a false notice is worse than none; `tier(strict=True)`
    raises only then). A branch high on its own paths gets its notice, the read
    failures named among the reasons.
    """
    def cannot(what: str, exc: BaseException | str) -> int:
        cause = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
        print(f"{RED}herdr-relay: {what} ({cause}). Nothing sent.{RESET}", file=sys.stderr)
        return 3

    try:
        proc = _git_main("rev-list", "--parents", "-n", "1", f"{sha}^{{commit}}", "--")
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return cannot(f"git could not verify {sha}", exc)
    if proc.returncode != 0:
        return cannot(f"git could not verify {sha}", f"exit {proc.returncode}: {proc.stderr.strip()[:300]}")
    ids = proc.stdout.split()
    if not ids or ids[0] != sha or not all(re.fullmatch(r"[0-9a-f]{40}", i) for i in ids):
        return cannot(f"git did not answer for {sha} as expected", repr(proc.stdout.strip()[:300]))
    if len(ids) != 3:
        print(f"{RED}herdr-relay: REFUSED. {sha} has {len(ids) - 1} parent(s), not the two of a merge commit. "
              f"Nothing sent.{RESET}", file=sys.stderr)
        return 2
    first, second = ids[1], ids[2]
    try:
        base = _git_main("merge-base", first, second)
        fork = base.stdout.strip()
        if base.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", fork):
            return cannot(f"git found no merge base of {first[:12]} and {second[:12]}",
                          f"exit {base.returncode}: {base.stderr.strip()[:300]}")
        paths = changed_paths(_git_main_bytes, fork, second)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return cannot(f"the changed paths of {branch} could not be read", exc)
    try:
        # HOS-618: the templates of the tree the gate judged, the second parent, and of main before the merge.
        # HOS-620: strict, so a read failure on a branch high on nothing else raises instead of a false notice.
        level, reasons = tier(paths, git_run=_git_main_bytes, revs=[second, first], strict=True)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        # HOS-618 (w323 finding 5): PermissionError is an OSError; a tier that cannot be computed sends nothing.
        return cannot(f"the risk tier of {branch} could not be computed", exc)
    print(f"Tier: {level} ({shown(reasons)})", flush=True)
    if level != "high":
        print(f"herdr-relay: {branch} merged at {sha} is {level}; no notice is sent.", flush=True)
        return 0
    why = shown(reasons)
    if len(why) > NOTICE_REASONS_MAX:
        why = why[:NOTICE_REASONS_MAX] + f" ... ({len(reasons)} reasons in all)"
    target = operator_target("high-risk merge notice")
    if not target:
        return 3
    message = f"HEADING OS: high-risk merge of {branch} at {sha} ({issue}): {why}."
    try:
        sent = telegram_notify.notify(target, message)
    except Exception as exc:  # noqa: BLE001 - notify reaches load_env, which can raise
        print(f"{RED}herdr-relay: the high-risk merge notice failed ({type(exc).__name__}: {exc}).{RESET}",
              file=sys.stderr)
        return 3
    if not sent:
        print(f"{RED}herdr-relay: the high-risk merge notice was not sent (see the telegram_notify "
              f"log line).{RESET}", file=sys.stderr)
        return 3
    print(f"herdr-relay: high-risk merge notice sent for {branch} at {sha}.", flush=True)
    return 0


def notify_review_stop(branch: str, issue: str, level: str, elapsed: str) -> int:
    """HOS-627, step 7 of § 5: one line to the operator's own sink when a /code-review stopped at its hard stop
    twice. 0 sent, 3 not sent; the caller has checked the arguments (exit 2)."""
    target = operator_target("review stop notice")
    if not target:
        return 3
    message = (f"HEADING OS: /code-review {level} of {branch} ({issue}) stopped at its hard stop twice, after "
               f"{elapsed} min; the merge waits for your word.")
    try:
        sent = telegram_notify.notify(target, message)
    except Exception as exc:  # noqa: BLE001 - notify reaches load_env, which can raise
        print(f"{RED}herdr-relay: the review stop notice failed ({type(exc).__name__}: {exc}).{RESET}",
              file=sys.stderr)
        return 3
    if not sent:
        print(f"{RED}herdr-relay: the review stop notice was not sent (see the telegram_notify log line).{RESET}",
              file=sys.stderr)
        return 3
    print(f"herdr-relay: review stop notice sent for {branch}.", flush=True)
    return 0


def notice_stopped(word: str, pane: str, reason: str, code: int) -> None:
    """A4 (HOS-432): one self-notification that the relay stopped before typing (exit 5, 6, 7).

    Every failure is reported in red on stderr; the exit code stays the caller's.
    """
    target = operator_target("stop notice")
    if not target:
        return
    message = (f'HEADING OS: the relay stopped before typing "{word}" into {pane}: '
               f"{reason.rstrip('.')}. Exit {code}.")
    try:
        sent = telegram_notify.notify(target, message)
    except Exception as exc:  # noqa: BLE001 - notify reaches load_env, which can raise
        print(f"{RED}herdr-relay: the stop notice failed ({type(exc).__name__}: {exc}).{RESET}",
              file=sys.stderr)
        return
    if not sent:
        print(f"{RED}herdr-relay: the stop notice was not sent (see the telegram_notify "
              f"log line).{RESET}", file=sys.stderr)


def wait_until_ready(pane: str, timeout_s: float) -> int:
    """0 when ready, 6 on timeout, 7 when the pane is gone.

    Prints a waiting line each time the reason changes. When every reason for
    UNREADABLE_NOTICE_S without a break has been an unreadable input line (the
    category, whatever the exception text), it calls `notice_unreadable` once
    per run: a screen snapshot in the checkout scratch, one stdout line, one
    self-notification. Any other reason resets the count. It never types then.
    """
    deadline = time.monotonic() + timeout_s
    last = None
    unreadable_since = None
    notified = False
    while True:
        try:
            reason = not_ready(pane)
        except HA.PaneGone:
            _wait_stop["reason"] = f"pane {pane} is gone. Nothing sent."
            print(f"{RED}herdr-relay: {_wait_stop['reason']}{RESET}", file=sys.stderr)
            return 7
        if reason is None:
            return 0
        if reason != last:
            print(f"{YELLOW}waiting: {reason}{RESET}", flush=True)
            last = reason
        now = time.monotonic()
        if reason.startswith(UNREADABLE_PREFIX):
            if unreadable_since is None:
                unreadable_since = now
            if not notified and now - unreadable_since >= UNREADABLE_NOTICE_S:
                notified = True
                notice_unreadable(pane)
        else:
            unreadable_since = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _wait_stop["reason"] = f"still not ready after {int(timeout_s)}s ({reason}). Nothing sent."
            print(f"{RED}herdr-relay: {_wait_stop['reason']}{RESET}", file=sys.stderr)
            return 6
        time.sleep(min(POLL_S, remaining))


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="herdr-relay.py",
        description="Relay `commit` or `commit, merge and delete <branch>` into a pane "
                    "once its agent is idle and its input line is empty.")
    parser.add_argument("pane", nargs="?", help=("Herdr TUI pane id (e.g. w37:p1) or herdr-core "
                                                 "terminal (e.g. t4)"))
    parser.add_argument("text", nargs="?",
                        help="`commit` or `commit, merge and delete <branch>` (the full yard branch name)")
    parser.add_argument("--check-merge", metavar="BRANCH", default=None,
                        help="run only the merge gate for BRANCH (the full yard branch name) and print the "
                             "approved head; types nothing, takes no pane or text")
    parser.add_argument("--notify-high-merge", metavar="BRANCH", default=None,
                        help="after the merge: when the merge commit --merge-sha is high-risk, send one line "
                             "to the operator's own sink naming BRANCH, the sha, the reasons and --issue")
    parser.add_argument("--notify-review-stop", metavar="BRANCH", default=None,
                        help="when /code-review of BRANCH stopped at its hard stop twice: send one line to the "
                             "operator's own sink naming BRANCH, --issue, --level and --elapsed-min (HOS-627)")
    parser.add_argument("--merge-sha", default=None, help="with --notify-high-merge: the merge commit's full sha")
    parser.add_argument("--issue", default=None,
                        help="with --notify-high-merge or --notify-review-stop: the issue id, e.g. HOS-12")
    parser.add_argument("--level", default=None, help="with --notify-review-stop: medium, high or max")
    parser.add_argument("--elapsed-min", default=None,
                        help="with --notify-review-stop: the minutes the second run took, a number >= 0")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help=f"seconds to wait for the pane (default {DEFAULT_TIMEOUT_S})")
    parser.add_argument("--projects-root", default=None,
                        help="where Claude Code writes transcripts (default ~/.claude/projects)")
    # Intermixed: with both positionals optional, plain parse_args() took
    # `<pane> --timeout 600 commit` as one positional before the option and
    # refused the text after it (HOS-597 round 6).
    args = parser.parse_intermixed_args()

    if os.environ.get("HEADING_OS_YARD"):
        print(f"{RED}herdr-relay: REFUSED. This session carries HEADING_OS_YARD; only HELM "
              f"relays. Nothing sent.{RESET}", file=sys.stderr)
        return 2

    if args.notify_review_stop is not None:
        def bad(what: str) -> int:
            print(f"{RED}herdr-relay: REFUSED. {what} Nothing sent.{RESET}", file=sys.stderr)
            return 2
        if (args.pane is not None or args.text is not None or args.check_merge is not None
                or args.notify_high_merge is not None or args.merge_sha is not None):
            return bad("--notify-review-stop takes no pane, text, --check-merge, --notify-high-merge or --merge-sha.")
        if not MERGE_SENTENCE.fullmatch(f"commit, merge and delete {args.notify_review_stop}"):
            return bad(f"{args.notify_review_stop!r} is not a yard branch name.")
        if not re.fullmatch(r"HOS-[0-9]+", args.issue or ""):
            return bad("--issue needs HOS-<digits>, such as HOS-12.")
        if args.level not in REVIEW_LEVELS:
            return bad(f"--level needs one of {', '.join(REVIEW_LEVELS)}.")
        try:
            elapsed = float(args.elapsed_min)
        except (TypeError, ValueError):
            elapsed = -1.0
        if not math.isfinite(elapsed) or elapsed < 0:
            return bad("--elapsed-min needs a number >= 0.")
        require_main_clone(__file__)
        return notify_review_stop(args.notify_review_stop, args.issue, args.level, f"{elapsed:g}")

    if args.notify_high_merge is not None:
        if (args.pane is not None or args.text is not None or args.check_merge is not None
                or args.level is not None or args.elapsed_min is not None):
            print(f"{RED}herdr-relay: REFUSED. --notify-high-merge takes no pane, text, --check-merge, --level or "
                  f"--elapsed-min. "
                  f"Nothing sent.{RESET}", file=sys.stderr)
            return 2
        if not MERGE_SENTENCE.fullmatch(f"commit, merge and delete {args.notify_high_merge}"):
            print(f"{RED}herdr-relay: REFUSED. {args.notify_high_merge!r} is not a yard branch name. "
                  f"Nothing sent.{RESET}", file=sys.stderr)
            return 2
        if not re.fullmatch(r"[0-9a-f]{40}", args.merge_sha or ""):
            print(f"{RED}herdr-relay: REFUSED. --merge-sha needs a full 40-hex sha. Nothing sent.{RESET}",
                  file=sys.stderr)
            return 2
        if not re.fullmatch(r"[A-Z]+-[0-9]+", args.issue or ""):
            print(f"{RED}herdr-relay: REFUSED. --issue needs an issue id such as HOS-12. Nothing sent.{RESET}",
                  file=sys.stderr)
            return 2
        require_main_clone(__file__)
        return notify_high_merge(args.notify_high_merge, args.merge_sha, args.issue)

    if args.check_merge is not None:
        # HOS-597: the merge gate alone, for a merge sentence that reached HELM
        # with no relay's approval line (the operator typed it). Reads the
        # review store and git only; types nothing and sends no notice.
        if args.pane is not None or args.text is not None:
            print(f"{RED}herdr-relay: REFUSED. --check-merge takes no pane or text. Nothing sent.{RESET}",
                  file=sys.stderr)
            return 2
        if not MERGE_SENTENCE.fullmatch(f"commit, merge and delete {args.check_merge}"):
            print(f"{RED}herdr-relay: REFUSED. {args.check_merge!r} is not a yard branch name the merge "
                  f"sentence can carry. Nothing sent.{RESET}", file=sys.stderr)
            return 2
        require_main_clone(__file__)
        reason = merge_gate(args.check_merge)
        if reason is not None:
            return refuse_merge(args.check_merge, reason)
        print_tier(args.check_merge)
        print(f"Merge approved: {args.check_merge} at {_approved_head[args.check_merge]}", flush=True)
        return 0

    if args.pane is None or args.text is None:
        print(f"{RED}herdr-relay: REFUSED. A relay needs a pane and a text. Nothing sent.{RESET}",
              file=sys.stderr)
        return 2

    if not allowed(args.text):
        print(f"{RED}herdr-relay: REFUSED. Only `{COMMIT_WORD}` or `commit, merge and delete "
              f"<branch>` (the full yard branch name) is relayed; a brief goes through "
              f"scripts/herdr-brief.py.{RESET}",
              file=sys.stderr)
        return 2

    def stopped(code: int, reason: str) -> int:
        """Print why the relay stops, send the A4 notice, return the exit code (5, 6 or 7)."""
        print(f"{RED}herdr-relay: {reason}{RESET}", file=sys.stderr)
        notice_stopped(args.text, args.pane, reason, code)
        return code

    require_main_clone(__file__)
    merge = MERGE_SENTENCE.fullmatch(args.text)
    branch = merge.group(1) if merge else None
    if branch is not None:
        # HOS-591, first check: a doomed relay fails at once, before the wait.
        reason = merge_gate(branch)
        if reason is not None:
            return refuse_merge(branch, reason)
    brief = _load_brief()
    core = HA.backend_for(args.pane) == "core"
    if core:
        bad = next((ch for ch in args.text if ch not in HA.TYPEABLE_CHARS), None)
        if bad is not None:
            print(f"{RED}herdr-relay: REFUSED. herdr-core cannot type {bad!r}; nothing "
                  f"sent.{RESET}", file=sys.stderr)
            return 2

    checkout = brief.checkout_for_pane(args.pane, brief.herdr_workspaces())
    if core and (checkout is None or not HA.is_claude_terminal(args.pane)):
        return stopped(5, f"{args.pane} is not a Claude session in a checkout "
                          f"(herdr-core). Nothing sent.")
    if checkout is None:
        return stopped(5, f"REFUSED. herdr reports no workspace owning {args.pane}, "
                          f"so delivery cannot be verified.")
    projects_root = Path(args.projects_root) if args.projects_root else None
    target = brief.target_dir(checkout, projects_root)
    if target is None:
        return stopped(5, f"REFUSED. No transcript directory for {checkout} on this "
                          f"platform, so delivery cannot be verified.")

    # Sender and address are checked BEFORE the wait below: a relay that cannot
    # journal refuses at once rather than after up to `--timeout` seconds.
    sender = address = None
    if core:
        sender = os.environ.get("HC_TERMINAL_ID")
        if not sender:
            return stopped(5, "REFUSED. HC_TERMINAL_ID is not set, so the relay "
                              "journal cannot name the sender. Nothing sent.")
        try:
            address = HA._hc_get(args.pane).get("address")
        except (HA.PaneGone, HA.HerdrUnavailable) as exc:
            return stopped(5, f"REFUSED. hc get {args.pane} failed "
                              f"({type(exc).__name__}: {exc}). Nothing sent.")
        if not isinstance(address, str) or not address:
            return stopped(5, f"REFUSED. hc get {args.pane} carries no address. Nothing sent.")

    # HOS-408: the last readiness check and the send happen under the pane's
    # shared input lock, which herdr-brief.py takes too (the Telegram bridge
    # no longer types, HOS-432). Held from here until the process exits, which
    # releases it; a lock another typist holds means wait and check again.
    lock = HA.input_lock(args.pane)
    deadline = time.monotonic() + args.timeout
    while True:
        status = wait_until_ready(args.pane, max(1.0, deadline - time.monotonic()))
        if status != 0:
            notice_stopped(args.text, args.pane, _wait_stop["reason"] or "not ready", status)
            return status
        if lock.__enter__():
            if branch is not None:
                # HOS-591, second check, under the input lock: the head may have moved
                # during the wait, and is checked against its own record. HOS-597: it
                # runs BEFORE the last readiness check, so git time spent here cannot
                # sit between that check and the send; not ready after it, the loop
                # waits again.
                reason = merge_gate(branch)
                if reason is not None:
                    return refuse_merge(branch, reason)
            try:
                again = not_ready(args.pane)
            except HA.PaneGone:
                return stopped(7, f"pane {args.pane} is gone. Nothing sent.")
            if again is None:
                break
            lock.__exit__()
        if time.monotonic() >= deadline:
            return stopped(6, f"the pane's input lock or readiness never held together "
                              f"within {int(args.timeout)}s. Nothing sent.")
        time.sleep(POLL_S)

    entry = None
    if core:
        entry = {"id": uuid.uuid4().hex,
                 "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                 "sender": sender, "target": address, "text": args.text}
        # `hc keys` types the word untagged (HOS-385, MEASURED 2026-11-19): the
        # user record is the plain one, as under the TUI.
        token = '"content":' + json.dumps(args.text)
    else:
        # The user record carries the text as `"content":"<text>"` (MEASURED
        # 2026-11-01 in this yard's own transcript).
        token = f'"content":{json.dumps(args.text)}'
    root = projects_root or target.parent
    # Confirm in the ADDRESSED session's transcript only: another session sharing
    # the checkout can receive the same bare word (HOS-296 review).
    session = None if core else pane_session(args.pane)
    if session is None and not core:
        return stopped(5, f"REFUSED. herdr reports no session id for {args.pane}, so "
                          f"delivery could not be confirmed in that session's transcript. "
                          f"Nothing sent.")
    since = brief.transcript_sizes(root)
    # A transcript missing from `since` would be read from byte 0, where an older
    # record with the same word proves nothing: refuse rather than verify falsely.
    unsized = [p for p in brief.transcripts(target) if p not in since]
    if unsized:
        return stopped(5, f"REFUSED. Could not size {len(unsized)} transcript(s) in "
                          f"{target.name} before sending, so delivery could not be told from "
                          f"an older record. Nothing sent.")
    if branch is not None:
        # HOS-597: the gate's approval binds the merge only through this sha; HELM
        # merges it and refuses when refs/heads/<branch> no longer points at it.
        approved = _approved_head.get(branch)
        if approved is None:
            return refuse_merge(branch, "the merge gate kept no approved head, so the merge cannot be bound "
                                        "to a reviewed sha.")
        # Flushed: run in the background, stdout is block-buffered and the line
        # would reach the output file only at exit, after HELM's merge turn opened.
        print_tier(branch)
        print(f"Merge approved: {branch} at {approved}", flush=True)

    def void(code: int) -> int:
        """After the approval line, a send that did not happen voids it, said on stdout beside it."""
        if branch is not None:
            print(f"Merge NOT relayed: {branch}; the approval above is void.", flush=True)
        return code

    typing = False
    try:
        if entry is not None:
            try:
                append_journal(entry)
            except OSError as exc:
                return void(stopped(5, f"REFUSED. The relay journal could not be written "
                                       f"({exc}). Nothing sent."))
        typing = True
        if core:
            try:
                result = HA.type_text(args.pane, args.text)
            except (HA.HerdrUnavailable, ValueError) as exc:
                print(f"{RED}herdr-relay: {exc}. Nothing is confirmed sent.{RESET}",
                      file=sys.stderr)
                status = 3
            else:
                if result:
                    print(json.dumps(result))
                print(f"{GREEN}Sent to {args.pane}.{RESET}")
                status = 0
        else:
            status = brief.send(args.pane, args.text)
    except BaseException:
        # HOS-597 round 6: an exception raised after the approval line and
        # before the typing call starts (a guard error from the journal path,
        # a KeyboardInterrupt) voids the approval: nothing was typed. One
        # raised once typing has started may have left the sentence in the
        # pane, so the outcome is unknown, said exactly as for a send timeout
        # (round 13). A SIGTERM ends the process with no exception and is
        # not handled here: the approval line then stands with no outcome
        # line, and step 6 of THE CLOSE asks --check-merge again anyway.
        if branch is not None and typing:
            print(f"Merge relay outcome unknown: {branch}; the sentence may have arrived. Run "
                  f"herdr-relay.py --check-merge {branch} before any merge.", flush=True)
        else:
            void(0)
        raise
    if entry is not None:
        try:
            append_journal({"id": entry["id"],
                            "outcome": "sent" if status == 0 else "failed"})
        except OSError as exc:
            # The send already happened. An entry with no outcome line refuses at
            # the gate, the safe direction; reported, never swallowed.
            print(f"{RED}herdr-relay: the journal outcome line could not be written "
                  f"({exc}); the release gate will refuse this relay.{RESET}",
                  file=sys.stderr)
    if status == 3 and branch is not None:
        # herdr reports a failure on a send timeout too, after which the text may
        # have arrived: the outcome is unknown, so the approval is neither
        # confirmed nor voided, and the gate is asked again before any merge.
        print(f"Merge relay outcome unknown: {branch}; the sentence may have arrived. Run "
              f"herdr-relay.py --check-merge {branch} before any merge.", flush=True)
        return status
    if status != 0:
        return void(status)
    return brief.verify_delivery(target, token, root, since=since, session=session)


if __name__ == "__main__":
    sys.exit(main())
