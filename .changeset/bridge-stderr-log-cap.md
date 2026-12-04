---
default: patch
---

A standard bridge that this release starts has its `.stderr.log` cut back to its startup output once it passes 1 MiB, and a bridge that dies during startup shows its stderr reason on the card also when it ends Crashed or Interrupted.
