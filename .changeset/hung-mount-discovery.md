---
default: patch
---

A folder in `projects_root` on a mount that does not answer no longer freezes the server: project discovery skips it after 1 second and checks it again only when it answers.
