# Lethal-Trifecta Control - Outbound Send Is Always Human-Gated

Last Updated: 2026-12-07
Last Verified: 2026-08-20

Always-active security rule. An agent that holds private data (leg 1), reads untrusted content (leg 2) and can send externally (leg 3) can be steered into exfiltrating the first through the third, so leg 3 stays permanently human-gated: anything that can send to the outside world is ALWAYS gated behind an explicit human approval and NEVER sent autonomously. One bounded exception follows: self-notification.

Threat model, and why legs 1 and 2 cannot be removed: `SECURITY-MODEL.md` § 1 under registry name `spec-docs`. Mechanical enforcement (the `send_capable -> gated` floor, the unclassified-type fail-safe, their tests): `.claude/rules/tiered-risk.md` and `scripts/utils/tool_risk.py`.

## The control (non-negotiable)

Outside the one exception, every outbound send is drafted, never auto-sent:

- The Action Queue routes any send-capable card to the `gated` tier. The send is SYNCHRONOUS and terminal-native: the CEO's typed `scripts/action-queue.py approve <id>` IS the explicit human approve click, and the send happens in that same command; there is no autonomous background send. `send_card` still refuses anything that does not resolve `gated`.
- A skill or daemon that produces an outbound message produces a **draft** for review; it never calls the send transport itself as an autonomous step.
- New automation that gains a send capability inherits this control: add any new outbound-capable `action_type` to `send_capable` in `config/tool-risk.json` so it floors at `gated`. Forgetting fails safe: an unclassified type resolves `gated`.

## The first exception: self-notification

A notification to the operator's OWN sink is not a leg-3 send (leg 3 is reach to a third party), so the six timer-driven notifiers and the checkpoint hook fire without a click.

`scripts/utils/telegram_notify.py` refuses every recipient outside the operator's own configured sinks. No other send path inherits this exception; never widen that transport to a recipient that arrived through the running process; before changing how its allowlist is resolved, read `reference/lethal-trifecta-detail.md`.

Advisory layers (e.g. the R5b pre-approval critique, `scripts/utils/draft_critique.py`) may annotate a queued draft but never approve, dismiss or send it; the mandatory human click is the only path from draft to sent.
