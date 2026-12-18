---
default: patch
---

The Docker image now pins busybox, shadow and uv separately for amd64 and arm64, so the amd64 image keeps its newer security fixes while the arm64 packages catch up.
