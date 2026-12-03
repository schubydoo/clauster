---
default: patch
---

The docs for `claude.startup_grace_seconds` now say that it starts after the 15-second readiness wait, so a bridge that never registers shows Failed to start about 15 seconds plus that value after the spawn.
