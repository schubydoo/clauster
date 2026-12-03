---
default: patch
---

A standard bridge's `.stderr.log` now stays under a fixed 1 MiB cap while it runs, and a bridge that dies during startup shows its stderr reason on the card also when it ends Crashed or Stopped.
