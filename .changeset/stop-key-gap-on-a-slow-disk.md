---
default: patch
---

On Windows, the two Ctrl-C keys that stop a pty bridge now stay at least 0.4 s apart when the disk is slow, so claude reads them as two presses.
