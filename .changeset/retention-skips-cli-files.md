---
default: patch
---

`logs.retention_*` no longer deletes or counts the files the `claude` CLI writes in the logs folder (session transcripts, session debug logs, the `latest` link), so delete those yourself: see the operations guide.
