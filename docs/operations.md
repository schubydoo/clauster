# Operations

A monitoring and troubleshooting runbook for the operator running Clauster as a
service. It assembles the building blocks Clauster already ships — `/healthz`,
`/metrics`, `clauster doctor`, crash notifications, and the bridge debug log —
into one page, plus the two operational caveats that bite most often (the
`systemctl restart` / `KillMode` interaction and recovering from a corrupted
state file).

For installing Clauster as a service see [Installation](installation.md); for
the full config surface see [Configuration](reference/config.md); for the
maintenance subcommands (`config reconcile`, `keepers`, `deps`, and the rest of
the CLI) see [CLI commands](reference/cli.md).

## Health checks

### `/healthz` — liveness and readiness

Clauster exposes a JSON health endpoint at `/healthz`. It is the one route that
is reachable **without** authentication (so an upstream load balancer or
`systemd`/container health probe can hit it), but it only returns liveness to an
unauthenticated caller when auth is enabled:

```sh
curl -s http://127.0.0.1:7621/healthz
```

When auth is **off** (loopback) or the caller is **authenticated**, the full
body is returned:

| Field | Meaning |
| --- | --- |
| `status` | `"ok"` if the process is serving. The one exception is the `503` described below. |
| `version` | Clauster's own version. |
| `claude_ok` | Whether the `claude` binary probe (`claude --version`) succeeded. |
| `claude_version` | The detected `claude` CLI version (`null` if the probe failed). |
| `claude_login_ok` | Whether the `claude` account is logged in (`claude auth status`; OAuth / apiKeyHelper / API key / env token all count). `true` on a cold start before the first probe, so it never cries wolf. |
| `claude_login_method` | How it is authenticated (`null` until probed). |
| `claude_login_expires_at` | Login expiry as a Unix-epoch **millisecond** timestamp, or `null` if not applicable/unknown — alert as it approaches. |
| `instances_running` | Count of bridges Clauster currently considers running. |
| `claustrum` | Present only when Direct Sessions are on with the `claustrum` transport: the daemon's health (`{enabled, running, …}`). |

When auth is **on** and the caller is **unauthenticated**, the body is just
`{"status": "ok"}` — Clauster deliberately does not leak the `claude` version or
running-bridge count on a public reverse-proxy deploy.

A simple container/systemd health probe only needs the `200` + `status: ok`; a
monitoring system with credentials can additionally alert on `claude_login_ok:
false` (logged out / credentials expired — the classic "bridge runs but is dead"
mode) or an approaching `claude_login_expires_at`, on `claude_ok: false` (the
bridge host has lost its `claude` CLI), or watch `instances_running`.

