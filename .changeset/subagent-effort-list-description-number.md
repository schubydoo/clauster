---
default: patch
---

The Subagents editor saves `effort: [high]`, which Claude Code reads as `high`, and refuses a `description` that Claude Code reads as a number, such as `1e3`, with a hint to quote it.
