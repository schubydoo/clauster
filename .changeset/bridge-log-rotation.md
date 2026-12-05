---
default: minor
---

Rotate a running bridge's debug log at `logs.bridge_log_max_size_mb` (keeping `logs.keep_rotated` copies), add `logs.stderr_log_max_size_mb` for the `.stderr.log` cap, and document the CLI-owned `bridge-transcript-cse_*.jsonl` files.
