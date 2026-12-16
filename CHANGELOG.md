# Changelog

All notable changes to HEADING OS Official are recorded in this file, newest first.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). From 3.1.0 on, releases follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html), and the tag, the version in `pyproject.toml` and the one the README shows under "Status" are the same number. The first three releases were tagged by date, `v2026.10.1` to `v2026.10.3`, and those tags stay as they are. The same history, written for users with what to do about each change, is [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

## [Unreleased]

On `main`, not yet in a tagged release.

### Removed

- `/email-respond`, `/follow-up` and `/ceo-to-ceo` are removed. `/email-draft` now has four modes, `new`, `reply`, `follow-up` and `peer`: type `/email-draft reply`, `/email-draft follow-up` or `/email-draft peer` where you typed an old name. A request in plain words still reaches the right mode. The old names are not kept as typed shortcuts.
- `/competitor-intel` and `/market-brief` are removed. `/osint` now has three outputs, `dossier`, `versus` and `snapshot`: type `/osint versus [company]` where you typed `/competitor-intel`, and `/osint snapshot [topic]` where you typed `/market-brief`. A request in plain words still reaches the right output. The comparison is still saved under `competitor-dossiers`; the market snapshot is now saved too, under `osint-dossiers`. The old names are not kept as typed shortcuts.
- `/investor-pitch`, `/investor-update`, `/keynote-deck`, `/image-prompt`, `/flux-image`, `/linkedin-post`, `/linkedin-series` and `/linkedin-archive` are removed. They were typed shortcuts of `/pitch`, `/image` and `/linkedin`, kept since 3.1.1: type `/pitch investor`, `/pitch update`, `/pitch keynote`, `/image prompt`, `/image generate`, `/linkedin post`, `/linkedin series` or `/linkedin archive` instead. A request in plain words reaches the same modes as before. The image generation script moved with its skill: it is now `.claude/skills/image/scripts/generate_image.py`.
- `/event-debrief` is removed. After an event, log each contact with `/crm log`, which now carries three steps of the old skill (new commitments, one log per contact met, the offer to capture the takeaways), and write to one person with `/email-draft follow-up`. No skill writes the ten-section debrief any more, and none takes a request to write to everyone you met at an event.
- The backup half of `/sync` and the form `/sync backup` are removed. `/sync` is now the short name of the new `/backup pull`, which fast-forwards the engine and the data repository from GitHub and commits and pushes nothing. Type `/backup` to back up.

### Changed

- `/sentinel` with no argument shows the status and starts nothing. Before, it started the daemon when none was running. To start the daemon, ask for it in the message.
- `/osint-advanced` shows the target, the mode, the streams it selected and each outside service that will receive the target's name, email address or username, and waits for your go before the first query.
- `/scrutinize` loads four core reference files at the start and each other reference file when its phase or flag starts. Its Kimi judge and its Kimi code voice take the model from the `kimi_reasoning` pin in `config/council-models.json`.
- `/telegram` reads a save to Saved Messages back and then tells you in one line, through the notification bot, what was saved.
- `/council` leaves `ceo-only` material out of what it sends to Grok, and to a Gemini model you have not named as trusted.
- `/notebooklm` adds a file of the data repository to a notebook only when you name the file.

## [3.5.0] - 2026-12-06

One file for every local model, a queue that loads and unloads local models, a register of commitments built on the local model, meeting briefs and records, a Friday weekly review draft, a Sunday market pulse, a redesigned morning dashboard, password-protected HTML, and fewer, better-timed bot messages. The Telegram bridge now only alerts. The full explanation, with what to do about each change, is in [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

### Added

- `scripts/utils/local_models.py` and the template `scripts/local-models.example.yaml`: one YAML file at the registry name `local-models` names every local model in 13 numbered slots (`id`, `role`, optional `thinking: true|false`, optional `note`). Slot 1 is the main language model (commitments, meeting loop, market pulse, weekly review draft, chronicle, meeting analysis), slot 2 the embedding model, slot 4 speech to text on Lemonade. Every job reads it at the start of every run, and the reader never raises. The code names no model, not even as a fallback: when the slot a job needs is empty, or the file is missing or broken, the job stops before any model call with exit 2 and one line naming the slot to fill; health checks report the empty slot; transcription with no engine chosen and slot 4 empty uses the local engine. `local_models.py show [--file <path>]` prints what it sees. The pre-commit hook `local-model-ids` (`scripts/check-local-model-ids.py`) refuses a new hard-coded model id.
- `scripts/inference-queue.py` (`submit`, `drain`, `unload-idle`, `status`, `abandon --created-before <ISO>`) and the mandatory `inference-queue` timer, every minute: requests to a local Lemonade server are served earliest deadline first, a model is loaded when needed and unloaded after 5 idle minutes, fair turns between callers, a silent host defers instead of failing and alerts only after 15 minutes of waiting or 60 minutes of outage. `keep_loaded` in `config/inference-hosts.yaml` exempts named models.
- `scripts/commitments.py` (`extract`, `list`, `done`, `review keep|drop`, `review --live`) and the opt-in `commitments` timer, daily 06:30: promises made by you and to you, read from your mail cache, Telegram and Mattermost, extracted in two passes on the local model into a SQLite register at the registry name `commitments`. A calendar "Accepted:" reply becomes an "attend the meeting" entry by rule. `extract --source meeting --preview FILE` runs into memory only. `COMMITMENTS_MEETING_HOST`, `COMMITMENTS_MEETING_MODEL` and `COMMITMENTS_MEETING_API_KEY` send the meeting source to another model host. A rule-based pre-filter (`commitments.py sieve`, shadow mode only, skips nothing) and a local anonymiser (`commitments.py anon run|sample`, no send command) ship as groundwork.
- `scripts/meeting-loop.py brief|process` and `scripts/install-meeting-loop-timers.sh`: at 19:00 a brief for every meeting tomorrow with an external attendee; after a recorded call, a transcript, summary, proposed CRM note and draft follow-up. Nothing is sent and no CRM card is edited. `MEETING_OWN_DOMAINS`, `MEETING_RECORDINGS_DIR`.
- `scripts/meeting-offload.py` (laptop) and `scripts/meeting-offload-worker.py` (server, standard library only): recordings are transcribed and analysed on another machine over ssh, collected with checksums, and the server copy is removed once collected. `MEETING_OFFLOAD_SSH_HOST` and seven optional `MEETING_OFFLOAD_*` settings; `MEETING_OFFLOAD_ANALYSIS` is `server` (default) or `laptop`, and the worker must come from the same release. The 15-minute `meeting-offload` timer replaces the hourly laptop `meeting-process` timer.
- `scripts/weekly-review-draft.py run [--dry-run]` and the opt-in Friday 18:00 timer: a draft weekly review from commitments, the pipeline, active threads and the calendar, saved under `drafts`, never under `weekly-reviews`.
- `scripts/market-pulse.py run [--dry-run]` and the opt-in Sunday 09:00 timer: news on your competitors and target segments, read from your own records, searched through Firecrawl, summarised on the local model.
- `scripts/html-protect.py protect|self-test` and the `/protect-html` skill: a password-protected copy of an HTML file with StatiCrypt 3.5.4, checked to hold no plain text of the original and to decrypt back to it byte for byte. `STATICRYPT_PASSWORD` (16 characters or more). Needs `npm ci --ignore-scripts` once; the engine's first `package.json`.
- `scripts/presence.py window|recent|gate-check`: a presence record says when the laptop was asleep, off or offline, and alerts about outside resources wait 30 minutes after it returns, carry the absence window, and are not repeated.
- `.claude/hooks/memory-index-contract.py`: pointer lines move from `MEMORY.md` to `MEMORY-catalog.md` byte for byte, so the always-loaded index stays small.
- `scripts/gemini-consult.py`, limited by code to one approved Gemini model.

### Changed

- The Telegram bridge only alerts: a permission prompt or menu on any session's screen, HELM's finished turn whose action section waits on you, a yard comment that escalates or waits 30 minutes, and a relay that stops. Each alert ends "Open Herdr to answer." It no longer reads Telegram or types into sessions; its commands, buttons and topics are gone, and the release gate no longer accepts bridged text as a commit or push authorisation.
- The morning dashboard follows a new design: a menu of nine tabs, four KPI tiles, three charts, a deal monitor, Today and Unread, "Needs your action", the two promise lists and a company strip. Several older sections were removed. It renders on a fresh, empty data folder.
- Routine morning messages from seven senders leave together with the 08:00 dashboard; failures stay direct. `push-all` sends nothing at start and nothing after a clean run. Unit failures in one watchdog pass arrive as one grouped alert; a "down" alert repeats every 6 hours. Every send is journalled.
- Chronicle and the meeting analysis read slot 1 of the local models file.
- `memory-index.py query` answers from keyword search when no embedder answers, and loads only the layers it searches.
- The Hindsight recall hook skips a failing server for `HINDSIGHT_INJECT_SKIP_SECONDS` (default 300) and answers from the local snapshot.
- Yards: `SendMessage` reaches only the yard's own subagents; every brief carries a `Files:` line and overlapping briefs are refused unless `--overlap-ok`; `HEADING_OS_AGENT_CMD` must be Claude Code or read-only Codex.
- The Exchange sync daemon refreshes the Sent folder every two hours.
- Sentinel's built-in decline reply is HTML, with the urgent-contact instruction first.
- A plain `/clear` you type starts a clean session; only `/second-wind` and `/clear-handover` resume.
- The handoff menu thresholds default to 35% and 40% (were 45% and 55%) in the settings templates, `checkpoint_autonomy.config()` and the context-bar mod; an existing `settings.local.json` keeps its own values.

### Fixed

- Daily jobs that fail right after the laptop wakes retry instead of staying failed; an undelivered failure alert is retried.
- `heading-services.py` refused every command because of service templates with no family.
- Uninstalling a timer also stops its running service.
- The daily Hindsight snapshot works again when the server's page export fails, and a cut-off server answer is retried.
- A single refused ssh connection no longer reports the memory server unreachable.
- Long recordings are transcribed in 20-minute pieces (HTTP 413), and recordings on a Windows drive under WSL are copied locally with retries.
- The market pulse could never notify when run by its timer.
- `setup-platform.sh` removes registrations of retired hooks, and `--check` fails while one remains.
- The context-bar mod no longer writes a stray file into the session folder (mod 0.4.4).
- `prompt-archive.py check` reports a spec waiting on open questions as waiting, exit 0.
- The meeting model host's key never follows a redirect and never appears in an error.
- The health check no longer reports the embedding model as present when no model name is set.

## [3.4.0] - 2026-11-25

A two-way Telegram bridge to every session, telemetry refused by code instead of by habit, a system that watches its own services and timers, the lot-map mod, and support for both versions of Herdr. The full explanation, with what to do about each change, is in [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

### Added

- `scripts/telegram-bridge.py` and `scripts/utils/telegram_bridge.py`, installed with `scripts/install-daemon-service.sh telegram-bridge`: each session (the main clone and every yard, under the Herdr TUI and herdr-core) gets one topic in your private chat with your notification bot. A session waiting for you posts its last answer there; a menu or permission prompt is posted with buttons that press the option's key once, only while the screen is unchanged. Your text in a topic is typed into that session. Messages from anyone else, outside the private chat, forwarded, edited or older than 15 minutes are ignored; a message for a busy session is queued. A removed yard's topic is renamed "· removed" and then deleted.
- `scripts/claude-mods/lot-map`, a user-level mod in the engine's own marketplace (`heading-os-mods`), and `scripts/lot-map.py`: a map of where Claude's work goes, over ten stations (you, model, memory, files, shell, network, browser, agents, skills, hooks). `/lot-map on|off|toggle` opens and closes its pane; nothing opens at session start. Under herdr-core the map is a picture at the terminal's resolution, elsewhere braille. `scripts/lot-map.py` applies the same rules to a past transcript (board, route, rows, braille map, `--follow`, `--json`). `scripts/check-lot-map-rules.py`, a pre-commit hook, runs 61 shared cases through both copies of the rules. The idea comes from github.com/alexeyw/lot-map, rebuilt from its README alone; none of its code was used.
- `scripts/utils/claude_child.py`: `claude_child_env()` forces `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING` and `DISABLE_BUG_COMMAND` to 1 for every Claude Code process the engine starts. `scripts/check-claude-child-env.py`, a pre-commit hook, refuses a launch that does not use it.
- A `telemetry:` entry for every component in `config/update-registry.yaml` (`none` with evidence, `switch` with a read-only probe, or `unknown`). `update-manager apply` refuses a component whose telemetry is not verified off (`refused-telemetry`), `status` shows a telemetry column, and ops-radar raises `update_telemetry`. Verified switches for Chromium and the Hindsight server and console.
- `scripts/unit-failure-alert.py` and the `unit-failure-alert@.service` template: `OnFailure=` on 38 service templates sends one alert to your own Telegram with the unit's result and its last five journal lines, redacted. At most once an hour for a daemon, again after a successful run for a oneshot, and "still failing since" after 24 hours.
- The daemon watchdog checks every enabled user service (not oneshot) is running and every enabled user timer fired within twice its shortest period plus 30 minutes, with grace after boot and after resume.
- Seven ops-radar signals: `disk_space`, `cert_expiry`, `security_updates`, `deps_audit`, `disabled_timers`, `mcp_liveness` and `toolchain_pins`. The last one, also a `doctor` row, lists absolute tool paths in units, hooks and MCP commands that are missing or point into a non-default Node version.
- `scripts/yard.py create|remove <branch>`: one command for yards under the Herdr TUI and herdr-core. Under herdr-core a yard is named `w<N>-<slug>` and shows as its own space in the window.
- `.claude/hooks/yard-marker-wall.py`, registered first in the three platform templates: a session in a yard without `HEADING_OS_YARD=1` is refused every tool.
- `config/test-exceptions.yaml`: `scripts/herdr-brief.py` accepts `Tests: exception HOS-N, <file>` only for a pair the operator listed there.
- `scripts/utils/handoff_facts.py` and `CLAUDE_HANDOFF_ASSEMBLED`: the handoff's records (issues, yards, briefs, operator messages, files written, git status) assembled by script. Off by default.

### Changed

- `scripts/utils/herdr_agent.py` serves the Herdr TUI and herdr-core through one seam, chosen by the pane id's form. Under the TUI every function runs as before. `/compact`, `/clear` and relayed words are typed as keys under herdr-core.
- `transcribe-media.py` transcribes through the local Lemonade server by default (`--engine lemonade`, Whisper-Large-v3) and falls back to the local engine with one line when the server does not answer.
- A removed yard's scratch folder is moved to the `yard-scratch-archive` registry name, merged or not; nothing in that step deletes.
- Every engine dependency is on its current release, among them anthropic 2.12.0, openai 3.57.0, fastapi 0.165.0, pyyaml 6.0.4 and Telethon 1.46.0.

### Fixed

- Security: a relay journal entry could authorise a replayed identical transcript record. Each entry now authorises exactly one record, checked over the whole consumed-entry store under a lock, not over the last 256 KiB.
- Security: the MCP liveness probe follows no redirect, so a server's configured headers never reach another address.
- A yard that never committed counted as merged on removal and its scratch was deleted.
- After `/clear`, an unattended session stopped at its resume banner; it now continues, and the resume lines carry both paths of the file the work is on.
- `/second-wind` checks the terminal before the handoff, retries a send that did not go out, and ends with one outcome line. Handoff freshness shows on the status line only, never as a Stop-hook message.
- `hindsight-sync` ends a pass with one line and a deliberate exit code when the server does not answer, instead of a traceback.
- The memory-server health window compares times, not strings, and is bounded at both ends.
- `check-unit-drift.py` no longer reports the service layer's first-line marker or a drop-in supply as drift.
- A herdr-core pane holding only background shells reads as idle; herdr-core yard agents get the caller's PATH and outlive the bootstrap that started them.
- The recall-inject hook gets 20 seconds instead of 12.

## [3.3.0] - 2026-11-17

A daily morning dashboard on Telegram, the context bar moved under the prompt, a checked spec block in every saved prompt, and one rule for which Python every child process and service runs. The full explanation, with what to do about each change, is in [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

### Added

- `scripts/dashboard-telegram-notify.py` and the opt-in `dashboard-telegram` timer (`scripts/install-dashboard-telegram-timer.sh`): every day at 08:00 in `HEADING_OS_TZ` it builds the morning dashboard and sends the HTML as a document to your own Telegram sink, captioned with contacts that need attention, deals and today's meetings. A failure sends one text line and the unit reads failed. `--dry-run` builds into the checkout scratch and sends nothing.
- `scripts/utils/prompt_spec.py`: schema v1 for the fenced `yaml` spec block of a prompt expansion (tiers `minimal` and `full`, presets `backup-push` and `merge-delete-yard`). `scripts/prompt-archive.py save` writes `Spec: valid`, `Spec: none` or `Spec: invalid (<reasons>)` under the `Task:` line and exits 3 on an invalid block; it never refuses to save. `check` runs the same form check before anything is saved. YAML is read with `safe_load` only, and a `run` value is never executed.
- `scripts/utils/venv_guard.child_python()`: the one way a script finds the interpreter for a child process.

### Changed

- The context bar is drawn under the prompt, directly above the status line, with a dotted separator (context-bar mod 0.4.2). Where the status line has not yet written its pointer for the session, the band stays above the prompt as before. At about 118 columns it takes 3 rows, at 100 columns 4; no label or marker is dropped. Label rows keep their columns and print in the dark theme's own colours.
- Every child process, systemd unit and launchd agent the engine starts runs the checkout's `.venv/bin/python`. `sys.executable`, a bare `python3` on `PATH` and the Homebrew and system fallbacks are gone; with no venv the timer and service installers refuse with "no <path>: run uv sync in <checkout>".
- Thinking and `effort` follow the capabilities the Anthropic Models API reports for each model, cached beside the model list, so a model that thinks by default (Haiku 5.5) gets room to answer.

### Fixed

- Security: the status line no longer runs git in a folder outside the engine checkout and its worktrees. git reads the config of the repository it runs in, and a setting such as `core.fsmonitor` names a program git starts, so a session opened inside someone else's repository could have the status line run their program. Worktree paths are read NUL-separated, so a path with an unusual character is judged correctly.
- Sentinel's launchd agent plist is written by `plistlib` and atomically; an argument holding `&` or `<` produced a plist launchd refused, and an interrupted write could leave a truncated file.
- The SessionStart memory reconcile syncs only with a data root that is a git repository root and already holds `auto-memory/`; a session pointed at an empty scratch folder no longer copies memory files into it or back from it.
- `scripts/prompt-archive.py` reports a malformed spec block, such as an impossible date, as invalid instead of stopping with a traceback before the prompt is saved.
- The turn check's tests lane no longer passes the removed `slow` marker to pytest, which made every run of the lane refuse to start.

## [3.2.0] - 2026-11-16

New tools for design files and for watching a push, a new status line and context bar, Hindsight parts that update themselves, and every dependency brought up to date, majors included. Python 3.11.5 is now the minimum. The full explanation, with what to do about each change, is in [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

### Added

- `scripts/fig-design.py`: reads a Figma `.fig` design-system file and renders it. `info` (counts and fonts), `render` (frames to SVG and PNG), `shells` (empty app shells), `kit` (`tokens.css` and `component-specs.txt`) and `shot` (SVG or HTML to PNG). The file is treated as untrusted: nothing is extracted to disk, every size is capped, and a bad file ends with one `fig-design:` line and exit 2.
- Push progress: `scripts/push-all.py` records its steps as it runs, the status line draws a bar with the step, the time spent and the time left, and `scripts/push-progress.py` prints the same (`--json` for the record). The run sends one message at the start and one at the end to your own Telegram sink; `--no-notify` turns both off.
- A two-row status line: a HELM or YARD badge, the unattended state with its two counters, the Lific issue in work, the yards and how many need you, each repository's state and the model. Nothing on it is cut; a long row wraps. A refresher reads herdr, Lific and git at most every 30 seconds, so drawing it never waits on them.
- `scripts/check-frontmatter.py`: lists the tracked Markdown files in your data repository, and every `SKILL.md`, whose YAML header is broken. Read-only; `--json` for one JSON object.
- The Hindsight CLI and the Hindsight coding-agents plugin update themselves (`tier: auto` in `config/update-registry.yaml`): each verifies what it downloads, keeps a backup, checks the result and puts the backup back on a failure. The server and web console updaters ship as well, but stay `observed` here, because they reach a separate Hindsight server through the `HINDSIGHT_ADMIN_SSH_HOST` ssh alias in `.env`.

### Changed

- The context bar measures against the whole context window and marks the attention point, the `/second-wind` point, auto-compaction and the end of the window; it forecasts how many turns are left before `/second-wind`. Its labels sit on rows of their own, never on the bar.
- Every engine dependency is on its current release. Majors taken: anthropic 2.8, openai 3.49, langfuse 5.2, ruff 0.17, playwright 1.65, fastapi 0.162, pymdown-extensions 13.1. With anthropic 2, no request to a Claude model carries `temperature`.
- `requires-python` is `>=3.11.5` (it was `>=3.11`), because pymdown-extensions 13 needs it.
- `scripts/check-unit-drift.py` reports a unit the service layer adopts as `[adopted]`, not as drift with advice to re-run the installer.
- The settings templates set `statusLine.refreshInterval` to 2 seconds, so the status line keeps moving while a session is idle.

### Fixed

- Exchange calendar sync no longer fails when a meeting has an attendee with no email address; it uses the attendee's name, or leaves the attendee out.
- Langfuse traces carry the trace id and the vendor, model, skill and fallback tags again; langfuse 5 had removed the call that set them, and the failure was logged only at debug level.
- The document walkers behind the memory index skip the runtime store at every level, so the hourly index refresh no longer reads test fixtures there and fails.
- A session working in a subdirectory of the engine keeps its checkpoint state where the engine root keeps it, never inside the engine tree.
- The frontmatter reader warns, naming the file, when it falls back to a partial reading of a broken header, and a bad date or an unknown tag in a header no longer stops a reader with a traceback.
- The status line fits its row in a yard as in HELM, counts wide characters as two cells, never runs git in the data repository from a yard, and its refresher runs on Windows.
- The context bar never draws wider than its row on a narrow terminal.
- A push whose process died during a long step keeps its "stopped" result on the status line for the full ten minutes.

## [3.1.4] - 2026-11-04

### Added

- The installer asks for consent before its first change, can be paused and stopped, refuses clearly, and reports what a removal took away.
- macOS: Hindsight runs under launchd, the time zone is set before the first timer, doctor reads launchd, and a free-space check runs first.

### Fixed

- `scripts/utils/env_exec.py` refuses a FIFO in place of the env file instead of hanging on it.
- A system Node.js passes the Node step, and a daemon that has just started is not reported down.
- pyasn1 0.6.5.

## [3.1.3] - 2026-11-03

### Added

- One resumable installer, `scripts/heading-install.py`, with `install.sh` as its bootstrap, a progress window, and the setup wizard inside Herdr. It installs and wires Lific, Herdr, CLIProxyAPI, Hindsight, the local search index (ollama with bge-m3 and its hourly refresh), Exchange mail and calendar, and Google mail and calendar through your own OAuth app.
- One service layer installs every engine daemon and timer, on systemd and on launchd.
- `doctor` checks every component end to end, and the `heading` command opens Claude in the engine.
- An install runbook that Claude follows, and the HEADING OS Admin Console: one static page linking every web interface and the guides.
- Secrets go into `.env` from a hidden terminal prompt, never through the chat; one sign-in key can be shown in a window of its own.
- The context-bar mod: a band above the prompt showing what fills the context window, on by default.

### Fixed

- The yard write guard refuses writes into the main clone's git directory however they are spelled.
- A fresh data repository backs up and no longer blocks the engine push.
- Exchange reads unknown Windows time zones correctly.

## [3.1.2] - 2026-11-01

### Added

- Your own Telegram sink can receive any file, through the same allowlist as a notification.
- `scripts/review-branch.py` runs a voting panel of reviewers, keeps findings that were already there from blocking, and stops after three rounds.

### Changed

- The release gate's outbound wall also covers MCP sends, shares and deletes, Exchange invites and mail deletion, and git subcommands that commit.

### Fixed

- The Hindsight status report leaves out failures a later success has superseded, and deferred refreshes are no longer reported as a stall.
- The nightly refresh unit quotes its PATH, so systemd keeps every directory.
- Background herdr waiters exit when their pane is gone.
- An expired CLIProxyAPI login stops an update cleanly.

## [3.1.1] - 2026-10-30

Mostly a tidy-up of how existing things work, plus three new tools. Every command from 3.1.0 still works. The full explanation, with what to do about each change, is in [docs/WHATS-NEW.md](docs/WHATS-NEW.md).

### Added

- `/teach`: a course over several sessions (goal, sources, short interactive lessons, reference sheets, glossary, learning notes), with every course file in your data repository. Typed only. Adapted from Matt Pocock's `teach` skill ([mattpocock/skills](https://github.com/mattpocock/skills), MIT License); the licence is in `.claude/skills/teach/LICENSE-MIT.txt` and `NOTICE` credits it.
- `scripts/rules-ab.py`: tests a change to your instructions in real, sealed sessions, old against new, scored by a blind judge; also shows which rules loaded on which tool call.
- `scripts/context-floor-audit.py sessions`: what fills the context window across your recent sessions, as totals only.

### Changed

- The always-on rules say the same thing in less text: procedures, history and duplicates moved out to the files the rules point at.
- `/pitch` (investor, update, keynote), `/image` (prompt, generate) and `/linkedin` (post, series, archive) replace eight similar skills. The old names (`/investor-pitch`, `/investor-update`, `/keynote-deck`, `/image-prompt`, `/flux-image`, `/linkedin-post`, `/linkedin-series`, `/linkedin-archive`) remain as typed shortcuts.
- Eight tools run only on their typed name: `/context7`, `/docparse`, `/google-contacts`, `/memory-hygiene`, `/pencil-export`, `/playwright`, `/radar`, `/setup-browser-cookies`.
- The skill router is a short policy plus a collision map; the full table moved to `reference/skill-router/<category>.md`. `scripts/skill-trigger-test.py --competitive` tests routing the way a live session chooses.
- Hindsight recall answers come back compact by default; `verbose` returns the full record.
- The rule-inventory and secret-baseline checks run in `scripts/push-all.py` before a push, not only in CI afterwards.
- `scripts/review-branch.py` reviews code first and splits a large change into parts instead of cutting it.
- `scripts/herdr-brief.py` sends a yard brief only when a `/goldfish ready` review covers its exact text.
- A commit message carrying a Claude co-author line is refused.

### Fixed

- `install.sh` acts only on the data repository it creates. A `HEADING_OS_DATA` inherited from another installation on the same machine used to send the hook step to that installation's data repository; the installer now points the variable at its own data repository before any step, warns when an inherited value differs, and checks discovery with the variable unset, as a new shell will find it.
- `/dream` records its consolidation step again: `scripts/retire-memory.py` writes the trace row itself, which the overlay write guard refused from an inline script.
- `scripts/hindsight-sync.py blocked list` shows a version-cleanup batch the safety limit blocked, and a confirmed command runs it; before, nothing could release it.
- Deleting a Telegram message is its own action in the approval gate, released by a delete instruction rather than a send instruction.
- A request to compare with an unnamed competitor routes to `/competitor-intel`, which asks which competitor first.
- The status line in a yard names the yard once instead of "branch on branch"; the automatic continuation message is a few lines long.

## [3.1.0] - 2026-10-27

The tag was re-cut on 2026-10-28 on a single commit, and the release includes `/goldfish`.

### Added

- `/goldfish`: a cold read of one document or change by a reviewer that starts without your conversation, your instruction files or memory, against a written standard per mode (plan, reader, ready, proposal, drift, code). Its standards are adapted from Google's [Elephant-Goldfish Model](https://github.com/google/elephant-goldfish-model), licensed Apache-2.0.
- Guides for everyday use in `docs/`: `WORKING-WITH-HEADING-OS.md`, `SKILLS.md` with one page per skill group (`SKILLS-INTEL.md`, `SKILLS-COMMUNICATION.md`, `SKILLS-CONTENT.md`, `SKILLS-STRATEGY.md`, `SKILLS-DAILY.md`, `SKILLS-SYSTEM.md`), `RULES-AND-PROTECTIONS.md` and `WHATS-NEW.md`. The same guides are online at [headingos.com/docs](https://headingos.com/docs/).
- Seven skills that read your company from your own records: `/ceo-intel`, `/competitor-intel`, `/market-brief`, `/intel-briefing-newsletter`, `/investor-pitch`, `/investor-update` and `/keynote-deck`. With `/goldfish`, the tree ships 70 skills, up from 62.
- `CHANGELOG.md`, `SUPPORT.md` and `CONTRIBUTING.md`.
- A README section on the [VIP licence](https://headingos.com/vip.html), and a "Status" section with the version.
- The README opens with what changes on day one, and its VIP section says what the licence adds to the public version, as [headingos.com](https://headingos.com) does.
- The README names HEADING OS the personal project of [Misha Hanin](https://www.linkedin.com/in/mishahanin/) and [Jochanan Sommerfeld](https://www.linkedin.com/in/jochanansommerfeld/), co-architect of the whole HEADING OS system, as [headingos.com](https://headingos.com/about.html) does; `NOTICE` carries the same credit.

### Changed

- Versions follow Semantic Versioning, starting at 3.1.0.
- The README no longer calls HEADING OS "source-available"; it says what the licence allows, as [headingos.com/license.html](https://headingos.com/license.html) does. `LICENSE` is unchanged, and `NOTICE` changes only by the co-architect credit.
- Security reports go to `admin@headingos.com` with the subject line `HEADING OS security`, as on [headingos.com/security.html](https://headingos.com/security.html). GitHub private vulnerability reporting works too once the repository is public.
- The issue form's contact links point at the guides and the security page on headingos.com.
- The pinned versions of the GitHub Actions used by CI were brought up to date.
- The authors' credit in the README, `NOTICE` and this file links [Misha Hanin](https://www.linkedin.com/in/mishahanin/)'s profile as well as the co-architect's.
- A continuation after `/clear` follows the handoff's "Safe resume" block.

### Fixed

- The repository's own CI checks failed on every run from v2026.10.1 to v2026.10.3, because they looked for files this tree does not ship and missed the files it adds. The build now adapts them to what it ships; no check was weakened.
- `install.sh` ranked the dated tags above `v3.1.0`, because 2026 is a larger number than 3, so it would have kept installing `v2026.10.3`. It now picks the newest versioned tag, and falls back to the dated ones only while none exists.

### Removed

- Business framing and machine names from the maintainer's own installation, found in shipped skills, rules, scripts and comments. The release build now refuses any such term, in a file's text or its path.
- The CI step that checked hashes of vendored skills, since no vendored skill ships.

## [v2026.10.3] - 2026-10-26

### Changed

- The six tool guides (`HINDSIGHT.md`, `LIFIC.md`, `HERDR.md`, `CLIPROXY.md`, `AGENTVIEW.md`, `YARDS.md`) rewritten from short notes into full guides for a new user on Linux, WSL or macOS.

### Fixed

- A wording fix in the Lific rule.
- A fix in the yard preparation script that Herdr runs each time it creates a yard.

## [v2026.10.2] - 2026-10-26

### Changed

- The README rewritten for an executive with no technical background, with three illustrations in `docs/assets/`.
- The contact address in `LICENSE` and `NOTICE` moved to the `headingos.com` domain. `NOTICE` now says that the `*.example.*` files are empty templates and that every name of a person or an organisation in the documentation and the test fixtures is invented.

### Fixed

- `docs/INSTALL.md` gives the macOS commands for `git` and `gh`.
- `docs/INSTALL.md` explains how `/backup` and `scripts/push-all.py` behave with a data repository created with `--local-data`, and how to give it a remote.
- `install.sh` picks the newest release only among tags of the form `vYEAR.MONTH.N`, and sorts them in a way that also works with the `sort` that ships on macOS.

## [v2026.10.1] - 2026-10-26

### Added

- The first release of the Official distribution: the engine without its private history, as one snapshot commit, with 62 skills.
- `install.sh` and `docs/INSTALL.md`.
- The first versions of the six tool guides: Hindsight, Lific, Herdr, CLIProxyAPI, AgentView, and the HELM and yards method.
- The empty data template, `heading-os-data-template`, from which `install.sh` builds your private data repository.
- CI workflows for tests, a dependency audit and an OpenSSF Scorecard.

[3.1.0]: https://github.com/HEADING-OS-Official/heading-os/compare/v2026.10.3...main
[v2026.10.3]: https://github.com/HEADING-OS-Official/heading-os/tree/v2026.10.3
[v2026.10.2]: https://github.com/HEADING-OS-Official/heading-os/tree/v2026.10.2
[v2026.10.1]: https://github.com/HEADING-OS-Official/heading-os/tree/v2026.10.1
