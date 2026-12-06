---
default: patch
---

On Windows, Stop on an Interactive Session or a `claude --bg` job now runs `claude`'s orderly shutdown (Ctrl-C into the ConPTY, or `claude stop`) instead of a hard kill.