`/healthz` answers `503` with a `detail` message, for every caller, in one case:
the [standalone binary](installation.md#standalone-binary-no-python) finds that
some of its unpacked program files are gone. The binary unpacks itself into the
system temporary directory at start, and Clauster re-stamps those files every
hour so that an age-based cleanup (for example the stock `systemd-tmpfiles` rule
for `/tmp`) does not delete them. If something else deletes them, pages stop
rendering while the process stays up, so the probe fails. A restart unpacks a
fresh copy, and the bridges survive it under `KillMode=process`.

### `clauster doctor` — configuration and environment diagnostics

`clauster doctor` runs the same pre-launch diagnostics the dashboard's preflight
panel uses, from the CLI:

```sh
clauster doctor -c /etc/clauster/clauster.yml
```

It prints one line per check and exits non-zero if any check **fails**. Its first
line says whose results follow: the running server's, or the local checks of the
CLI, with the reason.

#### Show the running server's results

When a Clauster server already listens on the configured `port`, a CLI run on its
own does not see what the server sees. It runs in a different environment (for
example without a `CLAUSTER_PYTE_PATH` that you set in the service unit), and it cannot check the
server's unpacked program files. Give the CLI an [API token](public-api.md#named-api-tokens-clauster-api-token)
to show the server's own results instead:

```sh
clauster api-token issue doctor -c /etc/clauster/clauster.yml   # prints the token once
export CLAUSTER_API_TOKEN=<token>
clauster doctor -c /etc/clauster/clauster.yml
```

With the token, the CLI reads `/api/doctor` from the server on `127.0.0.1:<port>`
and prints those rows: the same rows, statuses and details as the dashboard panel,
`bundle` and the server's `extra:*` rows included. The first line is
`clauster: showing the results of the running server on port <port>`. The exit
code follows the server's result.

The CLI shows its local checks, and names the reason on its first line, in each
of these cases:

- The config did not load. The `config` row then names the error.

- No server listens on `127.0.0.1:<port>`.
- A server listens, but you gave no token.
- The server refused the token (`HTTP 401` or `HTTP 403`), or answered with
  another status.
- The server did not answer, sent results that the CLI cannot read, or (with
  `tls` set) presented a different certificate than the configured one.
- Without `tls`, the CLI could not prove that the listener is this deployment's
  server (see the limits below). The CLI then does not send the token.
- The token holds characters that an HTTP header cannot carry, or (with `tls`
  set) the certificate file is unreadable. The CLI then does not send the token.

The CLI never mixes the two sets of rows.

⚠️ The token is a credential. Keep these limits in mind:

- `--token <token>` also works, but other users on the host can read a
  command-line argument in the process list. Use the `CLAUSTER_API_TOKEN`
  variable instead.
- The CLI sends the token only to `127.0.0.1:<port>`, and never in a URL, a log
  line or an error message.
- With `tls` set, the CLI sends the token only after the server proves that it
  holds the configured certificate. This is the strongest proof.
- Without `tls`, the request is plain HTTP, and nothing in it proves who holds
  the port. The CLI therefore sends the token only when both of these are true:
  `host` is a loopback address (`127.0.0.0/8`, `::1` or `localhost`), and every
  listening socket on the port belongs to a process of the user who runs the
  CLI. If the CLI cannot make sure of the owner, it does not send the token. On
  Linux an unprivileged user can see the owner of their own sockets only. On
  macOS only root can list sockets, and on Windows reading another user's
  process is denied, so on those systems an unproven listener also gets no
  token. A short time passes between the check and the request, so a process
  that takes the port in that time is not detected. Set `tls` to close this gap.
- With `auth.enabled: false`, the server does not check the token. The CLI still
  asks for one, so that it never reads a server's results without being told to.
- The CLI never reads the server's token store, and never sends or prints any
  other secret. The only credential it sends is the one you give it.

The dashboard shows the same result as the **System readiness** pill in the header.
The pill is always present. It counts the warnings or blocking checks when there are
any, and shows `N checks passed` when every check passes. If the checks did not load
(an HTTP error, a failed request, or an empty result), it shows `Checks not run`.
That state is not a pass. Select the pill to see each check row and to run the checks
again.

Checks:

| Check | What it verifies | Failure vs warning |
| --- | --- | --- |
| `config` | `clauster.yml` loads and passes the fail-closed validators. | **FAIL** if missing/invalid. **FAIL** `projects_root did not answer within 1.0s (a hung mount?)` if the `projects_root` check takes more than 1 second. |
| `claude` | The `claude` binary is present and `>= claude.min_version`. | **FAIL** if absent, too old, or the probe errors, or if the reported version or `min_version` is not a numeric version (for example a bare commit SHA), because doctor cannot confirm the floor. |
| `claude-login` | The runtime user's `claude` CLI has usable credentials (a spawned bridge inherits the operator's login). | **WARN** — `ANTHROPIC_API_KEY` is a valid alternative; a missing/expired token is recoverable with `claude`. |
| `projects_root` | `projects_root` exists and is a directory. | **FAIL** if not, or if the check takes more than 1 second (a hung mount). |
| `state_dir` | `state_dir` is writable (or creatable under an existing ancestor). | **FAIL** if not writable. |
| `git` | `git` is on `PATH` (needed for `create --git-init` and clone). | **WARN** if absent. |
| `auth` | Auth is internally consistent and enforced for the bind (the same rule that refuses to start). | **FAIL** for a non-loopback bind without enforced auth. |
| `workspace-trust` | How many discovered projects are trusted (reports `N/M discovered projects trusted`). Per-repo since Claude Code 2.1.232 — a git repo needs its own grant, so a `projects_root` grant no longer covers nested repos. | **WARN** if any discovered project is untrusted — advisory, recoverable from the UI (Trust & start, or Trust all). **WARN** `projects not scanned: …` if `projects_root` cannot be listed. |
| `bundle-env` | (Linux) whether a running bridge, background agent or the claustrum daemon still has an older standalone binary's runtime environment (`_PYI_*` variables, or a `_MEI…` directory in `LD_LIBRARY_PATH`). It reads `/proc` for processes of the same user only, and it names only the process and its pid, never a value. | **WARN** naming each such process: restart it (see [troubleshooting](troubleshooting.md#in-a-session-node-fails-with-glibc_238-not-found-or-clauster-cannot-load-libpython)). **WARN** naming each process whose environment could not be read (another user's process, a read error, or an empty environment), because an unread process is not a clean one: `N clean, M could not be read: …`, or `check not completed: …` when none could be read. A process that exited during the check is left out. **WARN** `could not check: <error type>` if the probe itself failed. Never FAIL. On macOS and Windows the row says that it was not checked. **WARN** `not checked: the projects were not scanned` when the `workspace-trust` scan failed. |
| `version` | For a from-source checkout, whether `HEAD` is behind its last-fetched upstream. | **WARN** if behind; absent for PyPI/Docker installs. |
| `node-toolchain` | On an nvm host, whether nvm's default `node` is reachable on a spawned bridge's `PATH`. | **WARN** if missing or not on the bridge `PATH` — advisory; only present on POSIX nvm hosts. |
| `port` | (CLI local checks only) whether the listen port is free to bind. | **OK** if free. **OK** if the `server` row is OK and the holder is provably this deployment's server: with `tls` through the pinned certificate, without `tls` because every listener on the port belongs to the user who runs the CLI. **WARN** in every other case: another process holds the port, the `server` row is not OK, or the owner cannot be checked. |
| `server` | (CLI local checks only) when the listen port is in use, the `/healthz` verdict of the server that holds it. | **FAIL** if it answers anything but `200` — for example the `503` above. **WARN** if, with `tls` set, the listener presents a different certificate than the configured one (the probe trusts only that certificate) or the certificate file is unreadable. Absent when the port is free or the listener does not answer HTTP. |
| `hosted-transport` | (Only when Direct Sessions are on) which transport runs them: the stream keeper or the claustrum daemon. | **FAIL** if `hosted.transport: stream-keeper` is set on Windows, where no stream keeper runs and every Direct Session is refused. |
| `claustrum-deprecated` | Whether a `claustrum` key is set or claustrum is the selected transport. The row says what runs Direct Sessions on this host and which keys to change (see [Upgrading](upgrading.md)). | **WARN** only. A working claustrum setup still passes. |
| `systemd` | The loaded `clauster.service` uses a non-reaping `KillMode` (see below). | **WARN** if it would reap live pty bridges and Direct Sessions on the stream keeper. |
| `bundle` | (Server results only, standalone binary only) the running server's unpacked program files are all present. The dashboard panel shows it, and so does the CLI when it [shows the running server's results](#show-the-running-servers-results). The local checks of the CLI report this through the `server` check instead, because a CLI run unpacks its own fresh copy. | **FAIL** if any file is missing — restart Clauster. |
| `extra:*` | Each optional [extra](installation.md) (`pty`/`notify`) is importable in the running interpreter. | **WARN** if missing (with the install hint) — never FAIL; a missing extra only leaves its feature dormant. A Windows-only extra is skipped off-Windows. |

`claude-login` deserves a callout: it is the cause of the classic "bridge runs
but is dead" failure mode — the bridge process starts, but the inherited
`claude` login is logged out, so it can never authenticate. If a freshly spawned
bridge never becomes ready, check this first.

Each project row can also show a readiness pill. It covers the checks for that
project, not the table above: trust, git, and MCP server approvals. The row shows no
pill when every check passes, and `N checks` when a check warns. If the checks for the
project did not run (an HTTP error, a failed or timed-out request, or an answer with
no result for the project), the row shows `Checks not run`. That state is not a pass.
Select the pill to run the checks again. A message then reports the result.

## Metrics

### `/metrics` — Prometheus exposition

Clauster can expose a small text-format Prometheus endpoint at `/metrics`. It is
**off by default**; enable it with:

```yaml
observability:
  prometheus_enabled: true
```

When disabled, `/metrics` returns `404`. When enabled, it stays **behind the
auth guard** like every other route — so by default a scraper must satisfy the
deployment's auth, or scrape over loopback where no auth is enforced.
See [Configuration → `observability`](reference/config.md#observability-read-only-metrics-endpoint-observabilityconfig).

The endpoint exposes point-in-time gauges (and one counter) derived from live
runner state:

| Metric | Type | Meaning |
| --- | --- | --- |
| `clauster_build_info{version="…"}` | gauge | Always `1`; carries the running version as a label. |
| `clauster_bridges{status="…"}` | gauge | Number of managed bridges per lifecycle status (`starting`, `running`, `stopped`, `crashed`, `error`). |
| `clauster_projects` | gauge | Number of discovered projects. |
| `clauster_bridge_crashes_total{project="…"}` | counter | Per-project bridge crashes since process start. Only emitted once a bridge has crashed — absent (not `0`) on a process with no crashes yet, so guard `absent()` rules accordingly. |
| `clauster_bridge_cpu_percent{project="…"}` | gauge | Per-**project** process-tree CPU percent, summed across that project's live bridges. Emitted only when the `metrics` sampler is enabled and has a fresh sample; otherwise absent. |
| `clauster_bridge_rss_bytes{project="…"}` | gauge | Per-**project** process-tree resident memory, summed across that project's live bridges. Sampler-gated, as above. |
| `clauster_hosted_sessions` | gauge | Live Direct Sessions (hosted sessions) on either transport. Always emitted: `0` when Direct Sessions are off. |
| `clauster_claustrum_up` | gauge | `1` if the claustrum daemon is connected, else `0`. Emitted only when Direct Sessions are on with the `claustrum` transport; absent otherwise. |

### Scrape token — let Prometheus in without a session

A scraper like Prometheus can't log in through the password form. On a guarded
deployment, set a **scrape token** so the scraper can reach `/metrics` directly.
Mint one with `clauster hash-metrics-token` — it prints the raw token once (give
it to the scraper) and the hash to store at rest. (For the reverse-proxy-specific
setup, see [Networking → Scraping `/metrics`](networking.md#scraping-metrics-from-behind-the-auth-gate).)

```yaml
observability:
  prometheus_enabled: true
  metrics_token_hash: "<sha-256 hash from clauster hash-metrics-token>"  # or via *_FILE, below
```

The scraper then presents the raw token as a bearer token:

```sh
curl -s -H "Authorization: Bearer <token>" https://clauster.example.com/metrics
```

```yaml
# prometheus.yml
scrape_configs:
  - job_name: clauster
    scheme: https
    authorization:
      type: Bearer
      credentials: "<token>"
    static_configs:
      - targets: ["clauster.example.com"]
```

When `metrics_token_hash` is set, **a valid token *or* a normal session** grants
access — and only to `/metrics`, nowhere else. Only the SHA-256 hash is stored at
rest (parity with `auth.api_token_hash`), and the presented token's hash is
compared in constant time. To keep the hash out of the config file, point
`CLAUSTER_OBSERVABILITY_METRICS_TOKEN_HASH_FILE` at a file holding it. When
`metrics_token_hash` is unset, `/metrics` stays fully behind the auth guard (so a
scraper needs a session, or you scrape over loopback).

Example scrape (authenticated, loopback):

```sh
curl -s http://127.0.0.1:7621/metrics
```

```text
# HELP clauster_build_info Build information for the running Clauster.
# TYPE clauster_build_info gauge
clauster_build_info{version="0.12.x"} 1
# HELP clauster_bridges Number of managed bridges by lifecycle status.
# TYPE clauster_bridges gauge
clauster_bridges{status="running"} 2
clauster_bridges{status="crashed"} 0
# HELP clauster_projects Number of discovered projects.
# TYPE clauster_projects gauge
clauster_projects 7
```

A useful alert is a non-zero `clauster_bridges{status="crashed"}` or `="error"`
sustained over a scrape interval.

The live resource metrics (CPU / memory / disk shown on a running session's row)
are a separate, dashboard-only fetch. Each row shows **its own bridge's** usage:
the dashboard reads `/api/metrics`, keyed by instance id, so two bridges of one
project — a Server Mode bridge and an Interactive Session, say — never report each
other's figures. Each live session listed under a standard bridge also shows its own
CPU and memory: the session process and the tools that it started, taken from the
same sample, so the figure is a part of the bridge figure. The session's process is
the pid that `claude agents --json` reports for it. A session shows no figure when
Clauster does not find that pid inside the bridge's process tree, or when the process
at that pid is not the one that Clauster first measured for the session (a reused
pid). Clauster leaves
the figure out in that case, and does not estimate it. The figures are in the
`sessions` field of each `/api/metrics` entry, keyed by session id.
`/api/projects/{name}/metrics` still returns the project **total**,
summed across that project's live bridges. Neither is part of the Prometheus
exposition, and both are governed by the `metrics` config block, not
`observability`. **Disk I/O is unavailable on macOS** — `psutil` has no per-process
`io_counters` there, so the API returns `null` for `disk_read_bps` /
`disk_write_bps` and the row leaves those fields blank on macOS (CPU and memory
still show). See the
[platform-support matrix](reference/platforms.md) for the full per-OS list.

## Crash alerts

Clauster can send an outbound notification when a bridge **crashes** — exits
unexpectedly rather than via the Stop button. Notifications go through
[Apprise](https://github.com/caronc/apprise), so any Apprise URL works (Slack,
Discord, Telegram, email, …).

They are **off by default** and require the optional `notify` extra:

```sh
pip install 'clauster[notify]'
```

```yaml
notifications:
  enabled: true
  urls:
    - "slack://TOKEN_A/TOKEN_B/TOKEN_C"
    - "tgram://bottoken/ChatID"
  notify_on_crash: true   # default; the alert that matters most for monitoring
```

Behaviour and caveats:

- **Fail-closed and best-effort.** A notification failure never affects the
  bridge lifecycle, and sends run off the event loop. If `notifications.enabled`
  is true but Apprise isn't installed, Clauster logs a warning at startup and
  sends nothing — it does not crash.
- **A crash alert means status `crashed`**, i.e. the bridge exited on its own.
  A deliberate Stop does not notify.
- **Secrets in URLs are yours to protect.** An Apprise URL often embeds a token;
  keep it out of any shared/committed config (see
  [Configuration → `notifications`](reference/config.md#notifications-outbound-alerts-via-apprise-notificationsconfig)).

See [Configuration → `notifications`](reference/config.md#notifications-outbound-alerts-via-apprise-notificationsconfig)
for the full field reference.

## Lifecycle webhooks

Where `notifications` push a human-readable message to a chat app, **webhooks**
deliver a machine-readable JSON `POST` to your own HTTP endpoint on a Clauster
lifecycle transition — for wiring Clauster into an automation, a queue, or your
own dashboard. They are **off by default** and need no extra dependency.

```yaml
webhooks:
  enabled: true
  urls:
    - "https://example.com/hooks/clauster"
  timeout_seconds: 10.0   # per-POST timeout (>0)
  events:
    # Bridge events: an absent key defaults to ENABLED.
    spawn: true
    ready: true
    stop: true
    crash: true
    # Extended events: an absent key defaults to DISABLED — opt in explicitly.
    bg-settled: true
    permission-needed: true
    clone-done: true
    task-limit: true
```

### Events

- **Bridge events** — `spawn` / `ready` / `stop` / `crash`, one JSON `POST` per
  transition. **Default on** (an absent key stays enabled); set a key to `false` to
  mute it.
- **Extended events** — `bg-settled` (a `claude --bg` job settled),
  `permission-needed` (a hosted session parked a tool-permission prompt — the
  highest-value "come look" signal), and `clone-done` (a clone finished). **Default
  off** — opt in per key, so a sensitive attention signal never starts egressing on
  upgrade alone. Each carries an `event_type` discriminator and a distinct shape.
- **`task-limit`** — the task limit of a running bridge refused a process or
  thread start, at most once per bridge process in 10 minutes (see
  [Contain one project's task use](#contain-one-projects-task-use)). It has the
  bridge-event payload. **Default off.**

Every payload is redaction-safe by construction — the raw `session_<ULID>` (a
correlatable but non-reversible `session_ref` is sent instead), clone URLs, and
permission-prompt bodies are **never** egressed. See
[Public API → Lifecycle webhooks](public-api.md#lifecycle-webhooks) for the exact
payload schema of every event.

Behaviour and caveats:

- **Fail-open and best-effort.** A slow endpoint is bounded by `timeout_seconds`
  and any error is logged and swallowed — a broken webhook never blocks or breaks
  a spawn/stop. POSTs fire off the event loop and are not awaited on a lifecycle
  path.
- **`http`/`https` URLs only.** A non-`http(s)` or malformed URL is rejected at
  startup (that target is disabled, not a failed spawn). A `4xx`/`5xx` from your
  endpoint is logged but otherwise ignored — there is **no retry**.
- **Adopted / reattached bridges don't emit `spawn`/`ready`.** Events fire for
  bridges Clauster itself spawns and manages; a bridge adopted from an external
  session, or reattached after a Clauster restart, was not spawned here — so
  `ready` means "every bridge Clauster brought to RUNNING", not "every RUNNING
  bridge".
- **Secrets in URLs are yours to protect.** A token embedded in a webhook URL is
  redacted from logs, but keep it out of any shared/committed config. The URL
  comes only from this config (an operator-trusted source), never from runtime or
  user input.

See [Configuration → `webhooks`](reference/config.md#webhooks-outbound-lifecycle-webhooks-webhooksconfig)
for the full field reference.

## Reading the bridge debug log

When a bridge misbehaves, the bridge's own debug log is the source of truth for
*why*. Each bridge writes a `--debug-file` debug log under the `logs/`
subdirectory of your `state_dir` (default `~/.clauster/logs/`). Clauster parses
this file for readiness and the deep link, and streams a sanitized tail of it
over a WebSocket to the dashboard's live log view.

- **From the dashboard** — open the project card's live log tail. It is
  ANSI-stripped and has session IDs redacted (`logs.strip_ansi_in_stream`,
  `logs.redact_session_url`); this is the everyday path.
- **On disk** — the public log under `<state_dir>/logs/` is, by default, the
  verbatim debug file (redaction happens only over the WebSocket unless
  `logs.redact_session_url: true`, which also redacts the on-disk copy). Tail it
  directly when the dashboard is unavailable — but **review it and scrub session
  URLs or secrets before pasting it into a public issue**, even with redaction
  enabled (the redactor recognizes only the ids Clauster learned and known token
  shapes); the redaction you
  see in the dashboard does not protect the on-disk copy.
  The on-disk filename is
  `<label>-<timestamp>-<seq>.log`, where `<label>` is the bridge label (the project
  name by default), so glob on the label:

  ```sh
  tail -f ~/.clauster/logs/<label>-*.log
  ```

  That glob also matches rotated copies. When a running bridge's log passes
  `logs.bridge_log_max_size_mb`, Clauster copies it to `<label>-<timestamp>-<seq>.1.log`
  and cuts the live file back, with a note in the live file. For the rotation
  rules, see [Privacy → at-rest inventory](privacy.md#at-rest-inventory).

- **For a Crashed bridge** — the bridge logs its failure reason to its debug file
  before exiting, so a `crashed` card's log tail (or the on-disk file) usually
  shows the cause. A spawn that fails outright also captures a tail of the
  bridge's stdout/stderr so the UI can show *why* instead of a bare "Failed to
  start". A standard bridge that dies while it starts up shows the same tail on
  its card, also when it ends Crashed or Stopped. That stdout/stderr goes to
  `<label>-<timestamp>-<seq>.stderr.log`. Clauster holds this file under a
  size cap, `logs.stderr_log_max_size_mb`. [The privacy page](privacy.md#at-rest-inventory)
  lists the cap and its limits.
  `clauster logs <instance>` reads a dead bridge's log too, so you do not
  have to find the file yourself — see [reading a stopped or crashed bridge's
  log](reference/cli.md#reading-a-stopped-or-crashed-bridges-log).
- **For a Crashed bridge whose session is still running** — a session child can
  outlive a standard bridge. The crashed row then shows the session and its pid,
  in place of a separate External card. Clauster links the two only when the debug
  file name of the child is the debug file name of the bridge with `-<session id>`
  before the extension. If Clauster restarts after the crash, the row comes back as
  Stopped with no log path, and the session stays External. Clauster does not signal
  this process. Resume reattaches the session in a new process. The conversation
  continues, but shell commands and subagents in the old process end. If that work
  must finish, wait for it before you press Resume.

Bridge lifecycle states you will see on a card or in `clauster_bridges`:

| Status | Meaning |
| --- | --- |
| `starting` | Spawned; waiting to register an environment within the 15-second readiness wait plus `startup_grace_seconds`. |
| `running` | Live and ready. |
| `stopped` | Stopped via the Stop button (resumable). |
| `crashed` | Exited unexpectedly (not via Stop) — read the debug log. |
| `error` | Failed to become ready (e.g. didn't register in time, or the spawn errored). |

A bridge stuck in `starting` → `error` most often means a `claude-login` problem
(see `clauster doctor` above) or that the bridge couldn't register within the
15-second readiness wait plus `startup_grace_seconds` (about 75 seconds at the
default).

A bridge **adopted from another Clauster process** (one started by `clauster start` or
`clauster mcp`, or one that outlived a restart) has no `startup_grace_seconds` deadline of
its own, so it never flips to `error`: it shows `starting` until it is observed ready,
then moves to `running` on the next poll.

### Files the `claude` CLI writes in the logs folder { #bridge-transcripts }

The `claude` CLI writes some files of its own into the Clauster logs folder.
Clauster does not own these files:

| File | What it is |
| --- | --- |
| `bridge-transcript-<session id>.jsonl` | A transcript of one bridge session. It holds the conversation content. A compressed `.jsonl.gz` copy counts as the same kind of file. |
| `<name>-<ts>-<seq>-<session id>.log` | The debug log of one session process of the bridge. With `logs.redact_session_url: true` the name is `<name>-<ts>-<seq>.raw-<session id>.log`. When the file gets large, the CLI moves it to `<file>.1`. A compressed `.gz` copy counts as the same kind of file. |
| `latest` | A symbolic link that the CLI points at its newest debug log. |

The session id starts with `cse_` or `session_`. Clauster does not cut, rotate
or delete these files, and `logs.bridge_log_max_size_mb` does not apply to
them. The `logs.retention_*` prune, which runs on each spawn, skips them:

- `logs.retention_max_age_days` does not delete them.
- They do not count toward `logs.retention_max_files` or
  `logs.retention_max_total_mb`, so they never push a bridge log set out.
- They stay in the folder until you delete them.

A transcript grows for as long as its session runs. To use less disk, delete
these files yourself, by hand or from a scheduled job. Delete only files that no
running session writes. On Linux and macOS, a running session keeps writing to
a file that you delete, and that output is lost. This
command deletes the transcripts and session debug logs that nobody changed for
30 days. If you set `state_dir`, replace `~/.clauster/logs` with the `logs`
folder in it.

```sh
find ~/.clauster/logs -type f \( -name 'bridge-transcript-*.jsonl*' \
  -o -name '*-[0-9]*-[0-9]*-cse_*.log*' -o -name '*-[0-9]*-[0-9]*-session_*.log*' \
  -o -name '*.raw-cse_*.log*' -o -name '*.raw-session_*.log*' \) -mtime +30 -delete
```

A session that is idle for longer than the age you choose can still own an open
transcript. Choose an age that is longer than your longest idle session. The
patterns also match the Clauster logs of a project whose name contains `-cse_`
or `-session_`. If you have such a project, run the command with `-print` in
place of `-delete` first, and remove its logs from the list.

The command is for Linux and macOS. On Windows, delete the same files by hand, for
example in File Explorer. The command leaves the `latest` link, which uses no
real disk space.

## The `KillMode` / `systemctl restart` caveat { #restart }

This is the single operational gotcha most likely to surprise you.

Clauster's spawned bridges run **inside the service's cgroup**. With systemd's
default `KillMode=control-group`, a `systemctl restart` (or `stop`) reaps the
**whole cgroup** — taking every running bridge down with the service, including
`pty` true-resume sessions, even though Clauster's own shutdown leaves them
running and would reattach them on the next start. The same applies to Direct
Sessions on the stream keeper: each stream keeper runs in that cgroup too.

The unit generated by `clauster install-service systemd` sets
**`KillMode=process`** so systemd signals only the Clauster process; detached
bridges keep running and Clauster reattaches them on startup. A deliberate
`stop` then leaves bridges running (orphaned until the next start re-adopts
them) — intentional, so an upgrade restart doesn't drop live coding sessions.

- **`clauster doctor` warns** (`systemd` check) when the loaded `clauster.service`
  still uses a reaping `KillMode`.
- **To fix an older unit**: regenerate and reload —

  ```sh
  sudo clauster install-service systemd --write
  sudo systemctl daemon-reload
  sudo systemctl restart clauster.service
  ```

  That one restart still reaps the current pty bridges, but later restarts
  won't.
- **A bridge truly lost** to a crash, reboot, or that one reaping restart is
  still recoverable: its transcript persists locally, so `claude --continue` in
  the project directory resumes the conversation.

`standard`-mode bridges don't restore a conversation on restart regardless; the
`KillMode` concern is specifically about not killing live `pty` sessions and
Direct Sessions on the stream keeper. See
[Architecture → bridge lifecycle](architecture.md) and
[Installation → systemd](installation.md#run-as-a-systemd-service-linux).

### Contain one project's task use

By default, all bridges share the task limit of `clauster.service`. Threads
count as tasks. If one project uses the whole limit, forks fail for every other
bridge and for Clauster.

To give each bridge its own limit, enable linger for the service user and set
`instance_defaults.bridge_task_limit`:

```sh
sudo loginctl enable-linger <service-user>
```

```yaml
instance_defaults:
  bridge_task_limit: 30000
```

The value `30000` is an example. No heavy workload has confirmed it, so compare
it with the peak task use of your own bridges.

New bridges start through `systemd-run --user --scope` in
`clauster_bridges.slice`. Running bridges keep their current cgroup until their
next start.

The limit has these caveats:

- **It needs Linux, systemd, a user bus, and linger.** Clauster starts a short
  test scope before each bridge. If a requirement is missing or the test fails,
  the bridge starts with no limit. The spawn response and the log have a warning,
  and `clauster doctor` shows the reason.
- **Set it in the config file.** The dashboard config editor cannot change it.
  The accepted range is 128 to 4194304.
- **It protects the other projects.** A bridge at its limit can still fail or
  die. Its session can survive, and **Resume** adopts it in a new scope, which
  [restarts the session process](#reading-the-bridge-debug-log).
- **A standard bridge has one limit** for all of its sessions and subagents.
- **Only the bridge is in the scope.** A pty keeper stays in the service cgroup.
- **Scoped bridges leave the service cgroup.** The memory, CPU, and task limits
  of `clauster.service` no longer apply to them. The user manager's limits apply.
- **A stopped user manager stops the scopes.** Linger keeps the manager running
  after logout.

When the limit refuses a process or thread start of a running bridge, Clauster
shows it on the card of that bridge. The text gives the number of refused
starts of that bridge process. Clauster reads the `pids.events` counter of the
bridge scope at each poll and compares it with the previous poll. The alert has
these limits:

- **Only a bridge in its own scope alerts.** A bridge that started with no
  limit shares the counter of the service cgroup, so Clauster cannot tell which
  bridge a refusal belongs to.
- **An outbound alert is opt-in.** Set `notifications.notify_on_task_limit: true`
  for a notification, and `webhooks.events.task-limit: true` for the
  `task-limit` webhook event. Both are off by default.
- **One alert per bridge process in 10 minutes.** More refusals in that time
  update the card, but send nothing. A new bridge process, for example after a
  resume, starts with a clean card and a new 10-minute period.
- **Only a running bridge alerts.** A refusal while a bridge starts gives no
  alert, except in the last poll interval before the bridge is running: the
  first poll after the start can count those refusals.
- **Clauster sees only refusals while it runs.** A refusal while Clauster is
  stopped gives no alert. `clauster doctor` still shows it.
- **It needs Linux.** On macOS and Windows there is no counter, so nothing alerts.

To see task use, run `clauster doctor`. The `service tasks` check shows the
current count, the limit, and how many process or thread starts the limit
refused. With `bridge_task_limit` set, the `bridge task limit` check also shows
the refusals in `clauster_bridges.slice`.

The kernel keeps a refusal count until the cgroup is recreated, usually at a
reboot. So when Clauster stops cleanly, it stores two counts in
`task-limit-baseline.json` in the `state_dir`: the count of the cgroup of the
Clauster process, and the count of `clauster_bridges.slice`. The first is the
`clauster.service` cgroup when systemd runs Clauster. These stored counts are
the baseline. A check warns only when its count rose after the baseline. The
text gives the new refusals, the time of the baseline in UTC, and the total.

A clean stop or restart of Clauster clears the warning. This includes a restart
from the dashboard. To find the cause of a warning, run `clauster doctor` before
you restart. The total stays in the text after the restart. The restart that
installs 1.6.1, coming from an older version, does not clear the warning, because
the older version stores no baseline. The next clean stop clears it.

A start never changes the baseline. Other events do not change it either, so
the warning stays until the next clean stop:

- **Clauster crashes.** systemd restarts it, and the refusals before the crash
  still warn. Refusals while Clauster is stopped also warn.
- **Clauster stops before it opens its port**, for example because the port is
  in use.
- **A second `clauster run` uses the same `state_dir`** while the service runs.
  Only one process at a time can write the baseline. The running process holds
  a lock on `task-limit-baseline.lock` in the `state_dir`.
- **The file cannot be written.** The older baseline stays, and the time in the
  text is its time. If there is no older baseline, the check warns about the
  full count.

If a check has no usable baseline, it warns about the full count that the kernel
keeps. A baseline is not usable in these cases:

- The file is missing or unreadable. A new installation, and an upgrade from a
  version without the baseline, have no file until their first clean stop.
- The file has no entry for the cgroup. For example, `clauster_bridges.slice`
  has no entry when it did not exist at the last clean stop.
- The cgroup was recreated after the baseline.
- The count is lower than the baseline.
- `clauster doctor` reads a different `state_dir` from the service.

If a limit refuses starts shortly before a bridge exits, the crashed row and the
crash notification say so. The text says "likely" because the timing does not
prove the cause. If the scope of the bridge is already gone, the text says
"possible", because the remaining count can come from another bridge. Clauster
needs one live poll of the bridge first, so a bridge that dies right after it
starts has no such reason. The reason is not kept across a Clauster restart.

The slice count needs a kernel that adds a child scope's refusals to its parent.
If the cgroup files have no `pids.events.local`, the kernel can leave the slice
count at 0. Then doctor shows no slice refusals, and a crash whose scope is gone
has no "possible" reason. The `service tasks` count and the "likely" reason do
not depend on this.

## Backup, restore, and corruption recovery

### Routine backup

`clauster backup` tars the whole `state_dir` — the `clauster.db` persistence
database (the live store for bridge and hosted-session records) plus everything
else under it — together with the active config into a single archive:

```sh
clauster backup -c /etc/clauster/clauster.yml -o /var/backups/
```

Restore it with `clauster restore <archive> --state-dir ~/.clauster` (the
`--state-dir` target is required — point it at your configured `state_dir`,
`~/.clauster` by default). Add `--config-out /etc/clauster/clauster.yml` to also
write the config back out, and `--force` to overwrite a non-empty target.

The database schema is migrated automatically: on every start Clauster brings
`clauster.db` to the latest [Alembic](https://alembic.sqlalchemy.org/) revision
before serving, and **refuses to start** (fail-closed) if that migration fails —
so a routine upgrade-and-restart is all an in-place schema change needs. The
separate `clauster migrate` command is a legacy helper that only upgrades an
older `state.json` to the current JSON schema; on a database-backed install (the
legacy `state.json` has already been imported and renamed `state.json.imported`)
it has no meaningful state to migrate.

<!-- Legacy anchors: these sections moved to reference/cli.md (same slugs);
     the stubs keep old operations/#clauster-… deep links landing on the
     pointer below instead of silently jumping to the top of the page. -->
<a id="clauster-config-reconcile-clean-up-deprecated-config-keys"></a>
<a id="clauster-keepers-stop-an-orphaned-pty-keeper"></a>
<a id="clauster-deps-inspect-and-manage-optional-extras"></a>

Looking for `clauster config reconcile`, `clauster keepers`, or
`clauster deps`? Those maintenance commands moved to
[CLI commands](reference/cli.md).

### Recovering from a corrupted state database

Runtime state lives in the SQLite `clauster.db` under your `state_dir` (the live
store for bridge and hosted-session records). Its durability guard is the
fail-closed schema migration: on every start Clauster brings `clauster.db` to the
latest Alembic revision before serving, in a single transaction, and **refuses to
start** if that migration fails rather than running against a half-migrated
database (see Routine backup, above). The workspace-trust writes to
`~/.claude.json` are atomic **and** additionally keep a one-time `.bak`.

> **Legacy note.** Pre-0.12 installs kept state in a JSON `state.json`, written
> atomically (write a temp file, then `os.replace`). On a current install that
> file is imported into `clauster.db` once on first boot and renamed
> `state.json.imported`. It is never read or written again, so moving it aside
> does nothing.
>
> A damaged legacy file no longer stops that boot. Two shapes used to crash it:
> deeply-nested JSON, and an integer literal of more than 4300 digits. Three
> more always degraded, and degraded in silence: bytes that are not UTF-8 at
> all, malformed JSON syntax, and JSON that parses but is not an object or whose
> record map is not one. All five now import no records, log a warning naming
> the failure, and leave a one-time byte-exact copy beside the file as
> `state.json.corrupt.bak`. The original is still renamed
> `state.json.imported`. The same applies to `hosted_state.json`, which keeps its
> own `hosted_state.json.corrupt.bak`.
>
> A file that Clauster cannot *read* at all (permissions, IO) is different. It
> gets no copy, because there is nothing to copy. The import logs a warning,
> imports nothing from either file, and renames neither. The next start tries the
> import again, so fix the permissions and restart before you create new state.
> If the other file is corrupt and the same start already copied it to
> `.corrupt.bak`, that copy stays, and later starts do not take it again.
>
> `clauster migrate` treats the same file differently. That command re-saves what
> it reads, so it reads strictly. It writes nothing, prints the reason, and exits
> 1 on a `state.json` it cannot read or cannot understand. It takes no
> `.corrupt.bak` either: the copy above exists because the import degrades, and
> `migrate` refuses instead, which leaves the original where it is. It reads only
> `state.json`, never `hosted_state.json`.
>
> A mismatched `schema_version`, older or newer, is not damage on its own. Those
> records are still imported. Clauster coerces the file to the current schema and
> keeps a one-time `state.json.bak` of the pre-coercion file, silently. A file
> whose record map is damaged is rejected as damage first, whatever its schema.
>
> Clauster never deletes either copy. `clauster restore --force` can — it replaces
> the whole `state_dir` with the archive's contents (step 2 below), so a copy the
> archive does not contain is gone. Move a copy somewhere else first if you still
> want it.

If `clauster.db` is ever unreadable (disk fault, a failed migration that refuses
to start):

1. **Stop Clauster** so nothing is writing.
   - Running pty bridges survive a `KillMode=process` stop (see above), so this
     is safe to do.
2. **Restore from a backup** — `clauster restore <archive> --state-dir
   ~/.clauster` (the `--state-dir` target is required — use your configured
   `state_dir`; add `--config-out PATH` to also restore the config, `--force` to
   overwrite a non-empty target). If you have no backup, **move the bad database
   aside** and let Clauster start with empty state:

   ```sh
   mv ~/.clauster/clauster.db ~/.clauster/clauster.db.corrupt
   ```

   Clauster starts fresh and **rediscovers** still-running bridges on startup
   (it matches live processes), so a lost database is not a lost session —
   you primarily lose recorded metadata, not the bridges themselves.
3. **Put a legacy `state.json.corrupt.bak` back**, if one is there and you want
   its records back. Do the same for `hosted_state.json.corrupt.bak`. Stop
   Clauster first (step 1) if it is still running — a reader arriving here from
   [the 0.12 upgrade notes](upgrading.md) may have a healthy install — and do all
   of this **before** you start it again.

   This works only while `clauster.db` has **no instance and no hosted-session
   rows**. Two situations leave it that way: the move-the-database-aside branch
   of step 2, and a first upgrade whose only legacy file was the damaged one —
   that import wrote no rows. A restore does not: it puts the archive's
   `state_dir` back, and the restored database normally already holds rows. Any
   recorded bridge or hosted session writes a row and closes the window until the
   database is empty again.

   Repair the copy first — it holds bytes Clauster could not read. Then move the
   retired original out of the way and put the copy back under the original name:

   ```sh
   mv ~/.clauster/state.json.imported ~/.clauster/state.json.imported.keep
   mv ~/.clauster/state.json.corrupt.bak ~/.clauster/state.json
   ```

   The first `mv` is not optional. A re-import renames the new file to
   `state.json.imported` as well. On Linux and macOS that replaces whatever was
   already there. On Windows the rename fails, Clauster logs a warning, and the
   newly imported file is left un-retired.
4. **For `~/.claude.json`** (workspace trust / remote-control acknowledgement):
   the trust writer keeps a one-time `~/.claude.json.bak` taken before its first
   modification. If that file is damaged, the `.bak` is the recovery source.
   Clauster does not write a `~/.claude.json` that does not parse, so repair or
   restore it first
   ([how](troubleshooting.md#claudejson-exists-but-is-not-a-valid-json-object)).
   Then re-accept trust from the dashboard rather than hand-editing trust keys,
   because the `claude` CLI writes the same file.
5. **Run `clauster doctor`** to confirm `config`, `state_dir`, and `claude-login`
   are green before resuming normal operation.

Keep periodic `clauster backup` archives off-host so step 2 always has a clean
restore point.

## A quick monitoring checklist

- **Probe `/healthz`** from your load balancer / systemd / container runtime
  (unauthenticated liveness is enough for the probe).
- **Scrape `/metrics`** (enable `observability.prometheus_enabled`, authenticated
  scrape) and alert on sustained `clauster_bridges{status="crashed"}` /
  `="error"`.
- **Wire `notifications`** with `notify_on_crash` for push alerts on unexpected
  bridge exits.
- **Run `clauster doctor`** after any config change or upgrade; it catches the
  logged-out-`claude`, non-loopback-without-auth, and reaping-`KillMode` traps.
- **`clauster backup` on a schedule**, archives stored off-host.
