---
default: minor
---

A running bridge's debug log now rotates at `logs.bridge_log_max_size_mb` and keeps `logs.keep_rotated` copies, the new `logs.stderr_log_max_size_mb` key sets the `.stderr.log` cap, and the docs describe the CLI-owned `bridge-transcript-cse_*.jsonl` files in the logs folder.
