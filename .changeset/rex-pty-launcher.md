---
default: minor
---

New opt-in `claude.pty_launcher: rex` runs each Interactive Session bridge in a tab of a [Rex](https://superlogical.com) session instead of Clauster's own PTY keeper, so you can watch the live terminal and type into it from the Rex app while Clauster still starts, stops, resumes and reattaches the bridge and claude.ai still reaches it. Clauster keeps one Rex session per project, labeled `clauster:<project>`, with one tab per bridge. It works on Linux and macOS with a Rex server that you start yourself, and the default stays `native`. Rex keeps each tab's scrollback unredacted and saves its environment. So if a variable name in that environment looks like a credential, Clauster refuses the launch. Read [Running the bridge in a Rex tab](https://schubydoo.github.io/clauster/latest/architecture/#running-the-bridge-in-a-rex-tab-claudepty_launcher-rex) for the setup and the caveats before you turn it on.
