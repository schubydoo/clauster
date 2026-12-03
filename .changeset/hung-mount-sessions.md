---
default: patch
---

A session or bridge in a folder that does not answer no longer freezes the dashboard, and a `projects_root` that does not answer within 1 second now fails the config load (so `clauster doctor` reports it, Clauster exits at start, and a config save is refused) instead of waiting on it.
