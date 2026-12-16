# Working with HELM and yards

This guide explains how to run several pieces of work at the same time in HEADING OS without them getting in each other's way. It covers what HELM and yards are, the full cycle of one task (create, brief, work, commit, review, merge, delete), the review that stands between a branch and `main`, what a yard may and may not do, how a commit is allowed in a yard, and what a yard reports when it finishes.

You do not need any of this to use HEADING OS for one task at a time. You need it when you want a second Claude working on a change while you keep working in the first.

## What HELM and yards are, and why HEADING OS uses them

A few words used in this guide:

- **Engine**: the `engine` folder, `<target>/engine`. It holds the code: skills, rules, hooks and scripts. It never holds your data.
- **Data repository**: the `data` folder next to it, `<target>/data`. Everything you create lives there.
- **Branch**: a named line of changes in git. Work on a branch does not touch `main` until it is merged.
- **Git worktree**: a second working copy of the same repository, in its own folder, on its own branch.
- **Live**: anything that is running or reaches the outside world right now. A background service, a mail or chat connection, a push to GitHub, or a shared index that other work reads.

**HELM** is your main copy of the engine, on the `main` branch, with one Claude session. It is the copy that is actually running your HEADING OS. Everything live happens in HELM and only there:

- every background service and timer;
- mail, calendar and messaging;
- every git operation in the data repository;
- `/backup`, `scripts/push-all.py`, and any push;
- `/backup pull` and its short name `/sync`, which pull both repositories;
- reviewing and merging finished branches.

Run only one Claude session in HELM at a time. Parallel work goes into yards.

**A yard** is a git worktree of the engine on its own branch, in a folder outside the engine folder. Nothing in a yard is live. A yard holds one piece of work, separately from everything else, and several yards can run at once.

Why the split: a half-finished edit in HELM is a half-finished edit in the copy that is running. In a yard, the same edit is harmless until it is reviewed and merged.

To decide where something belongs, ask one question: **does it touch something live?** If yes, HELM. If no, a yard.

## What you need first

1. HEADING OS installed, as described in `INSTALL.md`.
2. Herdr installed and connected, as described in `HERDR.md`. Herdr creates yards, prepares them, and carries briefs into them. Read `HERDR.md` first.
3. Lific, the local issue tracker (`LIFIC.md`), which ties each brief to an issue.
4. Your remote models file filled in (registry name `remote-models`; `.venv/bin/python scripts/models.py show` lists its roles), and CLIProxyAPI (`CLIPROXY.md`). The branch reviewer is a role in that file: a Claude model is called directly, any other model through CLIProxyAPI.

Nothing else is installed for this guide. Yards are a way of working, built from Herdr and scripts the engine already has. The review also uses two commands Claude Code runs in HELM: `/security-review`, which ships in the engine, and Claude Code's own `/code-review`.

## The cycle of one task

> **Warning:** merge the branch into `main` before you delete the yard. The merge is the only way the work gets into HELM. A yard deleted before its merge leaves the branch behind, and an unmerged branch is easy to lose.

1. **Create** the yard from HELM.
2. **Brief** the yard: send it its task from HELM.
3. **Work**: the yard's Claude does the task.
4. **Stage**: the yard ends with its changes staged, its checks run and the commit message in a file.
5. **Commit**, in the yard, when you type the word there yourself, or when HELM relays it (see "Closing a yard without you" below).
6. **Review** the branch from HELM, until the merge lock opens.
7. **Merge** the branch into `main` in HELM.
8. **Delete** the yard.

Each step follows, with the exact commands.

### Step 1: create the yard

In HELM, from the engine folder:

```bash
cd <target>/engine
.venv/bin/python scripts/yard.py create add-weekly-summary
```

`<target>` is the folder that holds `engine` and `data`. The installer's default is `~/HeadingOS`.

`scripts/yard.py` reads which Herdr you run from the session's own environment. Under the Herdr TUI it runs `herdr worktree create`, and the branch is the name you gave. Under herdr-core, the name you give is a short label, and the branch becomes `w<N>-<label>`, with a number the script allocates; the whole branch name must fit in 32 characters. In both cases the yard folder sits outside the engine folder, and the HEADING OS plugin prepares it in eleven steps. `HERDR.md` lists them. `--dry-run` prints every command without running it.

