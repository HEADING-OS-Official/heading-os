# What's new in HEADING OS Official

This page describes the current release of the Official distribution: what changed for you and, where it matters, what you do about it.

The current version is HEADING OS 4.0, tagged `v4.0.0` on the `HEADING-OS-Official/heading-os` repository. The tag, the version in `pyproject.toml` and the version the README shows under "Status" are the same number, and releases follow Semantic Versioning: an incompatible change raises the major number. Earlier releases are listed under the repository's tags on GitHub. The full release story, with the reasons behind each change, is on the release page at [headingos.com/releases/4.0.html](https://headingos.com/releases/4.0.html).

To move an existing installation to a newer release, follow "Update" in `INSTALL.md`.

## 4.0.0 (2026-12-15)

Tagged `v4.0.0`; `install.sh` installs it. HEADING OS 4.0 is groundwork rather than a feature release: every skill and always-on rule was re-read against what current Claude models do on their own, the engine's code was audited file by file, and the way a change is reviewed and merged was rebuilt so that review finishes and only real, important problems hold a change back. The release removes typed commands, so it is a new major version.

What you do:

- Type the new form where you typed an old command name. The table below lists every one.
- If you used `/sync` to back up, type `/backup` for that now. `/sync` only pulls.
- If a script of your own calls the image generator, change its path to `.claude/skills/image/scripts/generate_image.py`.
- If you use remote models, create the roles file once from `scripts/remote-models.example.yaml` (see "Models chosen by role" below).

A request in plain words still reaches the right skill, so only what you type by hand changes.

### Removed: fourteen typed commands and two forms of `/sync`

| You typed | Type now |
|---|---|
| `/email-respond` | `/email-draft reply` |
| `/follow-up` | `/email-draft follow-up` |
| `/ceo-to-ceo` | `/email-draft peer` |
| `/competitor-intel` | `/osint versus [company]` |
| `/market-brief` | `/osint snapshot [topic]` |
| `/investor-pitch` | `/pitch investor` |
| `/investor-update` | `/pitch update` |
| `/keynote-deck` | `/pitch keynote` |
| `/image-prompt` | `/image prompt` |
| `/flux-image` | `/image generate` |
| `/linkedin-post` | `/linkedin post` |
| `/linkedin-series` | `/linkedin series` |
| `/linkedin-archive` | `/linkedin archive` |
| `/event-debrief` | No replacement command; see below. |
| `/sync backup` | `/backup` |
| `/sync pull` | `/sync`, or `/backup pull` |

The old names are not kept as typed shortcuts.

- `/email-draft` has four modes: `new`, `reply`, `follow-up` and `peer`.
- `/osint` has three outputs: `dossier` (the default), `versus` and `snapshot`. The comparison is saved under `competitor-dossiers` and the market snapshot under `osint-dossiers`.
- `/event-debrief` is gone, and no skill writes its ten-section debrief any more. After an event, log each contact with `/crm log`, which carries three steps of the old skill: new commitments, one log per contact met, and the offer to capture the takeaways. Write to one person with `/email-draft follow-up`.
- `/sync` is the short name of `/backup pull`, which fast-forwards the engine and the data repository from GitHub and commits and pushes nothing.

### Changed: skills and rules rebuilt for current models

Every skill and every always-on rule was read against the current Claude Code documentation and kept, shortened, merged or removed. Skills that write and analyse now use the session's own model instead of a smaller one pinned for them.

- The rule file `.claude/rules/measurable-execution.md` is removed. The `Measure:` block that ends every expanded task now lives in `.claude/rules/prompt-refinement.md`, section "The Measure block".
- Five always-on rules are shorter (Voss, voice, security, human-gated sending and memory discipline). Each keeps its rule; the step-by-step procedure moved to a reference file that Claude reads when the moment comes. Of the Voss habits, only precise numbers stay in force in every session.
- `/canopus` no longer names skills of the `superpowers` plugin. The `superpowers`, `skill-creator`, `claude-md-management` and `frontend-design` plugins are switched off in `.claude/settings.json`; `SKILLS.md`, "Adding your own skill", shows how to switch `skill-creator` on when you write a skill.

### Changed: six skills behave differently

- `/sentinel` with no argument shows the status and starts nothing. To start the daemon, ask for it in the message.
- `/osint-advanced` shows the target, the mode, the streams it selected and each outside service that will receive the target's name, email address or username, and waits for your go before the first query.
- `/scrutinize` loads four core reference files at the start and each other reference file when its phase or flag starts.
- `/telegram` reads a save to Saved Messages back and then tells you in one line, through the notification bot, what was saved.
- `/council` leaves `ceo-only` material out of what it sends to Grok, and to a Gemini model you have not named as trusted.
- `/notebooklm` adds a file of the data repository to a notebook only when you name the file.

### Changed: how a change is reviewed and merged

This matters to you when you work in parallel work areas (yards) and merge their branches; `YARDS.md` describes the cycle.

- One rule book, `REVIEW.md`, is read by the branch reviewer and by Claude Code's own `/code-review`. It says what failure looks like here and requires a file and a line for every claim.
- Every finding gets a recorded verdict, and a branch merges only when its exact latest version has a clean review round, a security verdict and a recorded `/code-review` run.
- Review is sized to the change. A branch falls into one of three classes: critical (high risk, or a gate or instruction file) gets `/code-review max`, standard gets `/code-review high`, and bounded (a small fast-lane branch, or one that changes only comments in Python files) gets `/code-review medium`. No class skips the review. A run stopped at its limit is recorded as incomplete, and the merge refuses it.
- Review finishes: only important findings (a bug or a hole the change itself introduced or made reachable) send work back, and there are at most three rounds. Smaller remarks and problems that were already there are written down as named leftovers.
- Changes to safety hooks, walls, background jobs, configuration and security files count as high risk.
- A weekly code walk: `scripts/install-audit-rotation-timer.sh` installs a timer that runs every Monday at 06:00 in your timezone and files the next slice of the engine to audit as one task. It never files a second while one is open, audits nothing itself and changes nothing.

### Changed: safety walls

- The push and send check sits at the action itself: git's pre-push hook for every push, and the mail-sending scripts before they send. A push or a send started from a Claude session goes out only when your latest message asks for it. A push you type in your own terminal is untouched. Run `python scripts/install-git-hooks.py` once per clone so the pre-push hook is in place.
- A parallel work area writes only inside its own folder and inside the data repository; everywhere else is refused.
- The hook dispatcher refuses when it cannot load, instead of letting everything through.

### Changed: models chosen by role

Code no longer names remote models. It asks for a role, such as a council reviewer, and one roles file says which model fills it. The file lives in your data repository under the registry name `remote-models`; its shape ships as `scripts/remote-models.example.yaml`. Where a role follows a model family, it resolves to the newest model of that family, so a retired model name no longer breaks a job. When thinking is on, local models ask for low reasoning effort.

### Changed: the audited jobs say when they could not look

Alerts, reminders and the radar no longer report "all clear" when they could not check. One damaged record no longer takes the morning dashboard down, and the memory sync no longer stops on one bad line.
