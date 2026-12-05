---
default: patch
---

Plugin and marketplace actions refuse a `~/.claude.json` that holds a number the `claude plugin` CLI would rewrite as `null`, and the Settings tab refuses a save that changes `env.ANTHROPIC_BASE_URL` while a credential sent to it is still masked.
