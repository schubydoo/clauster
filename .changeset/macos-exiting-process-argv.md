---
default: patch
---

On macOS, a process that exits while Clauster reads its command line no longer raises an error out of the liveness and kill checks. Clauster reads it as not running.
