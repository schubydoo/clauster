---
default: minor
---

Direct Sessions are no longer experimental, and on Linux and macOS they now run on the stream keeper, a helper built into Clauster. claustrum is deprecated, and Clauster 2.0 removes it. Turn Direct Sessions on with `hosted.enabled`. The old `claustrum.enabled` switch still works until you set the new one, and the config editor moves it for you on save. `hosted.transport` selects what runs them, and Clauster deletes the stream keeper folder of a forgotten or resumed session after `logs.retention_max_age_days`. Windows stays on claustrum for now: by 2.0, Clauster either drops Direct Sessions on Windows or finds another way to run them, so open an issue if you rely on them there. If a Direct Session runs on claustrum, read UPGRADING before you upgrade.
