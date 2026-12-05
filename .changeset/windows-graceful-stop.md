---
default: patch
---

On Windows, stop an Interactive Session through its keeper (Ctrl-C into the ConPTY) and a `claude --bg` job with `claude stop`, so both run `claude`'s orderly shutdown instead of a hard kill, and detect a live `--bg` worker from its FILETIME `procStart`.