Use lowercase letters, digits and hyphens in the branch name. The merge lock accepts no other characters.

**Then do nothing in the yard's pane.** Do not type, and do not start Claude there. The plugin starts Claude itself as its last step. If you start one first, the plugin cannot start its own, and the yard's Claude then runs without the `HEADING_OS_YARD=1` marker, so every tool call in it is refused.

Wait until the yard's status file says it is ready:

```bash
cat <yard folder>/.claude/.yard-bootstrap-status
```

Ready looks like `{"status":"ok","step":11,...}`. The first yard on a machine can take several minutes, because it installs the Python packages.

### Step 2: brief the yard

A **brief** is the task description you send into the yard. It is the yard's only instruction, so write it as if for a capable stranger: what to do, where, what is out of scope, and how to tell when it is done.

1. Write the brief into a file, for example `brief.md`. Put it in your scratch folder, not in the engine. This prints that folder:

   ```bash
   .venv/bin/python scripts/data-path.py scratch
   ```

2. Put these lines in the brief:
   - **Exactly one tests line**, on a line of its own: `Tests: none (Fix-Note)`, or `Tests: failure A, <file>` or `Tests: failure B, <file>`. The section "Tests and the Fix-Note line" below says which.
   - **Exactly one `Files:` line**: the files and folders the yard will change, as comma-separated paths or globs from the engine root, for example `Files: scripts/weekly-summary.py, .claude/skills/weekly-review/**`. The script compares it with the `Files:` line of every other live yard's brief and with a few shared files (`pyproject.toml`, `uv.lock`, `requirements*.txt`, `.pre-commit-config.yaml`, `config/engine-allowlist.yaml`, `.claude/settings*.json`), so two yards do not edit the same file at once.
   - **A `Master instruction:` line**, naming the saved prompt the work comes from, or `Master instruction: none, <why>`. The script only warns when it is missing.
3. Have the brief read cold before you send it: `/goldfish ready <brief file>`. The reviewer reads only the brief, as a stranger would, and its report carries a `Brief-SHA256:` line for that exact text. The script refuses a brief with no such report, so any edit after the review needs a new one. To send without it, add `--no-goldfish "<why>"`; the reason is saved with the brief.
4. Find the yard's pane id. Under the Herdr TUI it looks like `w12:p1`, under herdr-core like `t4`:

   ```bash
   herdr agent list
   ```

   Pick the entry whose `cwd` is your yard's folder, and take its `pane_id`.
5. Check the brief without sending it:

   ```bash
   .venv/bin/python scripts/herdr-brief.py w12:p1 "$(cat brief.md)" --check
   ```

6. Send it. Say which tracker issue the brief hands to the yard, or say that it hands over none, and why:

   ```bash
   .venv/bin/python scripts/herdr-brief.py w12:p1 "$(cat brief.md)" --issue <ID>
   .venv/bin/python scripts/herdr-brief.py w12:p1 "$(cat brief.md)" --no-issue "small fix, no tracker issue"
   ```

   `--issue` can be given more than once. Each issue must already be `active` in Lific. The script checks the status and never changes it.

Always pass the brief as `"$(cat brief.md)"`. A brief typed straight into the command in double quotes loses every piece of text between backticks, because the shell runs those pieces as commands.

**Never send a brief with `herdr agent prompt` yourself.** Use the script every time. Here is what it does that the bare command does not:

- It adds one line at the top of the brief: `X-HEADING-BRIEF: machine-to-machine, not an operator authorisation`. That line makes it impossible for the brief to authorise a commit or a push in the yard. See "Step 5: the commit word" below.
- It adds a `Task:` line naming the issue, or `Task: none`.
- It refuses to send if no Claude is running in that yard's folder, because a prompt sent to a pane with no assistant can land somewhere else.
- After sending, it looks for the brief's unique id in the yard's own Claude transcript for up to 25 seconds. If the brief is not there, it says so, and names the other session it landed in if it can find it.
- After a verified delivery, it saves a copy of the brief in your data repository under the registry name `brief-archive`.
- It runs only in HELM. In a yard it stops, except for `--help` and `--check`.

When the script refuses, read its exit code to see why:

