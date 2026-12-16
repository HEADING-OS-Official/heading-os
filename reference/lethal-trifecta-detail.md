# Lethal trifecta: the self-notification exception written out

The self-notification boundary's limit, which the always-on rule bounds and defers here.

Consumed by: .claude/rules/lethal-trifecta.md

Last Updated: 2026-12-07

## How the self-notification allowlist is resolved

`scripts/utils/telegram_notify.py` resolves an allowlist of the operator's own sinks from the ENVIRONMENT (pinned by `HEADING_OS_SELF_TELEGRAM_TARGET`, else the per-feature `*_TELEGRAM_TARGET` set) and REFUSES any other recipient with a logged `REFUSED` line and no send. Absent, blank or unrecognised configuration refuses; it never falls back to sending somewhere.

That closes a recipient a caller can produce WITHOUT touching the environment, the shape a prompt-injected instruction reaches for: a literal in a caller, a value derived from fetched content, an argument handed in by a skill. It does NOT close a value the running process assigned to one of those names: the read is `os.environ`, not the `.env` FILE, so such a value is indistinguishable from one the operator typed (measured 2026-09-01).

Nothing may widen that transport to carry a recipient that arrived through the running process rather than from the operator's own configuration: a rule for whoever edits this next, not a property the code checks. No other send path inherits this exception.

## What the self-notification boundary does NOT close

Read this before changing how `scripts/utils/telegram_notify.py` resolves its allowlist.

The read is `os.environ`, not the `.env` FILE, so a value the running process assigned to one of those names is indistinguishable from one the operator typed. Reading the file instead is a WORSE trade, not a better one: `tests/conftest.py` contains the whole suite by blanking those names in `os.environ`, so a file-reading resolver would let a test run message the operator, and a systemd unit passing the target via `Environment=` would go dark. An adversary who can assign to `os.environ` in this process can also call `TelegramBot` directly and skip this module, so the boundary buys nothing against that one. Do not "harden" it to a file read without settling both of those first. The reasoning lives in full at `own_targets()`.
