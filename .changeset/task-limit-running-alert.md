---
default: minor
---

When the task limit of a running scoped bridge refuses a process or thread start, its card shows the count, and the new `notifications.notify_on_task_limit` toggle and `task-limit` webhook event (both off by default) alert at most once per bridge process in 10 minutes.