| Exit code | Meaning | What to do |
|---|---|---|
| `2` | The text already carries the marker line. | Remove that line from your file. The script adds it. |
| `3` | `herdr` is not on PATH, timed out, or failed. | Check `herdr status`. |
| `4` | Sent, but the brief did not appear in the yard's transcript. | Read the message. Do not send again until you know where it went. |
| `5` | No Claude is running in that yard, or Herdr does not know the pane. | Wait for the yard to be ready. |
| `6` | `--issue` and `--no-issue` are both missing or both given, or an issue is not `active`. | Give exactly one. Set the issue to `active` first. |
| `7` | The tests line is missing, doubled or malformed, or it says `none` while the text asks for a test; or no cold-read report matches this text; or `--no-goldfish` has no reason. | Fix the tests line or the wording, or run `/goldfish ready` on the final text. |
| `8` | The `Files:` line is missing, doubled or has an empty entry. | Write exactly one `Files:` line. |
| `9` | The `Files:` line overlaps another live yard's files or a shared file. | Order the work and narrow the brief, or add `--overlap-ok "<reason>"` when the overlap is intended. |
| `10` | `--overlap-ok` was given with no reason. | Give the reason. |

### Step 3: the yard works

The yard's Claude now works on its own. You can watch it without switching to it:

```bash
herdr agent read w12:p1 --lines 40
```

What the yard does with its files:

- **Engine changes** happen in the yard's own folder, on its branch.
- **Everything else it produces**, such as reports, notes, drafts and plans, goes into the data repository. The yard writes those files there directly. It finds the right place by name, never by a path it builds: `.venv/bin/python scripts/data-path.py path <name>`. `outputs/` is not a destination.
- **Nothing else.** A yard writes only inside its own folder and inside the data repository. Every other place on the machine is refused.
- The yard does **not** run git in the data repository. HELM commits those files later.

### Step 4: the yard stages its work

A briefed yard ends with:

- its engine changes staged with `git add`;
- the commit message written in a file in its scratch folder (`.venv/bin/python scripts/data-path.py scratch` prints it);
- its checks run, and its closing note written (see "Before a yard says it is ready" and "The closing note" below).

It does not commit by itself.

### Step 5: the commit word

A commit in a yard needs **your own word, typed in that yard's pane**, or the bare word relayed by HELM as described in "Closing a yard without you".

Why: when one Claude session sends text into another, Claude Code records that text exactly like text you typed. Nothing in the record tells the two apart. So HELM's brief carries the marker line, and HEADING OS's release check refuses any commit or push that a marked message would authorise. A brief can never authorise a commit, whatever it says.

How to give the word:

1. Switch to the yard's workspace in Herdr and click its pane.
2. Read what the yard prepared: the staged changes and the message file.
3. Type a short message that asks for the commit, for example:

   ```
   commit
   ```

   The release check looks at your most recent typed message. It accepts the commit when that message contains a commit word, such as `commit` or `merge`. It refuses when the same message contains a "don't" style negation anywhere, so keep the message simple.
4. The yard commits with its prepared message file: `git commit -F <message file>`. When the release check refuses with "do not yet agree", that is a timing state of Claude Code's transcript: let one other tool call finish, then try again.

Rules that keep this safe:

- Never remove the marker line from a brief to get past the check.
- Never use `git commit --no-verify` or `-n`. It skips every commit check.
- Plan briefed work to end at a staged tree with the message in a file.

### Closing a yard without you

A yard that passed its checks can be closed without waiting for you. The yard ends at a staged tree with the message in a file, after `pre-commit run --files` over the staged set, `scripts/check-push-ratchets.py` and `/security-review`. HELM then:

1. sends the bare word `commit` into the yard's pane through `scripts/herdr-relay.py`, which waits until the pane is idle and its input line empty, so a relayed word never joins text you are typing;
2. runs the review of step 6 until the merge lock opens;
3. sends `commit, merge and delete <branch>` into its own pane through `scripts/herdr-relay.py`, which refuses to send that sentence while the merge lock is closed;
4. merges as in step 7, and deletes the yard as in step 8.

A failed check stops the relay, and the finding goes back to the yard. Push always stays yours.

The relay sends only those two texts, never a brief, so the marker rule above still holds: a brief never authorises anything.

### Step 6: review before the merge

