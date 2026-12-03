---
default: patch
---

Project discovery no longer waits on a `projects_root` folder that does not answer: Clauster skips the folder after 1 second, logs a warning, and checks it again when it answers.
