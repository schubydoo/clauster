---
default: minor
---

The environment reaper now says how many environments it did not consider because they are outside this instance's `projects_root`: an `out_of_scope` field in `GET /api/environments/ghosts`, a line in the dashboard panel, and a count in the `clauster reap-environments` summary.