The review is a lock, not advice. A branch merges only when its exact latest commit has a clean review round, no open blocking finding, a clean security verdict and a clean `/code-review` record at the level its class needs. All of it runs in HELM. The records are kept in your data repository under the registry name `branch-reviews`, one file per branch; the file's name, usually the branch name, is the `<key>` in the commands below.

**The rule book.** `REVIEW.md` at the engine root holds the rules the branch reviewer receives, word for word, and Claude Code's `/code-review` reads it too. A finding must name a file and a line and say what goes wrong; it is a bug, a security finding or a nit; at most three nits are reported; and each finding names a defect class from the list in `REVIEW.md`, so a defect that keeps coming back can be counted.

**1. Run the branch reviewer.**

```bash
.venv/bin/python scripts/review-branch.py add-weekly-summary --intent-file <brief.md>
```

`--intent-file` is the brief or master instruction the yard worked from, so the review checks the work against what was asked. The default reviewer configuration is `astra-rules`, the role `review-astra` of your remote models file. The script only reports and records; it never merges anything.

| Exit code | Meaning |
|---|---|
| `0` | Nothing blocks the merge. |
| `1` | There are open bug or security findings. |
| `2` | Usage error. |
| `3` | The review did not happen, did not cover the whole change, or was not recorded. Read the message; this is never a clean result. |
| `4` | A verdict or record could not be written. |

**2. Only important findings go back.** A bug or security finding the branch introduced or made reachable blocks the merge, and the yard answers it with FIX, CONTEST or ESCALATE. Nits, and findings the reviewer marks as already there before the branch, never go back to the yard: the script prints them under "Residues for the issue (not sent to the yard)", and `--residues <key>` prints them as one list to post on the issue. A pre-existing finding on a line the branch itself added still blocks.

**3. Record a verdict on every finding.** `--findings <key>` lists them as `round:index`. For each one:

```bash
.venv/bin/python scripts/review-branch.py --record <key> 1:2 --answer FIX --verdict fixed --helm-checked yes --head <full sha>
.venv/bin/python scripts/review-branch.py --record <key> 1:3 --answer CONTEST --verdict wrong --helm-checked yes
```

The verdict is `fixed`, `wrong`, `intended` or `irrelevant`. A fixed finding names the commit you read the fix at, and stays closed until a later commit touches its file again. A contested finding with a checked verdict no longer blocks.

**4. The next round reviews only what changed.** A second run on the same branch reviews the commits since the last round and tells the reviewer what was already reported. `--full` reviews the whole branch again. After three rounds with a blocking finding still open, the script tells the yard to reconsider its approach rather than patch finding by finding, and a fourth round runs only with `--past-cap --keep-approach "<why the approach stays>"`.

**5. Record the security verdict** from the yard's `/security-review`, for the exact head:

```bash
.venv/bin/python scripts/review-branch.py --security <key> --head <full sha> --security-verdict clean
```

**6. Read the branch's class, and run `/code-review` at its level.**

```bash
.venv/bin/python scripts/herdr-relay.py --check-merge add-weekly-summary
```

It prints a `Tier:` line and a `Class:` line, then approves (exit `0`, `Merge approved: <branch> at <sha>`) or refuses (exit `8`, naming what is missing and the command that supplies it). The tier comes from the paths the branch changes:

- **high**: hooks, `config/`, systemd unit templates, timer installers, the review and merge gate files, commit and push gates, `AGENTS.md` and every path it lists as security-critical, and any path whose name holds `auth`, `permission`, `crypt` or `guard`;
- **low**: only documentation outside `.claude/`, or files under `reference/`;
- **normal**: everything else.

The class decides the `/code-review` level. No class skips it.

| Class | When | `/code-review` level |
|---|---|---|
| critical | The tier is high, or the branch changes anything under `scripts/utils/` or `.claude/`, or `CLAUDE.md`. | `max`, plus one whole-branch round with `review-branch.py <branch> --config opus-rules --full --intent-file <brief>`. |
| bounded | Every changed file is a Python file whose code reads the same before and after (only comments changed); or the change is small: at most 80 lines added and removed in at most 3 files, no binary file, link, submodule or mode change, and at most two review rounds so far. | `medium` (`high` and `max` are accepted too). |
| standard | Everything else. | `high` (`max` is accepted too). |

Run Claude Code's `/code-review` at that level over the range from `main` to the head, have the yard answer the important findings, and record the run:

