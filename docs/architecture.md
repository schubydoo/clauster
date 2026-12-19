# Architecture

Clauster is a FastAPI app whose app factory lives in `app.py`; the entry point is
`clauster.__main__:main` (`clauster run`). Route handlers are being split by domain
into `routes/` `APIRouter` modules and subpackages that read their collaborators
through the typed accessors in `dependencies.py`. It renders an Alpine.js + Jinja2 +
Tabler UI from `templates/` (with `jinja2-fragments`) and `static/`.

## Module map

Key modules under `src/clauster/`:

| Module | Responsibility |
| --- | --- |
| `app.py` | FastAPI app factory; middleware, the auth/session closures, the `v1` route mirror, and the static mount. Route handlers all live in `routes/` (#1156). |
| `dependencies.py` | Typed `app.state` accessors (`RunnerDep`, `ConfigDep`, `HostedDep`) for handlers moved into routers. |
| `routes/` | Per-domain `APIRouter` modules (and subpackages, e.g. `routes/config_write/`) split from `create_app` (#1156). |
| `__main__.py` | CLI entry point and subcommands (`run`, `hash-password`, `hash-token`, `hash-metrics-token`, `api-token` (`issue`/`list`/`rotate`/`revoke`), `mcp`, `doctor`, `backup`/`restore`/`migrate`, `install-service`, `reap-environments`, `keepers`, `usage`, `config` (with `config reconcile`), `deps` (`list`/`install`/`uninstall` optional extras), and the headless session commands `start`/`stop`/`status`/`sessions`/`projects`/`logs`/`open`). |
| `runner.py` | `SessionRunner` — spawn / stop / observe **standard** `claude remote-control` bridges. |
| `bridge_launch.py` | `BridgeLaunch` — config-only launch/argv helpers for both bridge modes, split from `runner.py` (#1157); `SessionRunner` holds one instance and delegates. |
| `bridge_prune.py` | `BridgePrune` — filesystem-only bridge-log retention and stale bridge-pointer GC, split from `runner.py` (#1157); `SessionRunner` holds one instance and delegates. |
| `record_facade.py` | `RecordFacade` — the notify / webhook / session-event surface (the fire-and-forget lifecycle sinks and the `_emit_lifecycle` chokepoint), split from `runner.py` (#1157); `SessionRunner` holds one instance and delegates. |
| `runner_state.py` | `RunnerState` — the shared registry / locks / persist-mirror hub (the instance registry, process map, startup-watch tasks, crash tally, metrics cache, persist merge mirror, and the four lifecycle locks), split from `runner.py` (#1157); `SessionRunner` holds one instance, re-exposes its dicts as proxy properties, and delegates the persist/lock methods. |
| `rediscovery.py` | `Rediscovery` — the reattach / adopt / rediscover surface (cold-start reattach of persisted rows, runtime take-over of external bridges, poll-time row adoption), split from `runner.py` (#1157); built with the `RunnerState` so every reattach writes the one registry under the same locks, and `SessionRunner` holds one instance and delegates. |
| `poll_loop.py` | `PollLoop` — the poll + metrics background loops (liveness reconcile, `claude agents --json` cross-check, phantom-card prune, stuck-STARTING promotion, and the server-side metrics sampler), split from `runner.py` (#1157); built with the `RunnerState` + `RecordFacade` so every loop write and lifecycle emission lands on the one registry / record facade. `PollLoop` owns the two loop tasks; `SessionRunner` holds one instance, re-exposes the tasks + reconciled-session cache as proxy properties (so `shutdown()` still cancels + awaits both), and delegates. |
| `spawn_coordinator.py` | `SpawnCoordinator` — the spawn / resume path and the fail-closed pre-spawn gate sequence (trust check → remote-control enable → bridge cap → deferred trust write → subprocess), both bridge launches (standard `remote-control` and the pty keeper), the readiness waits, and the off-request startup watch, split from `runner.py` (#1157); built last with the `RunnerState` + `RecordFacade` + `BridgeLaunch` + `Rediscovery` so the launch, registry writes, and lifecycle emits all go through the one collaborator each. `stop`/`forget`/`adopt` stay on `SessionRunner` and keep taking the same shared locks; the coordinator holds no locks. `SessionRunner` holds one instance and delegates the public `spawn`/`spawn_detailed`/`resume`/`resume_detailed`. |
| `field_decode.py` | Pure decoders for persisted-row / bridge-pointer / keeper-sidecar fields (the typed, bounded liveness/identity coercions), split from `runner.py` (#1157) so `runner.py` and `rediscovery.py` share one copy without a circular import. |
| `pty_keeper.py` | Sidecar that owns a true-resume (**pty**) bridge's PTY. |
| `discovery.py` | Project discovery under `projects_root`; `~/.claude.json` paths. |
| `provisioning.py` | Project create + clone (with the clone/SSRF guards). |
| `trust.py` | The workspace-trust writer (atomic + flock-guarded `~/.claude.json`). |
| `bridge_log.py` | Parse the bridge debug log. |
| `logstream.py` | Tail the bridge debug log for the WebSocket stream. |
| `redact.py` | ANSI-strip + ID/secret redaction for the WS stream. |
| `inspector.py` | `claude agents --json` cross-check — the liveness source. |
| `procutil.py` | `psutil`-based process introspection: liveness with PID-reuse defense (start-time pair, a per-boot id for the bridge, keeper, and hosted paths, and cmdline match) and the match-gated kill behind bridge rediscovery and hosted orphan recovery. |
| `auth.py` | Auth foundation (fail-closed; pure functions + the `LoginThrottle` limiter, no FastAPI import). |
| `config.py` | Config load, env-override, and validation (`ClausterConfig`). |
| `config_editor.py` · `config_write*.py` | Tier-A config-editor write backends — read/validate/write the runtime `claude` config surfaces (settings, permissions, hooks, MCP, plugins, skills, subagents) from the dashboard, behind the `config_write` gates. |
| `login_shepherd.py` · `login_status.py` | Dashboard `claude` account login flow — subscription login (plain pipes) and long-lived `setup-token` (under a POSIX PTY or a Windows ConPTY, reusing `PtyScreen`), plus the account login-status probe surfaced in `/healthz`; behind the `login_shepherd` gates. |
| `db/` | Persistence layer: `engine.py` (resolves the SQLite `clauster.db` URL under `state_dir`), `models.py`/`stores.py` (SQLAlchemy schema + record stores), `bootstrap.py` (startup Alembic-to-head + one-time legacy-JSON import, both fail-closed), and the packaged Alembic `migrations/`; the `stores.py` layer includes an append-only `session_events` lifecycle history (`SessionHistoryStore`) that backs the Projects last-used / cost sort. |
| `state.py` | Legacy `state.json` store — now an import source only (the live store is `clauster.db`). |
| `models.py` | Domain models. |
| `metrics.py` | Per-bridge resource sampling (CPU / memory / disk), split per live session by process subtree. |
| `usage.py` | Token + approximate-cost rollup from session transcripts. |
| `notify.py` | Outbound lifecycle notifications via Apprise (optional `notify` extra). |
| `webhooks.py` | Outbound HTTP lifecycle webhooks (opt-in extension seam) — POST on spawn/ready/stop/crash plus bg-settled/permission-needed/clone-done/task-limit, fail-open, with an opt-in SSRF deny-list. |
| `prometheus.py` | Text exposition for the opt-in read-only `/metrics` endpoint. |
| `environments.py` | Server-side bridge-environment listing + reaper logic. |
| `supervisor.py` | Read / dispatch / stop Claude Code agent-view background sessions (`claude --bg`); backs the background-agents panel + `/api/agents`. |
| `claustrum_client.py` | Async unix-socket NDJSON JSON-RPC client for the claustrum daemon (hosted live-view channel; deprecated, Clauster 2.0 removes it). |
| `claustrum_daemon.py` | Connect-or-spawn lifecycle + auth-token management + health for the per-deployment claustrum daemon (deprecated). |
| `hosted.py` | Hosted-channel session engine — `HostedSession` (stream-json spawn, stdout control-plane routing, redaction + ring buffer + fan-out, fail-closed permission parking) and `HostedManager` (registry, separate from the bridge runner). Has a live-view + permissions UI and reattaches across restarts. |
| `hosted_transport.py` | The transport contract between `hosted.py` and the process host of an agent: `HostedTransport` (spawn, stdin, kill, reattach, stream, adopt-stream, lost-connection signal), `TransportStream`, and the transport error base. `claustrum_client.py` and `keeper_transport.py` implement it, and `hosted.py` imports no transport implementation. |
| `hosted_channel.py` | Picks the hosted transport from `hosted.transport`, or its platform default, and serves only that kind, so a session of the other kind is refused rather than reattached. |
| `keeper_transport.py` | The hosted transport over the stream keeper (POSIX): tails the stdout log from a byte offset, writes turns to the stdin FIFO, and reattaches after a Clauster restart. It also removes the folders of agents that ended (retention). The default transport on Linux and macOS. |
| `stream_keeper.py` | POSIX sidecar that holds a hosted agent's pipes for `keeper_transport.py`: it runs the agent detached, takes its stdin from a FIFO, and appends its stdout to size-capped log segments named by byte offset. |
| `hosted_state.py` | Legacy `hosted_state.json` store for hosted sessions, keyed by `claustrum_process_id` — now an import source only (hosted-session records live in `clauster.db`, letting a Clauster restart reattach them). |
| `hooks/resume_recap.py` | The `SessionStart` hook that recaps the prior conversation into a restarted bridge. |

## The two bridge modes

A bridge is a `claude` process Clauster launches in a project directory. The two
modes have **different argv and different readiness logic** and are deliberately
not unified.

## Session modes (canonical vocabulary)

These four names describe how clauster spawns and talks to a `claude` process. Use
exactly these display names in UI labels, tooltips, help/offcanvas copy, and docs;
the serialized wire tokens (`standard`, `pty`, `hosted`) never change.

- **Server Mode** — a headless `claude remote-control` server (the subcommand
  form) that hosts multiple Desktop/web sessions at once and survives a clauster
  restart, but does not resume a prior conversation. (wire token: launch/resume
  mode `"standard"`)
- **Interactive Session** — a single `claude --remote-control` (flag form) bridge
  run under a PTY keeper, pairing a live terminal with remote control so it can
  genuinely restore the prior conversation on restart (true resume). (wire token:
  launch/resume mode `"pty"`)
- **Background Agent** — a fire-and-forget `claude --bg` agent-view run that
  executes a task on its own and reports back, with no attached interactive
  session. (the `--bg` / agent-view substrate)
- **Direct Session** — clauster drives `claude` itself over a stream-json channel
  (a stream keeper on Linux and macOS, or the deprecated claustrum daemon, which is
  the Windows default) and renders the
  conversation in its own UI, rather than
  proxying a remote-control bridge. (wire token: session channel `"hosted"`)

Reference: <https://code.claude.com/docs/en/remote-control> — Server mode is the
`claude remote-control` multi-session server; an interactive session is
`claude --remote-control`, a terminal paired with remote control.

> Orthogonal to these modes is the **Direct Session** channel
> (`hosted.py`, wire token `channel` `"hosted"`): a headless stream-json `claude` run
> on the pipes of a stream keeper (`keeper_transport.py`, the default on Linux and
> macOS) or of the deprecated claustrum daemon (the Windows default), rather than as
> a remote-control bridge. `hosted.enabled` turns it on. It is a
> separate `channel` axis on the instance model, not a third bridge mode. It has its
> own dashboard panel — start a session, watch it stream live, drive it, approve/deny
> tool prompts, and resume it after a restart — backed by `WS /ws/hosted/{id}` and
> `GET /api/hosted`.
>
> **The key user-visible difference:** a **bridge** (`remote-control` / pty) is
> **cloud-visible** — attachable from `claude.ai/code` and the Claude mobile app.
> A **Direct Session** is **local live-view only** — it streams in this dashboard
> but is *never* attachable from the Claude app. Starting a Direct Session and then
> trying to open it on your phone is a dead end by design.
>
> A stream keeper is a detached process, so its agent survives a Clauster restart, and
> Clauster reattaches to it from the keeper's files. On the claustrum transport,
> with `claustrum.keep_children` (default on) the daemon is spawned with
> `-keep-children`, so a daemon restart or upgrade leaves hosted agents running:
> on reconnect Clauster reattaches the sessions it can, and marks survivors it
> can no longer drive as recoverable **orphans** (Kill / Resume from the
> dashboard). A survivor is hard-killed only when it is provably still the same
> process — alive, recorded start-time match, hosted cmdline
> (`procutil.is_killable_hosted`); without that evidence it is reported lost,
> never killed. The start time is a pair. It holds the wall-clock create-time and
> a boot-relative tick count. NTP can move the wall-clock half under a process
> that never restarted. The tick count does not move.

### Server Mode (`claude remote-control`)

The default (Server Mode). `runner.py`'s `SessionRunner` spawns the headless
`claude remote-control` subcommand server:

- **Multi-session** — multiple Claude sessions per bridge.
- Survives a Clauster restart, but has **no conversation resume** — a restart
  spawns a fresh, empty context window. For continuity, the opt-in
  `claude.resume_recap` SessionStart hook recaps the most recent prior transcript
  into the new session.
- Readiness is gated on the bridge registering an environment within the
  15-second readiness wait plus `claude.startup_grace_seconds`. A bridge that launches but can't authenticate
  to the controller stays alive yet never becomes connectable — **liveness alone
  is not "running"**. `inspector.py` cross-checks `claude agents --json` as the
  liveness source.

### Interactive Session (`claude --remote-control` under a keeper)

Opt-in via `claude.launch_mode: pty`. On POSIX it runs under a real pty; on Windows
under a ConPTY keeper (pywinpty, the `pty` extra), falling back to Server Mode when
that extra is absent — see [Platform support](#platform-support). `pty_keeper.py` runs
the `claude --remote-control` **flag form** under
a PTY keeper sidecar:

- **Single-session.**
- **Genuinely restores prior conversation context** on Resume (`--continue` true
  resume) — it restores rather than recaps.
- The keeper **owns the PTY** and outlives a Clauster restart; it is stopped by
  signal (on Windows, by a stop request file that it relays as Ctrl-C into the
  ConPTY).
- Only `claude` runs in the project folder. The keeper runs in its log directory,
  and a source install starts it with `python -P`. So a project file with the name
  of a Python module, for example `json.py`, never runs inside the keeper.

The mode is recorded on a bridge's instance **at launch** — `claude.launch_mode`
seeds new bridges only and never re-modes a running or stopped one. Stop and
resume always honour the recorded mode.

#### Running the bridge in a Rex tab (`claude.pty_launcher: rex`)

`claude.pty_launcher` chooses what holds the terminal of a new Interactive Session
bridge. The default, `native`, is the PTY keeper above. With `rex`, Clauster runs the
same `claude --remote-control` argv in a tab of [Rex](https://superlogical.com), a
terminal multiplexer, so you can watch the bridge and type into it from the Rex app
while Clauster still starts, stops and resumes it. Standard bridges are not affected.
`rex_launcher.py` holds the Rex side.

- Each project gets one Rex session, labeled `clauster:<project>`. Clauster stores its
  id and looks the session up by that id first, then by the label, and creates it only
  when neither finds one. Each bridge gets its own tab, labeled with the bridge's name.
- Clauster resolves `rex` on the PATH of the bridge (`claude.path_append` applies) and
  calls it with a list argv. The trust and remote-control gates run first, as for any
  spawn. The bridge starts with no shell, so claude writes no resume record and Rex never
  restarts the bridge on its own. Clauster alone restarts bridges.
- The bridge gets the same environment as a keeper bridge: Clauster's own, with its
  secrets removed and `claude.path_append`, `claude.node_from_nvm` and `claude.env` on
  top. Rex applies that environment on top of the Rex server's own environment, so a
  variable that only the Rex server has still reaches the bridge. For example, an
  `ANTHROPIC_API_KEY` in the Rex server's environment can change how the bridge bills,
  and Clauster cannot see it. The bridge also gets the session variables of the Rex
  server, such as `SSH_AUTH_SOCK`. So the agent can use the user's SSH agent, which a
  native bridge cannot. Clauster sends the parameters of each `rex` call on stdin,
  never in an argv that other local users can read.
- Clauster never starts a Rex server: each `rex` call runs with `REX_AUTOSTART=0`. Start
  the server yourself. `rex` finds the server from Clauster's environment. A Clauster that
  runs as a system service often has no `XDG_RUNTIME_DIR` of its own, so set
  `REX_SERVER` (the server's socket) or `XDG_RUNTIME_DIR` in `claude.env`. Without them,
  the launch fails with an `ERROR` row that says the Rex server is not reachable.
- Clauster reads the connect URL from the tab's screen, and the row reaches the same
  ready state as a keeper bridge. The login screen and the Settings Error screen are an
  `ERROR`, as with the keeper.
- Stop sends the usual double SIGINT, and Clauster then closes the tab.
- A tab that a person closes ends the bridge, and the row reads `STOPPED`, not an
  error. The same holds when Rex closes the whole `clauster:<project>` session with its
  last tab. A bridge that dies with its tab still open, or with the Rex server, reads
  `CRASHED`. Resume closes the old tab and opens a new tab with `--continue`. Forget also
  closes the old tab.
- After a Clauster restart, a bridge that still runs in its tab is reattached, not
  started twice. This also holds for a bridge that was still starting. But a Clauster
  that shuts down cleanly while its spawn request still waits for the bridge cancels
  that spawn, and the cancelled spawn closes its tab. So no bridge runs that no row
  tracks, and the card reads `STOPPED`.
- A Clauster that is killed while the bridge starts can leave a row with no bridge pid.
  The restart then finds the bridge through its tab: the pid that the spawn wrote beside
  the bridge log, or else the program that Rex says runs in the tab, which counts only
  when it is this spawn's bridge. If Rex does not answer then, the card reads `ERROR`
  with the reason, and the tab stays open. Look at the tab in the Rex app first, because
  Resume and Forget both close it.
- A Rex server that comes back with none of its saved sessions (its state lost, or a
  different runtime directory) looks the same as a session that a person closed, so a
  bridge that died with that server reads `STOPPED`, not `CRASHED`.
- A missing `rex` or a Rex server that does not answer gives an `ERROR` row that names
  the reason. Clauster never falls back to the keeper. Windows is not supported: there
  the row is an `ERROR` too.

!!! warning "Rex keeps what the keeper does not"
    Read these before you turn the Rex launcher on.

    - Rex keeps the full scrollback of each tab on its server, **unredacted**. What
      Clauster streams to the dashboard is redacted, but the Rex copy is not.
    - Rex saves the environment of each terminal on its server. So Clauster refuses the
      launch, with an `ERROR` row that names the variable (never its value), when a
      variable name in the bridge's environment looks like a credential, for example
      `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` or `GH_TOKEN`. The test reads names
      only: a credential under an ordinary name is not caught. Remove such a variable
      from the Clauster service environment and from `claude.env`, or keep `native`.
    - Rex trusts every process of the same user on its socket. Any such process can read
      a bridge's tab and type into it.
    - A Rex server that stops takes its bridges down with it. On Linux, systemd stops a
      user's processes when the user's last login session ends, unless lingering is on.
      Run `loginctl enable-linger <user>` for the user that runs the Rex server, so the
      server, and with it every bridge, survives a logout.

!!! note "pty readiness"
    Newer `claude` flag-form builds stopped printing the
    `claude.ai/code/session_…` connect URL, so pty readiness/ownership is gated
    on liveness rather than on parsing that line.

## Bridge lifecycle

1. **Spawn.** The `claude` binary is resolved to an absolute path and the
    project name is validated before any subprocess; argv is always a list
    (never `shell=True`). Before the first spawn Clauster acknowledges remote
    control in `~/.claude.json` (`auto_enable_remote_control`) and, if the
    directory is untrusted, the workspace-trust writer sets
    `hasTrustDialogAccepted` first.
2. **Readiness.** The bridge must register an environment within the
    15-second readiness wait plus `startup_grace_seconds`; otherwise it is
    marked `ERROR`. Liveness is
    cross-checked against `claude agents --json`.
3. **Observe.** The debug log is tailed (`logstream.py`), sanitized
    (`redact.py`), and streamed over a WebSocket. Live CPU/memory/disk metrics
    are sampled from the process tree (`metrics.py`) while the bridge runs.
4. **Stop / Resume.** Stop signals the bridge. Resume relaunches it honouring its
    recorded mode — standard re-spawns (optionally recapping), pty resumes the
    keeper with `--continue`.

!!! note "Interactive Session bridges and `systemctl restart`"
    Interactive Session bridges survive a `systemctl restart` under the
    `KillMode=process` unit `install-service` writes by default (the keeper is
    detached and reattached on startup). They're only reaped under systemd's
    default `KillMode=control-group`, which kills the whole service cgroup —
    `clauster doctor` flags that case. A session lost to a cgroup reap still has its
    transcript recoverable with `claude --continue`.

## Configuration & state

- `config.py` loads `clauster.yml` (search order + `CLAUSTER_<UPPER_SNAKE_PATH>`
    env overrides), applies the fail-closed validators, and produces a validated
    `ClausterConfig`. See [Configuration](reference/config.md).
- `db/` is the persistence layer: `db/engine.py` resolves the SQLite `clauster.db`
    URL under `state_dir` (Clauster is SQLite-only, #796) and `db/bootstrap.py`
    runs the Alembic migrations to head on startup — fail-closed, refusing to
    start on a failed migration — then performs a one-time import of any legacy
    `state.json` / `hosted_state.json` (renaming each to `*.imported`). `state.py` /
    `hosted_state.py` remain only as those legacy JSON stores and import sources.
- `clauster migrate` is a legacy helper that upgrades an older `state.json` to
    the current JSON schema (the database schema is migrated automatically at
    startup, above); `clauster backup`/`restore` tar the `state_dir`
    (`clauster.db` included) + config.

## Platform support

Clauster runs on Linux, macOS, and Windows; a handful of runtime capabilities
are POSIX-specific or otherwise platform-bound. The full capability matrix —
what works where, and the mechanism behind each cell (ConPTY keeper via the
`pty` extra, Shawl service install, POSIX-only `fcntl.flock`, and so on) —
lives in [Platform support](reference/platforms.md). When a platform behavior
changes, update that matrix rather than restating the gap in another doc.

## Conventions

- **Fail closed, never silently.** Auth gates default to denial; bridge-lifecycle
    errors surface rather than collapse into a misleading state. No bare
    `except: pass` swallows.
- **Validate before spawning.** Resolve binaries to absolute paths and validate
    project names before any subprocess; pass list-argv, never `shell=True`.
- Style + docstrings enforced by ruff (`E/F/I/W/UP/B/S/D`, 99 cols); the test
    suite gates coverage at 96% on all three OSes (Windows measures through
    `.coveragerc-win`, which excludes the POSIX/ConPTY code it can't run).
