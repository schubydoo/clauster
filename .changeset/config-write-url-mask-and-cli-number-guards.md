---
default: patch
---

The Settings tab refuses a save that keeps a masked value while a `url` beside it changes, and MCP saves that run `claude mcp` refuse a `~/.claude.json` holding `1e400`, `Infinity`, `NaN` or an integer past the double range instead of letting the CLI rewrite it as `null`.