```bash
.venv/bin/python scripts/review-branch.py --code-review <key> --head <full sha> --code-review-level medium --code-review-verdict clean --note "$(cat note.md)"
```

The note says when the run took place, its findings and their answers. Optional `--elapsed-min`, `--agents`, `--findings-important` and `--findings-other` record what the run cost and found. A run stopped at its time limit is recorded as `incomplete`, which the lock never accepts; run it again.

**7. Check the lock.** Run `--check-merge` again. A new commit on the branch needs the review round, the security verdict and the `/code-review` record again, for the new head. There is no flag to skip the lock.

To see how the review performs over time: `--verdicts` counts the verdicts over every branch, `--classes` counts findings per defect class, and `--rounds-to-pass` shows how many rounds branches needed. None of them calls a model.

### Step 7: merge in HELM

In HELM, after `--check-merge` approved the branch at a sha:

1. Check that HELM's own tree is clean: `git diff --name-only` and `git diff --cached --name-only` print nothing. Otherwise the merge would test and commit your own unfinished edits.
2. Merge the approved sha without committing yet:

   ```bash
   git merge --no-ff --no-commit <approved sha>
   ```

   `--no-ff` makes git always create a merge commit, and `--no-commit` stops before it so you can check first.
3. Run the same checks a push runs, and the tests the merged change reaches, on the merged tree:

   ```bash
   .venv/bin/python scripts/check-push-ratchets.py
   .venv/bin/python scripts/run-tests.py --staged
   ```

   If either fails, undo the merge with `git merge --abort` and send the finding back to the yard. This catches two branches that each pass on their own but break `main` together.
4. Commit the merge. If you use Lific, put one `closes <ID>` line per finished issue in the merge message.
5. If you use Lific, give that one merge message to it, so it marks those issues done:

   ```bash
   git log -1 --format=%B <merge-commit> | lific git-hook
   ```

   Never pass `--range` here. It replays every older `closes` line, and can close again an issue you reopened by hand.
6. Send yourself the high-risk notice. When the branch's tier is high, this sends one line to your own Telegram chat naming the branch, the commit and the reasons; otherwise it sends nothing:

   ```bash
   .venv/bin/python scripts/herdr-relay.py --notify-high-merge add-weekly-summary --merge-sha <merge sha> --issue <ID>
   ```

### Step 8: delete the yard

Only after the merge. In HELM:

```bash
.venv/bin/python scripts/yard.py remove add-weekly-summary
git branch -d add-weekly-summary
```

`yard.py remove` refuses a branch that is not merged into `main`, and never deletes the branch itself. Use `git branch -d`, never `-D`, so git also refuses an unmerged branch. Under the Herdr TUI the same removal is `herdr worktree remove --workspace w12`; if the workspace still shows in the sidebar, `herdr workspace close w12`.

When the checkout is removed, the plugin moves the yard's scratch folder, whole, into your data repository under the registry name `yard-scratch-archive`. Nothing in it is deleted.

## What a yard may do

- Read and change anything in its own folder.
- Write files into the data repository: reports, notes, drafts, memory files. HELM commits them.
- Read HELM with read-only commands such as `git log`, `cat`, `diff`, `ls`, `head` and `tail`.
- Run targeted tests and checks on its own folder.
- Commit on its own branch, on your word or HELM's relayed word.
- Read through a connector (get, list, search, read).
- In Lific: add a comment, or create a new issue. Nothing else.

## What a yard must never do

These are refused by the engine itself, mainly by the yard write guard in `.claude/hooks/_dispatch.py`, the yard marker wall in `.claude/hooks/yard-marker-wall.py`, and `scripts/utils/clone_guard.py` and `scripts/lib/require-main-clone.sh` (which make HELM-only scripts stop in a yard):

- Write anywhere outside its own folder and the data repository.
- Change anything inside HELM.
- Read or change another yard's folder.
- Run git in the data repository: no `git add`, `git commit` or anything else there. Writing files there is fine.
- Publish anything, including any push. The yard's push address is set to `DISABLED://use-helm-to-publish`.
- Send, draft, share, edit or delete anything through a connector.
- Message another session. `SendMessage` in a yard reaches only the subagents that yard started itself.
- Anything to do with a running background service. The rule is a category, not a list of verbs: from a yard, take no action after which a running process on the machine appears, disappears or behaves differently. Writing a service's source code in a yard is normal engine work. Running it is not.
- A cleanup or maintenance pass that writes across other tasks' files in the data repository.
- In Lific: change a status, link or delete issues, or edit another task's issue.

