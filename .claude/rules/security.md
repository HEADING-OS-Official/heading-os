<!-- version: 2.2.0 | last-updated: 2026-12-07 -->
# Workspace Security Policy

Last Updated: 2026-12-07
Last Verified: 2026-08-20

**Data addresses.** A name in backticks below is a LOGICAL name, not a path. Resolve it with `python scripts/data-path.py path <name>` before the file operation and use what it prints.

## Never Write Secrets to Tracked Files

NEVER write passwords, API keys, tokens, session data or credentials to any file that is (or could be) tracked by Git, including `reference/`, `scripts/`, `config/` and `.claude/` files; `.env.example` at the repository root (placeholder values only); every record in the data repository (knowledge, context, CRM), which is tracked too; and any markdown, YAML, JSON or code file in the workspace.

## Where Secrets Belong

| Secret Type | Storage | Access Method |
|---|---|---|
| API keys | `.env` (gitignored) | `load_api_key()` from `scripts/utils/api.py` |
| Account passwords | Password manager (1Password/Bitwarden) | NEVER in workspace files |
| OAuth tokens | `.sessions/` (gitignored) | Auto-refreshed by scripts |
| Session files | `.sessions/` (gitignored) | Script-managed |
| Browser cookies | `browser-cookies` (the runtime store's `cache` and `tmp` kinds are gitignored in the overlay) | `/setup-browser-cookies` |

In documentation, refer to a credential as "Stored in password manager (1Password/Bitwarden)", "See `.env` (`HUNTER_API_KEY`)" or "Auto-managed in `.sessions/`"; never include the actual value, even partially.

## The two gates you can disarm

Hooks, scanners and the push wall block whether or not you have read about them. Two of them you can switch off by hand, so do not:

- **Never pass `git commit --no-verify` (or `-n`).** It skips every commit gate.
- **Never set `core.hooksPath`.** It can silently bypass every hook.

Run `pre-commit install` once per fresh clone or relocation, or the commit gates are not armed. `python scripts/install-hooks.py --check` verifies it: it exits non-zero unless the hook file git would actually run (following `core.hooksPath` rather than assuming `.git/hooks`) exists, carries the pre-commit framework's marker and is executable. It does NOT run the hook, so it cannot tell whether the hook still matches `.pre-commit-config.yaml` or whether its checks pass.

When a commit hook blocked your commit, a credential is due for rotation, or a secret was committed, read `reference/security-incident-response.md` before acting: it holds the unblock steps, the rotation table and the incident order. Rotate a committed credential first, then scrub history.

Security-critical files are enumerated once, in `AGENTS.md` ("Which files are security-critical here"); add a file there, never here. A change to one earns a second read and a test that fails without it. No per-file gate stands behind it, so do not describe one.

Layer detail (the six hooks and gates, what each refuses, the denial log): `SECURITY-MODEL.md` § 6; hook by hook: `HOOKS-REFERENCE.md`; both under registry name `spec-docs`.
