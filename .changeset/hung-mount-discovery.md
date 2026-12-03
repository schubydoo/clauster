---
default: patch
---

Project discovery no longer blocks the server on a folder in `projects_root` that does not answer: it skips the folder after 1 second and checks it again only when it answers.