When a yard needs one of these done, it writes what HELM must do into its closing note and stops.

## Tests and the Fix-Note line

HEADING OS writes a new automated test for a change only when the change guards against one of two failures:

- **Failure A**: private data reaching the public engine.
- **Failure B**: the engine and the data repository merging into one, or a yard acting on something live.

Every other fix ships with no new test. Instead, its commit message carries one line:

```
Fix-Note: <what broke> | <what fixed it> | <why no test>
```

and the yard shows the fix works by running it. A commit check, `scripts/check-fix-note.py`, refuses a `fix:` or `emergency:` commit that touches `scripts/` or `.claude/hooks/` without a new test and without that line.

That is what the brief's tests line says: `Tests: none (Fix-Note)` for the ordinary case, or `Tests: failure A, <file>` / `Tests: failure B, <file>` naming the test file that holds the guarantee. A third form, `Tests: exception <ID>, <file>`, passes only for an issue and file you listed yourself in `config/test-exceptions.yaml`.

## Before a yard says it is ready

The yard runs these over everything it staged, not just the files it touched last:

1. The commit checks, over the whole staged set:

   ```bash
   pre-commit run --files $(git diff --cached --name-only)
   ```

2. The push checks, which commit checks do not cover:

   ```bash
   .venv/bin/python scripts/check-push-ratchets.py
   ```

   It writes nothing and works in a yard. Its last line goes in the closing note.
3. A security review of the branch, with the commit message file as the argument so the message is reviewed too:

   ```
   /security-review <message file>
   ```

   It compares the working tree with the point where the branch left your local `main`, so staged work that is not committed yet is included. Every high or medium finding is either fixed in the yard or listed in the closing note as not fixed.

## The closing note

When the yard finishes, it writes a short closing note. If you use Lific, the note is its closing comment on the issue. It says:

- what was done;
- **what was not done**, in its own paragraph, never left out silently;
- the commands it ran to check the work, and what they printed;
- the last line of `check-push-ratchets.py`;
- the `/security-review` result: the comparison point it used, how many findings, and each high or medium finding with its file and line;
- the `Unattended:` line that `.venv/bin/python scripts/checkpoint-paths.py --done "<note>"` prints, which says whether the yard ever carried on by itself at a pause;
- anything HELM must do that a yard may not, such as committing files in the data repository;
- as its last word, either `branch <name> ready for merge`, or, when the work produced no commit, that no merge is needed.

With Lific, the comment's first line follows the rules in `LIFIC.md`.

## Engine changes that come up while you work in HELM

HELM is the copy that is running. Fix an engine file directly in HELM when nothing running uses it: `.gitignore`, configuration, documentation, tests, new files, and scripts that no background service runs. Say so in the commit message.

Take the change to a yard when a half-finished edit would be live in HELM. Examples: `.claude/hooks/**` (loaded on every tool call), background service and timer sources, the `scripts/utils/` modules they import, and the guards. For an emergency, make the smallest fix in HELM, start the commit message with `emergency:`, and say so.

## Working without Herdr

Herdr is the supported way. If you cannot use it, you can make a yard by hand. These steps come from the plugin's own script header and were not run for this guide.

1. In HELM, create a worktree outside the engine folder: `git worktree add <yard folder> -b <branch>`.
2. In the yard folder, run the preparation by hand:

   ```bash
   FORCE_BOOTSTRAP=1 HERDR_PLUGIN_EVENT_JSON='{"worktree":{"path":"'"$PWD"'"}}' bash scripts/herdr/heading-os-yard/yard-bootstrap.sh
   ```

3. Check `.claude/.yard-bootstrap-status` reads `"status":"ok"` and `"step":11`.
4. Start Claude there with the marker: `HEADING_OS_YARD=1 claude --dangerously-skip-permissions`.

Without Herdr, `scripts/herdr-brief.py` cannot send briefs and `scripts/herdr-relay.py` cannot relay, so you paste the task into the yard's Claude and type the commit word yourself. The review of step 6 works the same; `--check-merge` needs no pane. Remove the yard with `git worktree remove <yard folder>` after the merge.

