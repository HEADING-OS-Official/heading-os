---
name: sync
description: "Alias of /backup pull. Typed by the operator only."
disable-model-invocation: true
argument-hint: "(no arguments)"
allowed-tools: "Read, Bash(git -C * pull --ff-only)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "3.0"
x-heading-routing:
  category: Operations
  label: /sync
  triggers:
    - NEVER auto-trigger. Explicit `/sync` only; runs /backup pull.
  exclusions: []
  router: manual
---

Read `.claude/skills/backup/SKILL.md` and follow its section `## pull`, and no other section of that file. Do not start `/backup` through the Skill tool: that skill is typed by the operator only. This command commits nothing and pushes nothing. It no longer backs up after the pull. It takes no argument: when one is typed, say that this command takes none, and stop.
