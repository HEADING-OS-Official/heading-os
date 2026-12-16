# Security: a blocked commit, credential rotation and a committed secret

Three procedures that the always-on rule points here for. Each fires at one moment: a commit hook blocked a commit, a credential is due, or a secret was committed.

Consumed by: .claude/rules/security.md

Last Updated: 2026-12-07

## If a commit hook blocks your commit

1. Remove the secret from the file
2. Move it to `.env` or password manager
3. Re-stage and commit (never with `--no-verify`)

## Credential Rotation

| Credential | Rotation | Owner |
|---|---|---|
| Exchange password | Every 90 days | Operator |
| OSINT service passwords | Every 90 days | Operator |
| API keys (Anthropic, etc.) | On compromise only | Operator |
| Google OAuth tokens | Auto-refresh | Scripts |
| Telegram session | On compromise only | Operator |

## Incident Response

If a secret is accidentally committed:
1. **Rotate the credential immediately** (before scrubbing history)
2. Scrub from Git history: `git filter-repo --replace-text expressions.txt --force`
3. Re-add remote: `git remote add origin <url>`
4. Force-push: `git push --force origin main`
5. Document the incident under the registry name `security-incidents` in the data overlay, resolving it rather than typing it: `python scripts/data-path.py path security-incidents`, then `YYYY-MM-DD-{slug}.md` beneath it. Never a typed directory.