## Check that it works

1. In a fresh yard, `.claude/.yard-bootstrap-status` reads `"status":"ok"` and `"step":11`.
2. In the yard, ask Claude to write a file inside HELM, or in your home folder. The yard write guard refuses it with a message that starts `YARD write guard`.
3. In the yard, `git remote get-url --push origin` prints `DISABLED://use-helm-to-publish`.
4. In HELM, `.venv/bin/python scripts/herdr-brief.py w12:p1 "$(cat brief.md)" --check` accepts a brief that has one tests line and one `Files:` line.
5. In the yard, `.venv/bin/python scripts/check-push-ratchets.py` runs and its last line reports the result.
6. In HELM, `.venv/bin/python scripts/herdr-relay.py --check-merge <branch>` on an unreviewed branch exits `8` and names what is missing.

## Common problems

**A commit in the yard is refused by the release check.** Your most recent typed message in that pane did not contain a commit word, or it contained a negation, or the message that authorised it was a brief. Type `commit` in the yard's pane yourself.

**A script says `this script runs from HELM (the main clone) only, not from a YARD worktree`.** That is correct behaviour. Run it in HELM, or write in the closing note that HELM must run it.

**A write is refused with `YARD write guard`.** The yard tried to write outside its own folder and the data repository, into HELM, into another yard, or into the data repository's git folder. Write into the yard's own folder, or write the data file through its registry name. Scratch goes to the folder `.venv/bin/python scripts/data-path.py scratch` prints.

**A push from a yard fails with `DISABLED://use-helm-to-publish`.** Pushing from yards is switched off on purpose. Merge in HELM and push from there.

**The brief went to the wrong session (`herdr-brief.py` exit `4` with `IT LANDED IN`).** Tell the session that received it to ignore it. Find the right pane id with `herdr agent list` before sending again.

**Every tool call in the yard is refused, and session start shows `YARD MARKER MISSING`.** The yard's Claude was started without `HEADING_OS_YARD=1`. Close it and start it again in the same pane with `HEADING_OS_YARD=1 claude --dangerously-skip-permissions`.

**`--check-merge` exits `8`.** The merge lock is closed. The message names the missing piece (a round at the current head, an open finding, the security verdict, or the `/code-review` record at an accepted level) and the command that supplies it.

**`review-branch.py` exits `3`.** The review did not happen or did not cover the whole change: the reviewer failed, a line was too long and was cut, or the round could not be recorded. Read the message and run it again; a cut line is shortened in the branch or reviewed by hand.

**`check-push-ratchets.py` or `run-tests.py --staged` fails after a merge in HELM.** Do not commit the merge. Run `git merge --abort` and send the finding back to the yard.

## Second opinions from other models

HEADING OS can ask outside models (Kimi, ChatGPT, Gemini, Grok) for an independent view, through CLIProxyAPI. Set that up with `CLIPROXY.md` first. Which model answers for each voice is a role in your remote models file; `.venv/bin/python scripts/models.py show` lists them. Gemini and Grok voices can be outside the trusted set, so never send them private data.

- `/council <question>` asks them in parallel and shows their answers beside Claude's own. `/council --critique <draft>` has them stress-test a draft. The default asks Kimi only; `--gemini`, `--grok` and `--chatgpt` add one voice each, `--all` asks every voice, `--kimi-only` and the other `--<name>-only` flags ask exactly one, `--no-<name>` drops one, and `--no-log` saves no transcript.
- Each voice is also a script you can run yourself, for example:

  ```bash
  .venv/bin/python scripts/kimi-consult.py --mode independent --question "<your question>" --context "<facts it needs>"
  ```

  The same form works for `chatgpt-consult.py`, `gemini-consult.py` and `grok-consult.py`. `--mode critique --draft "<text>"` stress-tests a draft, and `--role <role>` picks another role from the models file. The answer prints in the terminal.

## Updating and removing

There is nothing to install for yards, so there is nothing to update by hand. When you update the engine, the yard plugin's scripts update with it, because Herdr runs them from your engine folder. If an update changes the plugin's events, link it again, as `HERDR.md` shows.

To stop using yards, finish or abandon every open yard, merge what you want to keep, and remove each yard as in step 8. Then follow "Removing Herdr" in `HERDR.md` if you also want Herdr gone.
