---
default: patch
---

Skill and subagent frontmatter refuses an anchor name that YAML 1.1 and Claude Code end in different places (`&https://x/a hello`), saves a tab after `|` or `>`, and the Subagents list shows the description of a file with such a tab.
