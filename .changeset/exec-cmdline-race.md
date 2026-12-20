---
default: patch
---

A bridge, keeper or agent that Clauster checks while it is still starting (for example a `claude` that starts through `/usr/bin/env` in a Rex tab) is no longer read as dead, which marked a running bridge's card as an error.
