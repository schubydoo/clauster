---
default: patch
---

On Windows, Clauster now writes workspace trust and local-scope MCP settings under the `C:/proj` project key that Claude Code reads, and copies an older `C:\proj` trust grant to it when a session starts; local-scope MCP servers saved under the old key no longer show and must be added again.
