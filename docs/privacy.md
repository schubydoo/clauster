# Privacy & data at rest

Clauster sends **no telemetry, ever** — there is no analytics, crash reporting,
or usage beaconing in the code. The only outbound network traffic is the work
you ask for: cloning a repository, the gated ghost-environment reaper, the archive step
of Force restart, the session check before a *Server Mode* Restart or Resume (see the
bridge pointer row below), and the `claude` bridge talking to its first-party API. See
[Security](security.md) for the auth, trust, and redaction model.

That covers what *leaves* the host. This page covers what Clauster keeps **on
disk locally** — every at-rest artifact, what it contains, how long it lives,
and how to purge it. The bridge transcripts that `claude` itself writes are
included because Clauster reads them (for the cost badge) even though it does
not author them.

!!! info "Two roots"
    Almost everything Clauster writes lives under your configured **`state_dir`**
    (default `~/.clauster`). The session **transcripts** and background-agent
    state are written by the `claude` CLI under **`~/.claude/`** in the runtime
    user's home — Clauster only reads those.

## At-rest inventory

The paths below assume the default `state_dir` of `~/.clauster`; substitute your
configured value if you changed it.

| Artifact | Path | Contains | Lifetime |
| --- | --- | --- | --- |
| Persistence database | `~/.clauster/clauster.db` | The SQLite database that backs all runtime persistence: the per-bridge records, the hosted-session (Direct Session) records, and the session-event history described below. The same fields the legacy JSON files held — bridge label, intentional-stop flag, spawn / permission / resume modes; hosted `claude` session uuid, reattach replay cursor, log path, and project / label / permission mode. A hosted record also holds each permission prompt the agent was waiting on at the last save, with its tool input **unredacted** (an allow sends that input back to the agent), until the prompt is answered, the session stops, the agent is found gone, or the record is resumed, killed or forgotten; the transcript of `claude` holds the same input. Copies of `clauster.db` keep it longer: the pre-migration snapshots in `backups/`, a `clauster backup` archive, and the database file itself until SQLite reuses or vacuums the freed pages. Bridge records also keep the `(pid, process-start-time)` pair the bridge last ran under — kept after the bridge stops, because that pair is what tells one project's records apart on a restart — and, while a pty bridge is running, its keeper pid and that keeper's process-start time, plus, for a pty session whose git worktree name is not derivable from its id, that explicit worktree name. The environment id, session URLs, and status are **re-derived live** and are not persisted here. | Created on first run; stable across restarts. A stopped or crashed bridge's record is kept **until you Forget it** — nothing prunes bridge records automatically. **Forget** drops only that bridge / session record — it does not touch the session-event history (see the next row). |
| Session-event history | `~/.clauster/clauster.db` (`session_events` table) | An append-only row per bridge / session lifecycle transition: project name, mode (`standard` / `pty` / `hosted`), kind (`spawned` / `ready` / `ended` / `crashed`), and a non-reversible hashed `session_ref` grouping one session's rows. Terminal rows (`ended` / `crashed`) also carry a cumulative cost / token snapshot (`cost_usd`, input / output / cache tokens). No raw session id is stored. Powers the Projects "last used / cost" sort. | Append-only; **not** pruned or rotated, and **not** removed by **Forget** — cleared only when the parent project is deleted (cascade) or the database is reset. |
| Legacy bridge state (import source) | `~/.clauster/state.json` → `state.json.imported` | The pre-database per-project bridge store. On the first boot onto the database its rows are imported into `clauster.db` and the file is renamed `state.json.imported` (kept, not deleted). No longer written by Clauster after the import. | Present only on installs that predate the database; renamed `*.imported` once imported. |
| Legacy hosted state (import source) | `~/.clauster/hosted_state.json` → `hosted_state.json.imported` | The pre-database hosted-session store. Imported into `clauster.db` on the first database boot and renamed `hosted_state.json.imported`. No longer written after the import. | Present only on installs that predate the database; renamed `*.imported` once imported. |
| Legacy state copies | `~/.clauster/state.json.bak`, `state.json.corrupt.bak` (and the `hosted_state.json` equivalents) | One-time copies of a legacy file Clauster could not act on as-is: `.bak` before it coerced a mismatched `schema_version` (older or newer), `.corrupt.bak` — a byte-exact copy — when the file could not be used as a store at all: undecodable bytes, unparseable JSON, or JSON that parses to the wrong shape. `.bak` holds the pre-coercion file's text; `.corrupt.bak` holds that file's bytes exactly as found, whatever they turned out to be. Either can carry the hosted store's `claude` session uuid, so both are written `0600` regardless of the mode the legacy file itself carried. | Taken at most once each and never rewritten. **Not** renamed `*.imported` with the original. Clauster never deletes them, so delete them yourself once you no longer need the recovery source — but note `clauster restore --force` puts the archive's `state_dir` back, so a copy the archive does not contain is gone (see [Recovering from a corrupted state database](operations.md#recovering-from-a-corrupted-state-database)). |
| Session secret | `~/.clauster/session.secret` | The HMAC key that signs login-session cookies (`0600`). Not personal data, but a credential. | Created on first run; stable across restarts unless deleted (deleting it logs everyone out). |
| Session epoch | `~/.clauster/session.epoch` | A monotonic counter used to invalidate all sessions at once. | Persists; bumped on a global logout. |
| Config-change audit | `~/.clauster/config_audit.log` | One JSON line per in-dashboard config-write (every surface — `CLAUDE.md`, settings, permissions, hooks, MCP servers + approvals, subagents, skills, plugins, marketplaces): the surface, scope, target file, action, actor, and the top-level **key names** touched (never the values). The `CLAUDE.md` editor additionally records the byte size and a SHA-256 of the content (not the content itself); MCP-server and plugin writes additionally record which config files the change touched (each by path + SHA-256 + byte size, never the file contents) plus the `claude mcp`/`claude plugin` command it ran, recorded **shape-only** — the verb, server/plugin name, and scope, with any serialized entry reduced to its key names (every value masked). No config value is ever written to the trail. | Append-only, JSON-lines. Size-rotated by Clauster (#1011): at ~5 MB the current file becomes `config_audit.log.1`, older files shift up, and anything past 5 rotated files is dropped — so the audit trail is bounded at ~30 MB rather than growing forever. |
| Bridge debug logs | `~/.clauster/logs/<name>-<ts>-<seq>.log` | The `claude` bridge's `--debug-file` output. May contain the session deep-link URL (which embeds session / environment ids). | Rotated while the bridge runs. When the file passes `logs.bridge_log_max_size_mb` (default 10 MB), Clauster copies it to `<name>-<ts>-<seq>.1.log` and cuts the live file back to its first 256 KiB of lines plus a note. Older copies move up one number, and Clauster keeps `logs.keep_rotated` copies (default 5). The copies are `0600`, like the live log. The startup lines stay in the live log, because they name the ids that the live log view masks. A line that the bridge writes during the copy can be lost. Only the running Clauster service rotates, on each poll, and not while the bridge is still starting up. Clauster does not rotate the `<name>-<ts>-<seq>-<session id>.log` debug logs that the session processes of the bridge write. If the log shows that the bridge does not append to it, Clauster stops rotating that log and logs a warning. Whole log **sets**, rotated copies included, are also auto-pruned by `logs.retention_max_age_days` (default 30: a spawn's set is deleted on the next spawn once its newest file is older than this), `logs.retention_max_files`, and `logs.retention_max_total_mb`. The prune skips the files that the `claude` CLI writes in the same folder (the next rows). |
| Bridge stderr | `~/.clauster/logs/<name>-<ts>-<seq>.stderr.log` | The bridge's stdout/stderr (startup and controller-auth errors the `--debug-file` does not capture). | Same `logs/` directory; cleaned up alongside the bridge logs. Capped at `logs.stderr_log_max_size_mb` (default 1 MB) while the bridge runs: the status screen of the bridge redraws on stdout all the time, so on each poll Clauster cuts a larger file back to its first 64 KiB of full lines and adds a note. The bridge writes its new output after the note. The cap applies only to a file that starts with Clauster's `[clauster] stdout and stderr of this bridge` line. A Clauster without the cap wrote no such line, so a bridge that it started keeps a file that grows until the bridge stops. Only the running Clauster service cuts a file, and not while the bridge is still starting up. |
| Private raw log | `~/.clauster/logs/<name>-<ts>-<seq>.raw.log` | Only written when `logs.redact_session_url: true`. The verbatim (unredacted) parse-source kept `0600`; the public `.log` becomes a redacted mirror. | Same lifetime as the bridge log it shadows. Clauster rotates this file in place of the public `.log`, into `0600` verbatim copies `<name>-<ts>-<seq>.raw.<n>.log`, and the public `.log` follows the cut file on the next poll. |
| PTY keeper sidecar | `~/.clauster/logs/<name>-<ts>-<seq>.keeper.json` | For **pty**-mode bridges: a small discovery file recording the bridge pid, its start time, the session id, and the `claude.ai/code` connect URL so a restarted Clauster can re-find the bridge. | Lives beside the bridge log; superseded on each new pty launch for that bridge. |
| Keeper stdout | `~/.clauster/logs/<name>-<ts>-<seq>.keeper.log` | The PTY keeper sidecar's own stdout/stderr. | Same `logs/` directory. |
| Bridge transcripts | `~/.clauster/logs/bridge-transcript-cse_<id>.jsonl` and compressed `.jsonl.gz` copies | Written by the `claude` CLI, not Clauster, into the Clauster logs folder: a transcript of a session that a bridge runs, with the conversation content. | Owned by the `claude` CLI. Clauster does not write, cut, rotate, read or delete these files, so no size key applies to them. The `logs.retention_*` prune skips them. A file grows for as long as its session runs and stays until you delete it. See [Files the `claude` CLI writes in the logs folder](operations.md#bridge-transcripts) for how to delete them. |
| Session debug logs | `~/.clauster/logs/<name>-<ts>-<seq>-<session id>.log` (`<name>-<ts>-<seq>.raw-<session id>.log` with `logs.redact_session_url: true`), the CLI's `.log.1` copy, compressed `.gz` copies, and the `latest` link | Written by the `claude` CLI, not Clauster: the debug log of each session process of a bridge, and a link to the newest debug log. Can contain session ids. | Owned by the `claude` CLI. Clauster does not rotate or delete these files. The `logs.retention_*` prune skips them, so they stay until you delete them. See [Files the `claude` CLI writes in the logs folder](operations.md#bridge-transcripts). |
| Stream keeper folders | `~/.clauster/stream-keeper/<id>/` | One folder per Direct Session on the stream keeper (Linux and macOS): the keeper's record (`keeper.json`), the stdin FIFO, and the `claude` output logs. The logs hold the output as `claude` wrote it, without redaction. Folder `0700`, files `0600`. | The output logs are capped at `logs.stderr_log_max_size_mb`. While Direct Sessions run on the stream keeper, Clauster removes the folder of an ended session at startup and then every hour, once nothing in it changed for `logs.retention_max_age_days` (default 30, `0` keeps every folder). It keeps the folder of every session that is still in the dashboard list, so a folder goes only after you forget or resume its session. It also keeps the folder of a `claude` or keeper that it cannot prove ended, and a folder whose record it cannot read. With Direct Sessions off, or on claustrum, or when the startup restore of Direct Sessions fails, the folders stay until you delete them. |
| Claustrum socket + token | `~/.clauster/claustrum/daemon.sock` (and the daemon's auth token) | Present only when Direct Sessions run on the deprecated `claustrum` transport: the AF_UNIX socket and the token the daemon authenticates with. | Created when the daemon is spawned; the daemon is intentionally left running across Clauster restarts. |
| Session transcripts | `~/.claude/projects/<sanitized-cwd>/<uuid>.jsonl` | Written by `claude`, **not** Clauster: the full conversation transcript per session. Clauster reads these in three places: the per-project cost / token badge, the read-only **Transcripts** viewer, and — **new in 1.1** — restoring a Direct Session's View pane when it reattaches after a restart. | Owned by the `claude` CLI; Clauster never deletes them. |
| Bridge pointer | `~/.claude/projects/<sanitized-cwd>/bridge-pointer.json` | A pointer `claude` writes linking a directory to its active session and environment. Before a Restart or Resume of a *Server Mode* bridge (also through the MCP `resume_session` tool), Clauster reads that session from the Anthropic API with your `claude` login. Only if the session is archived or deleted does it also read your list of sessions. The requests carry your login token, your organization id and the session id. If no other session in the environment is open, Clauster removes the session id from the file, keeps the environment id, the bridge pid and the identity fields, and saves a `bridge-pointer.json.bak` copy first. A plain start and Force restart do not run this check. Clauster makes the same rewrite when a bridge log shows that the session a restart reattached was archived or deleted. | Owned by the `claude` CLI. Clauster does not delete a pointer that has an environment id. For a non-live pointer older than 14 days, it removes the session id and keeps the environment id. |
| Background-agent state | `~/.claude/jobs/<id>/state.json` | Written by `claude --bg`: per background-session state the agent-view panel renders. | Owned by the `claude` CLI. |
| Background-agent roster | `~/.claude/daemon/roster.json` | Written by `claude`: the live background-worker roster (pid + start time). | Owned by the `claude` CLI. |

!!! warning "What can identify a session"
    The session and environment ids (and the deep-link URL that embeds them) act
    as **bearer-equivalent credentials** for a live session. Clauster keeps them
    out of the WebSocket log stream by default (see
    [Log redaction](security.md#log-redaction)), but they are still recorded on
    disk as operational state — in the pty keeper sidecars and, unless
    `logs.redact_session_url` is set, the on-disk bridge log. Protect them with
    `state_dir` filesystem permissions.

## How to purge

All Clauster-owned state lives under `state_dir`, so the bluntest reset is to
remove that directory while the app is **stopped**.

!!! danger "Stop Clauster first"
    Purging files out from under a running Clauster (or a live bridge) can leave
    orphaned bridge processes. Stop all bridges and Direct Sessions from the
    dashboard and stop the Clauster service before deleting anything. A stream
    keeper keeps its `claude` process running after Clauster stops.

- **Forget a single bridge** — the dashboard **Forget** action removes the
  bridge's record from `clauster.db`. Its log files in `~/.clauster/logs/` are
  not auto-deleted; remove them by name if you want them gone. Forget is the
  *only* thing that deletes a bridge record: a stopped or crashed one keeps its
  card across restarts until you forget it.
- **Clear all bridge logs** — delete `~/.clauster/logs/` (recreated on the next
  spawn). This also clears the keeper sidecars and stderr/raw logs. By default
  old log sets are already auto-deleted after `logs.retention_max_age_days`
  (default 30) on each new spawn, so most stale logs prune themselves. The
  transcripts and session debug logs that the `claude` CLI writes there are
  not pruned. Delete them yourself, and only when no running session writes
  them (see [Files the `claude` CLI writes in the logs folder](operations.md#bridge-transcripts)).
- **Clear Direct Session output** — each Direct Session on the stream keeper keeps
  its output, without redaction, in a folder under `~/.clauster/stream-keeper/`.
  While Direct Sessions run on the stream keeper, Clauster removes the folder of a
  forgotten or resumed session after `logs.retention_max_age_days` (see the
  inventory row above for the exceptions). To remove one sooner, first stop the session,
  then forget it in the dashboard, then delete its folder.
- **Reset all login sessions** — delete `~/.clauster/session.secret` and
  `~/.clauster/session.epoch`; everyone is logged out and a fresh secret is
  minted on the next start.
- **Clear the config-change audit history** — delete
  `~/.clauster/config_audit.log` **and its rotated files**
  `~/.clauster/config_audit.log.1` … `.5` (the log is size-rotated, so history
  also lives in the numbered files — remove `config_audit.log*` to clear it all).
- **Full Clauster reset** — remove the whole `~/.clauster/` directory. Your
  projects under `projects_root` and the `claude`-owned transcripts are not
  touched.
- **Remove session transcripts** — these belong to the `claude` CLI under
  `~/.claude/projects/`. Delete the relevant `<sanitized-cwd>/` directory (or
  individual `<uuid>.jsonl` files) if you want the conversation history gone.
  Doing so also removes the data behind the cost / token badge.

After a purge, restart Clauster: a fresh `state_dir` is created on demand and
the dashboard starts from an empty state.
