# Troubleshooting

Symptom-first fixes for an install that is not behaving. Every section follows
the same shape: what you see (with the verbatim error string, so search finds
it), the most likely cause, the command to run, and a link to the page that
explains the mechanism.

## Start here — three commands

```sh
clauster doctor                        # config, claude binary, login, trust,
                                       # state_dir, port — explained below
curl -s http://127.0.0.1:7621/healthz  # liveness (default port 7621)
journalctl -u clauster -n 100          # server log — or: docker logs <name>
```

Bridge debug logs live under `<state_dir>/logs/` (default `~/.clauster/logs/`),
one file per spawn named `<label>-<timestamp>-<seq>.log`. What `doctor` and
`/healthz` report is described under
[Health checks](operations.md#health-checks); how to read a bridge log is in
[Reading the bridge debug log](operations.md#reading-the-bridge-debug-log).

## The dashboard won't load

### "connection refused" / the page just times out

**What you see:** the browser reports `ERR_CONNECTION_REFUSED` or times out;
`curl` says `Connection refused`.

**Most likely cause:** Clauster is not running, crashed at startup (see
[It won't start at all](#it-wont-start-at-all)), or is on a different port
than the one you are hitting (default `7621`).

```sh
systemctl status clauster        # is it running? what did it last print?
curl -s http://127.0.0.1:7621/healthz   # from the host itself
ss -tlnp | grep 7621             # is anything listening on the port?
```

**Mechanism:** [Networking — loopback vs
non-loopback](networking.md#loopback-vs-non-loopback).

### The page loads locally but not from another machine

**What you see:** `curl http://127.0.0.1:7621/healthz` works on the host, but
the same port from your laptop or phone refuses to connect.

**Most likely cause:** Clauster binds `127.0.0.1` by default, so only the host
itself can reach it. Binding a LAN address (`host: 0.0.0.0`) requires enforced
auth — see the "refusing non-loopback host" refusal under
[I can't get in](#i-cant-get-in) — or a reverse proxy in front of the
loopback bind.

**Mechanism:** [The auth / networking
matrix](networking.md#the-auth-networking-matrix).

### The container exits immediately after `docker run`

**What you see** (in `docker logs <name>`): one of

```text
exec /usr/local/bin/claude: no such file or directory
claude: not found
```

**Most likely cause:** the official image is Alpine-based (musl libc), and you
bind-mounted a **glibc** build of `claude` from the host into the container.
The file is present, but the glibc loader it needs is not, so exec fails with
a misleading "no such file or directory".

**The fix:** mount a musl build of `claude` instead, or derive your own image
that installs one (the installer needs `bash`):

```sh
apk add --no-cache bash curl && curl -fsSL https://claude.ai/install.sh | bash
```

A container can also exit immediately because of a config refusal — a
non-loopback bind without enforced auth, or `password_required` without a
hash. Check `docker logs` for the strings in
[I can't get in](#i-cant-get-in).

**Mechanism:** [Installation — Docker](installation.md#docker) ·
[Networking — Docker](networking.md#docker).

## I can't get in

### Buttons are refused with `origin check failed`, or a live view won't connect

**What you see:** the dashboard loads and reads fine, but any action (start a
session, trust a folder, restart) returns `403 {"detail": "origin check
failed"}`, and/or the live log / terminal view never connects (the WebSocket
closes with code `1008`).

**Most likely cause:** the browser origin you use is not in the `Origin`
allowlist. Clauster auto-trusts `127.0.0.1`/`localhost`/`[::1]` **only at
`config.port`, and only when `host:` is itself a loopback address**. A
non-loopback bind — `0.0.0.0`, a LAN IP, or the Docker image (which binds
`0.0.0.0`) — auto-trusts *nothing*, so even browsing it at
`http://localhost:7621` is rejected. A tunnel, reverse proxy, or an SSH
port-forward onto a *different* local port has the same effect on a loopback
bind.

**Fix:** list the address exactly as it appears in the browser's URL bar:

```yaml
auth:
  allowed_origins: ["http://localhost:7621"]   # scheme + host + port
```

This applies whether or not a password is set — the origin allowlist is a
cross-site defence, not an authentication method, so it is enforced even when
`auth.enabled` is `false`.

**Mechanism:** [The master switch](security.md#the-master-switch) ·
[Upgrading](upgrading.md).

### I get a 403 after putting it behind nginx / Caddy / Traefik

**What you see:** the proxy reaches Clauster, but requests are denied with
`403`.

**Most likely cause:** trusted-header (forward-auth) mode is misconfigured —
the request does not arrive from an IP in the trusted-proxy list, or the
identity header the proxy is supposed to inject is missing or stripped.
Test directly against the Clauster port (bypassing the proxy) to isolate
which side is denying.

**Mechanism:** [Behind a reverse proxy](networking.md#behind-a-reverse-proxy)
· [Trusted-header (forward-auth)
mode](networking.md#trusted-header-forward-auth-mode).

### Login redirects in a loop / the session cookie doesn't stick

**What you see:** the password is accepted but you land back on the login
page; every click bounces you to `/login`.

**Most likely cause:** the signed session cookie never makes it back —
a proxy stripping `Cookie`/`Set-Cookie`, the browser blocking the cookie, or
mixing origins (reaching the same instance via both `http://` and `https://`
or via two hostnames). Try a private-browsing window directly against the
Clauster port; if that works, the proxy layer is eating the cookie.

**Mechanism:** [Behind a reverse proxy](networking.md#behind-a-reverse-proxy)
· [Security — sessions and cookies](security.md#sessions-and-cookies).

### "password_required but no password_hash set"

**What you see:** `clauster doctor` fails the `auth` row with
`password_required but no password_hash set`, and startup refuses with:

```text
auth.password_required is set but auth.password_hash is empty. Generate one
with `clauster hash-password` (or set CLAUSTER_AUTH_PASSWORD_HASH).
```

**Most likely cause:** password login is enabled but no hash is configured.
Clauster fails closed rather than serving a login form nobody can pass.

```sh
clauster hash-password    # prints the hash to paste into auth.password_hash
```

**Mechanism:** [Security — passwords](security.md#passwords) ·
[`auth` config reference](reference/config.md#auth-authentication-authconfig).

### "refusing non-loopback host ... without enforced auth" — it refuses to start

**What you see:** startup aborts (or `doctor` fails the `auth` row with
`non-loopback host <x> without enforced auth`):

```text
refusing non-loopback host='0.0.0.0' without enforced auth. Set auth.enabled:
true together with auth.password_required (+ a hash from `clauster
hash-password`), auth.reverse_proxy.enabled, or auth.api_token_hash (from
`clauster hash-token`) — or, to opt out on a trusted LAN,
auth.allow_unauthenticated_network.
```

**Most likely cause:** you changed `host` to a LAN/all-interfaces address
without configuring an auth method — deliberate fail-closed behavior, since
an open dashboard on a network port hands out control of your machine. Follow
the message: enable one of the listed auth methods, or explicitly opt out
with `auth.allow_unauthenticated_network` on a trusted network.

**Mechanism:** [Authentication
(fail-closed)](security.md#authentication-fail-closed) · [Password auth on a
non-loopback bind](networking.md#password-auth-on-a-non-loopback-bind).

## It won't start at all

### "address already in use" — port already taken

**What you see:** startup dies with an OS-level `address already in use`
error; `clauster doctor` warns on the `port` row:
`7621 already in use (Clauster already running?)`.

**Most likely cause:** another Clauster (often a still-running service unit)
or an unrelated process owns the port.

```sh
ss -tlnp | grep 7621     # who owns it?
```

Stop the other process, or change `port` in `clauster.yml`. When this
deployment's own healthy server holds the port, the `port` row is OK instead and
says so, and the `server` row reports that server's `/healthz` verdict. Without
`tls`, "own" means that the listener belongs to the user who runs `doctor`. See
[Operations](operations.md#show-the-running-servers-results).

### "not writable" / permission denied writing state

**What you see:** `doctor` fails the `state_dir` row with
`<state_dir> not writable: ...` or
`<state_dir> can't be created: <ancestor> not writable`.

**Most likely cause:** the user running Clauster (often a dedicated service
user under systemd) does not own the state directory (default `~/.clauster`).

```sh
ls -ld ~/.clauster       # as the service user — who owns it?
```

Fix ownership, or point `state_dir` somewhere the service user can write.

**Mechanism:** [Run as a systemd
service](installation.md#run-as-a-systemd-service-linux).

### "no config found" / "invalid config"

**What you see:** `doctor` fails the `config` row with one of four details —
`no config found: ...`, `config unreadable: ...`, `invalid config: ...`, or
`config is not valid YAML
...` — and most other verbs exit `2` with a `clauster: config error:` message.
That message carries the raw parser or validation error, except for the two
fixed verdicts in the table below. Three verbs behave differently: `doctor`
itself exits `1` with the table above, `clauster run` with no config at all
opens the setup wizard rather than failing, and `install-service` still renders
a unit using defaults.

**Most likely cause:** no `clauster.yml` where Clauster looks for one, or a
mistake inside it. The four details separate the cases, which is what tells you
where to look. `config is not valid YAML` covers two rows below. One row carries
a position. The other states a fixed verdict:

| Detail | What is wrong | Where the message points |
| --- | --- | --- |
| `no config found` | No file at any searched path | The search order |
| `config unreadable` | The file exists but cannot be read — most often a permission problem, such as a root-owned file under a service user | The error's class and the path. Fix the file's permissions, not its contents |
| `config is not valid YAML (...)` | The file does not parse — a stray tab, an unclosed quote | The error's class, plus a line and column. When the parser knows where the construct opened, a second position follows. A control character gives a character offset instead |
| `config is not valid YAML: ...` | A value no type can be built from (`a: 2020-13-45`), or a file nested too deep | A fixed sentence, with no position. The rejected value is withheld (see below) |
| `invalid config` | The file parses but a value is rejected | One `key.path: reason` entry per rejected key — or, for a root that is not a mapping, the root's type and the file |

```sh
clauster doctor -c /path/to/clauster.yml   # same file the service uses
```

**The detail points at the fault. It never echoes the offending source line, and
never the whole parsed mapping.** The dashboard serves these same rows over
`/api/doctor`. A `clauster.yml` whose `auth.token` line is the broken one would
otherwise put that token in the browser. That is also why `a: 2020-13-45`
reports a fixed sentence, not "month must be in 1..12". The same code path
produces `invalid literal for int() with base 10: '<your token>'`, and nothing
there can tell the two apart. A validator that rejects a path still names that
path. Open the file at the reported line to read the offending text.

⚠️ **The guarantee covers the `doctor` detail, which the browser can reach. It
does not cover the CLI.** `clauster: config error:` goes to the terminal and the
service log of the host that holds the file, and it still quotes the offending
line and the parsed mapping.

**Mechanism:** [Configuration — loading &
overrides](guides/configuration.md#loading-overrides).

### "database migration failed; refusing to start"

**What you see** (server log):

```text
database migration to head failed; refusing to start: ...
```

followed by a `database migration failed: ...` error.

**Most likely cause:** the state database is ahead of the binary (it was
migrated by a newer build and you downgraded), or the file is corrupted.
Clauster refuses to run against a schema it does not understand rather than
guessing.

**The fix:** upgrade back to (at least) the version that migrated the DB, or
restore a backup — see [Recovering from a corrupted state
database](operations.md#recovering-from-a-corrupted-state-database) and
[upgrading.md](upgrading.md).

## A bridge won't start, or dies right after starting

### The card sits on "starting" then goes to "error"

**What you see:** the project card shows `starting`, then flips to `error`.

**Most likely cause:** the bridge spawned but never registered an environment
within the 15-second readiness wait plus `startup_grace_seconds` — most often a
`claude` login problem (the bridge starts, then hangs unauthenticated). The
readiness wait is the time the spawn itself waits for the bridge to register.
The card's reason shows the stderr tail of a standard bridge when it wrote some.
An Interactive Session, or a bridge with no stderr, gets Clauster's reason: the
bridge did not register within `startup_grace_seconds`. That reason names the
grace alone, and the grace starts at the end of the readiness wait.

```sh
clauster doctor                          # read the claude-login row
tail ~/.clauster/logs/<label>-*.log      # the bridge's own account of it
```

**Mechanism:** [Reading the bridge debug
log](operations.md#reading-the-bridge-debug-log) · [Bridge
lifecycle](architecture.md#bridge-lifecycle).

### A worktree Interactive Session goes straight to "error"

**What you see:** an Interactive Session in `worktree` spawn mode shows `error`
at once. The card says that worktree mode needs a commit and that `HEAD` names
no commit.

**Most likely cause:** the project is a git repository with no commit yet, for
example one made with `git init` and nothing committed. A worktree branches from
the commit at `HEAD`, and an empty repository has none. A branch made with
`git checkout --orphan` and not yet committed has the same problem. Clauster
checks this before it starts the session, so no `claude` process runs.

**The fix:** make a commit in the repository, or start the session in the
`same-dir` spawn mode.

### The card goes straight to "crashed"

**What you see:** the card shows `crashed` shortly after spawn.

**Most likely cause:** the `claude` process exited unexpectedly. The bridge
logs its failure reason to its debug file before exiting, and a spawn that
fails outright also captures a stderr tail — so the card's log view (or the
on-disk log) usually names the cause. When a standard bridge dies before it
registers, the card shows the tail of what it wrote to stderr, for example a
409 because a terminal `claude remote-control` on this device already serves
its environment.

### "spawn of ... failed to launch"

**What you see** (server log): `spawn of <name> failed to launch: ...`
(or `pty spawn of <name> failed to launch: ...` for an Interactive Session).

**Most likely cause:** the `claude` process could not be started at all —
a bad binary path, a permissions problem, or a PATH issue (next section).
The tail of the message is the underlying OS error; start there.

### "claude binary 'claude' not found on PATH; Clauster cannot start."

**What you see:** exactly that string, from `clauster run` or `doctor`'s
`claude` row.

**Most likely cause:** Clauster runs in an environment whose `PATH` does not
include `claude` — classically a systemd unit (minimal `PATH`) with `claude`
installed per-user or via nvm-managed node.

**The fix**, in order of preference:

1. Set `claude.binary` in `clauster.yml` to the absolute path of the binary.
2. Add its directory to the service unit's `PATH` (see the systemd notes in
   [Installation](installation.md#run-as-a-systemd-service-linux)).
3. For nvm-managed node tooling in spawned bridges, see `claude.path_append`
   and `claude.node_from_nvm` in the
   [`claude` config reference](reference/config.md#claude-binary-bridge-spawn-claudeconfig)
   and [npx/node MCP servers under
   systemd](reference/config.md#npxnode-mcp-servers-under-systemd-nvm).

### The trust prompt keeps blocking the spawn

**What you see:** a bridge spawns but sits waiting on Claude's workspace-trust
prompt instead of becoming ready.

**Most likely cause:** the git repository needs its **own** trust grant. Since
Claude Code 2.1.232 a parent directory's grant no longer covers nested git repos,
so trusting `projects_root` does not trust the repos under it (a non-repo directory
still inherits from a trusted ancestor).

**Fix:** launch it once via **Trust & start** (which trusts, then spawns), or click
**Trust all** on the dashboard to grant every discovered project its own key at once.

**Mechanism:** [Security — workspace trust](security.md#workspace-trust).

### "~/.claude.json exists but is not a valid JSON object"

**What you see:** **Trust**, **Trust all**, **Trust & start**, `clauster start --trust`
or a background-session dispatch fails with this message:

```text
could not update trust state: /home/you/.claude.json exists but is not a valid JSON
object (invalid JSON at line 1 column 58). Clauster did not change it. Repair the file
or restore it from a backup, then try again.
```

A config-write save of an MCP server to user or local scope fails with the same text.
At any scope, a save or remove of an MCP server that runs the `claude mcp` CLI fails
with it too, and so does a reset of the project MCP choices. The CLI saves the whole
`~/.claude.json` again at every scope, and it writes a number such as `1e400` as `null`.
Every plugin and marketplace action on the Plugins tab fails with it too, before the
`claude plugin` CLI runs, for the same reason.
A start without Trust fails with `directory not trusted`, because Clauster reads a file
it cannot parse as "nothing is trusted".

**Cause:** the `~/.claude.json` of the user that runs Clauster exists but does not
parse. For example, a crash in the middle of a write can truncate it. The text in
parentheses names the failure. It gives a line and column for invalid JSON, or says
`it is not UTF-8 text`, `it is nested too deeply to parse`, `it holds a value that
cannot be parsed` (an integer of more than 4300 digits), `it holds Infinity, NaN or a
number too large for Clauster to write back`, or `the top level is not a JSON object`. A number such as `1e400` is valid JSON, but Clauster cannot write it back
unchanged, so it refuses the file. An integer past the same range, such as 1 followed by
400 zeros, gets the same refusal, because the CLI reads it as `Infinity`. An empty file also fails. The message never quotes
the file content.

Clauster does not write a file that it cannot parse. A write would keep only the keys
that Clauster sets, and remove your other projects, trust grants and account data. The
file stays byte-identical.

**Fix:**

1. On the Clauster host, run this command as the user that runs Clauster. If the file
   has a problem, the last line of the output names it. For invalid JSON, that line
   gives a line and column. For `Infinity`, `NaN`, a number such as `1e400` or an
   integer of the same size, it says what the file holds:

   ```sh
   python3 -c 'import json, sys; bad = lambda s: sys.exit("it holds Infinity, NaN or a number too large"); d = json.load(open(sys.argv[1], encoding="utf-8"), parse_constant=bad, parse_float=lambda s: bad(s) if abs(float(s)) == float("inf") else float(s), parse_int=lambda s: bad(s) if abs(int(s)) >= 2**1024 - 2**970 else int(s)); sys.exit(None if isinstance(d, dict) else "the top level is not a JSON object")' ~/.claude.json
   ```

2. Repair the file, or restore it from a copy that you trust. If Clauster wrote the
   file before, `~/.claude.json.bak` holds its content from before the first Clauster
   write. That copy can be old, so compare it with the damaged file before you use it.
3. Run the command from step 1 again. No output means that Clauster can read the file.
4. Do the action again.

### A background agent's Resume fails with "the checks of the job and its working directory took longer than 20 s"

**What you see:** you click **Resume** on an ended background agent, or send
`POST /api/agents/<id>/resume`, and the request fails with a `504`:

```text
job '<id>' was not resumed: the checks of the job and its working directory took
longer than 20 s. A network mount may be hung. Try again later.
```

**Cause:** before it resumes a job, Clauster reads the job's record under
`~/.claude`, resolves the job's working directory and trusts that directory in
`~/.claude.json`. When the resume runs in `inherit` or `bypassPermissions` mode, it
also lists `projects_root` for the permission check. On a healthy disk these steps
take milliseconds. They took more than 20 seconds, so a folder on the way did not
answer. This is usually a network mount (NFS, SMB, sshfs) that hangs.

Clauster did not resume the job, and it does not resume it later when the folder
answers again. The blocked step can stay in the background until the mount answers.
If the step that hung was one of the last ones (the second folder check, the search
for the `claude` binary or the trust write), the trust write can still finish then. It
only marks the job's directory as trusted, the same entry that a successful resume
writes.

**Fix:**

1. On the Clauster host, run `ls` as the user that runs Clauster on the job's
   directory, on `projects_root` and on the home directory. A command that does not
   return names the folder that hangs.
2. Repair or remount that folder.
3. Click **Resume** again.

### A project is missing from the dashboard, and the log says it "did not answer"

**What you see:** a folder in `projects_root` does not show as a project. The
Clauster log has a warning like this:

```text
discovery: /path/to/projects/<name> did not answer within 1.0s (a hung mount?);
skipping it until it answers
```

**Cause:** Clauster checks each folder in `projects_root` when it lists the
projects. The check of this folder took more than 1 second, so Clauster left the
folder out. Usually the folder is a network or FUSE mount (NFS, SMB, sshfs) that
hangs. The other projects keep working. Clauster logs the warning once, when the
check first fails. It does not check the folder, or any path under it, again until
the first check returns. So the folder holds one background thread, not one for each
poll. When the check returns, the project shows again within a few seconds. A mount
that answers but always takes more than 1 second stays hidden.

The same bound applies to these cases:

- The warning can name a path from `~/.claude.json` that gives trust. Clauster skips
  that path, so the projects under it show as not trusted until it answers.
- The warning can name `~/.claude.json` itself. Then Clauster trusts no project until
  the file answers. Do not click **Trust all** in that state. It writes a trust key
  for each project, and the keys stay after the file answers again.
- If `projects_root` itself does not answer, `/api/projects` fails with a 500. The
  log has a traceback that ends with
  `TimeoutError: projects_root <path> did not answer (a hung mount?)`.
- While a folder does not answer, the ghost-environment reaper refuses to run. A fork
  of a conversation is refused for a project whose transcript directory that folder
  can share.
- The warning can name the folder of a running session, inside or outside
  `projects_root`. Clauster leaves that session out of the dashboard counts until
  the folder answers. It does not show the session as external, does not offer to
  adopt it, and does not take it as a reason to remove a stopped card.
- If the project folder itself does not answer, **Start**, **Stop**, **Resume**,
  **Adopt** and **Forget** for that project fail with a 409 and the message
  `the folder of '<name>' did not answer (a hung mount?); try again when it answers`.
  The first action waits up to 1 second. The next ones fail at once until the folder
  answers. A refused action does not run later, so click it again when the folder
  answers. **Restart** fails with the same 409, or with a 404 `project '<name>' not
  found` when the project already left the list. `clauster stop` exits with 1 and the
  same message. So Clauster cannot stop a bridge in that folder until the folder
  answers. The dashboard and the other projects keep working. If `projects_root`
  itself hangs, these actions fail for every project, at once after the first wait.
  On some FUSE mounts, a lookup that waits in one folder also holds the lookups of the
  other folders in the same directory, so those projects hang and fail the same way.
- A live standard bridge that Clauster does not manage can run in a folder that does
  not answer. A standard **Start** or **Resume** and an **Adopt** for that project
  then fail with `did not answer (a hung mount?); try again when it answers`.
  Clauster does not start a second bridge beside the live one.
- A one-shot command, such as `clauster doctor` or `clauster stop`, prints its result
  after a few seconds. On a FUSE mount, the command then does not return to the shell
  prompt until the mount answers. The thread that waits for the mount is in the
  kernel, and the kernel does not end a process while one of its threads waits for an
  answer from a FUSE server. `Ctrl-C` and `kill -9` do not help. Clauster cannot avoid
  this from inside the process. The command returns when the mount answers or when the
  FUSE server process (for example `sshfs`) ends. An unmount alone does not end the
  wait: `fusermount3 -u` fails with "Device or resource busy", and `fusermount3 -uz`
  detaches the mount but leaves the command waiting.
- Each folder that does not answer can hold all of Clauster, `/healthz` included, for
  up to 1 second the first time Clauster meets it. Two session folders under the
  same hung mount count as two folders. If many folders hang at the same time,
  Clauster can pause for that many seconds once.
- If `projects_root` hangs, the `config` row of `clauster doctor` and of the
  dashboard checks fails with `invalid config:` and the message `projects_root did
  not answer within 1.0s (a hung mount?)`. A config load and a config write fail
  with the same message. So if `projects_root` hangs when Clauster starts, Clauster
  does not start. Under the `install-service` unit, systemd starts it again after
  5 seconds.

**Fix:**

1. On the Clauster host, run `ls` on the folder as the user that runs Clauster. If
   the command does not return, the mount is hung.
2. Repair or remount that folder. The project shows again a few seconds after the
   check returns.
3. If the project stays missing after the folder answers, restart Clauster.

### A fork from the Claude desktop app shows as a background agent, and it stops after an idle hour

**What you see:** you fork an Interactive Session (pty) in the Claude desktop app.
The fork shows on the dashboard as a background agent, with the **background** and
**claude.ai** badges. After some idle time, the desktop app shows "Remote Control
disconnected" for the fork.

**Cause:** an Interactive Session bridge holds one session. So Claude Code runs the
fork as a `claude --bg` background session (a background agent). Claude Code stops
idle background sessions after about an hour (`claude daemon --help`: "Idle
background sessions usually stop after about an hour."). A session that stopped is
no longer connected to claude.ai.

A background agent is live only while Clauster finds its worker process in the
roster file of Claude Code (`~/.claude/daemon/roster.json`). When the worker
stops, the row shows **Resume** and **Forget**, also when its last state is still
`blocked` or `working`. If Clauster cannot read the roster file, cannot use the
roster entry for the agent, or cannot match the running process that the entry
names, it uses the last state, and a `working` or `blocked` agent then stays live.

**Fix:**

1. Click **Resume** on the row of the ended agent. Clauster runs
   `claude --bg --resume <session id>`. If the agent was registered with
   claude.ai, Clauster also adds `--remote-control`, so the resumed agent
   registers with claude.ai again and the desktop app can continue the
   conversation.
2. Read the id in the message that Clauster shows. Claude Code can continue the
   agent under the same id, or start a copy of the conversation under a new id.
   It starts a copy when the flags differ from the ones the agent saved (the
   permission mode or `--remote-control`), or when it still reads the agent as
   running. If you get a copy, the old row stays ended, and you can click
   **Forget** on it.

A resumed agent is a background agent again, so it also stops after an idle hour.
To keep the conversation in a session that does not stop when it is idle, click
**Continue as Interactive Session** on the row of the ended agent. Clauster starts
a new Interactive Session in the project that holds the agent's directory, with
`--resume <session id> --fork-session`. The fork gets a new session id, so the
agent's own conversation does not change, and its row stays ended. The desktop
app shows the whole conversation in the new session. The session starts in
`instance_defaults.permission_mode`. If that mode is `bypassPermissions` or
`inherit`, the session starts in `default` instead, because this button does not
ask you to confirm a bypass mode. To use a bypass mode, start the session from the
project's launch popover.

The row shows this button only when all of these are true:

- The agent has ended and has a recorded session id.
- The agent's directory is a project directory, or a worktree under the
  `.claude/worktrees` folder of a project.
- The host can start an Interactive Session. On Windows, that needs the `pty`
  extra.

Do not click **Stop** on a live agent that you want to keep. Stop ends the worker
and removes the agent from the list, and you cannot resume it after that. The
conversation itself stays on disk. To continue it after a Stop, click **Run Claude
here** on the project, then **In claude.ai / Desktop**, then **More options**. Set
**Mode** to **Interactive Session**, select the conversation in **Conversation** (it
shows its first message), and start the session.

## Claude itself is the problem

### "not logged in" / "access token has expired; re-authenticate with `claude`"

**What you see:** `doctor` warns on the `claude-login` row —
``not logged in (... missing) — run `claude` to authenticate; bridges inherit
the operator's login`` or ``logged out (no access token in ...) — re-run
`claude` `` — or an operation fails with
``access token has expired; re-authenticate with `claude` `` or
`no claudeAiOauth.accessToken in ...`.

A bridge that starts without a login fails. A standard bridge card shows
`Error: You must be logged in to use Remote Control.` An Interactive Session card
shows "Session failed to start" with
``claude is not logged in on this host, or its first-run setup is not finished``.
For an Interactive Session, `claude` does not exit. It opens its first-run screens
and waits for a keypress. The keeper reads those screens at the start of the
session output, records the error, and stops the bridge about 5 seconds later.
`claude` can also show these screens when its first-run setup was never finished
on the host. In both cases, run `claude` interactively once as the service user.

For an Interactive Session, if the first-run setup is finished but there is no
login, `claude` opens its normal session screen instead, with `Not logged in · run /login` in the status line under
the prompt box, and it ignores the Remote Control flag. Its debug log then holds
the line `Remote Control requires a claude.ai subscription ... --rc flag ignored.`
The keeper waits 30 seconds for a connect link. If no link comes and both signs
are present, the card shows ``claude is not logged in on this host``. The two
signs are that status line under the last prompt box that `claude` drew, and that
line in the debug log. The keeper then stops the bridge about 5 seconds later. If
`claude.startup_grace_seconds` is about 20 or less, the card can show the general
"did not register" reason first.

**Most likely cause:** the account that runs Clauster has no usable `claude`
credentials. Bridges inherit the *operator's* login, so a bridge cannot connect
without one.

**The fix:** run `claude` interactively **as the service user** and complete
login, or use the dashboard login flow
([`login_shepherd`](reference/config.md#login_shepherd-dashboard-driven-claude-account-login-loginshepherdconfig)).
An `ANTHROPIC_API_KEY` in the service environment also satisfies the `doctor`
check.

### "the session stopped at claude's Settings Error screen"

**What you see:** an Interactive Session card shows "Session failed to start"
(the status badge reads "Failed to start") with ``claude refused a value in a
settings file: the session stopped at claude's Settings Error screen...``. After a
short note on what to do, the card shows `claude reported:` and the text that
`claude` printed: the path of each settings file it refused, and each refused key
with the reason, for example `permissions.defaultMode: Invalid value`.

**Most likely cause:** a settings file holds a value that this `claude` version
does not accept. The config editor can save such a value with a warning (see
[Known values are suggestions](guides/config-editor.md#known-values-are-suggestions)).
For an Interactive Session, `claude` does not exit. It opens its Settings Error
screen and waits for a keypress. The keeper reads that screen at the start of the
session output, records the error, and stops the bridge about 5 seconds later.
Clauster does not choose an option on that screen for you. "Continue without these
settings" makes `claude` ignore every setting in that file, not only the refused
value.

**The fix:**

1. Open the settings file that the card names.
2. Correct or remove each key that the card names. You can use the config editor
   or a text editor.
3. Start the session again.

If the list of refused values is long, the card shows only its start. If a file
path is longer than the terminal is wide, `claude` wraps it, and the card shows a
space at the wrap. The keeper reads the first 32 KiB of the session output. If a
very long list pushes the end of the screen past that point, the card reads
Running and keeps showing "Preparing connect link…". In that case, run `claude`
in the project directory as the service user to see the screen.

### "a login flow is already in progress; cancel it first"

**What you see:** the dashboard sign-in panel refuses to start, reporting that a
login flow is already in progress.

**Most likely cause:** an earlier sign-in was started but its authorize link was
never used. The shepherd runs one flow at a time, so the abandoned one holds the
slot.

**The fix:** reload the dashboard. The sign-in panel reads the server's state on
load, so it re-opens on the in-progress flow with its authorize link and a
**Cancel** button — cancel, then start again. A flow untouched for more than 15
minutes is also reclaimed automatically by the next sign-in attempt.

### The claude version is too old (min_version)

**What you see:** `doctor` fails the `claude` row with
``<version> < required <min_version> — run `claude update` (or reinstall via
the installer) to reach >= <min_version>``.

**The fix:** `claude update` (as the same user Clauster runs as), then re-run
`clauster doctor`.

If the row starts with `cannot compare:` instead, doctor cannot confirm the
floor, so it fails the row. The message names the value that is not a
version:

- `min_version '<value>' is not a numeric version`: set
  `claude.min_version` in `clauster.yml` to a version such as `2.1.145`. A
  single number such as `2` is also accepted and means `2.0.0`.
- `` `claude --version` reported '<value>' ``: the installed `claude` printed
  something that is not a version, for example a bare commit SHA. Reinstall
  `claude` with the installer.

### In a session, Node fails with `GLIBC_2.38 not found`, or `clauster` cannot load libpython

**What you see:** this applies to the standalone binary. On Linux, in a session
that Clauster started, `node`, `npm` or a Node-based MCP server fails with a
`GLIBC_2.38 not found` error for `libstdc++`. On any OS, `clauster` (or the recap
hook) run from such a session fails to start, for example because it cannot load
`libpython3.13.so.1.0`. On Linux, `clauster doctor` shows a `bundle-env` warning
that names the process.

**Most likely cause:** an older Clauster release started the bridge, the
background agent or the claustrum daemon. Older releases passed the binary's own
runtime environment to every process they started: its `_MEI…` unpack directory
in `LD_LIBRARY_PATH`, and the `_PYI_*` variables. The programs in the session
then load the binary's bundled libraries, or look for an unpack directory that a
Clauster restart already deleted. Current releases remove these variables before
they start a process.

**The fix:** upgrade Clauster first. A process keeps the environment it started
with, and bridges, pty keepers, background agents and the claustrum daemon all
outlive a Clauster restart. So an upgrade alone does not change them. Restart
each old one:

1. For a standard bridge, click **Stop** on its dashboard card, then click
   **Resume**.
2. For an Interactive Session (pty) bridge, click **Stop** on its card, then
   click **Resume**. Stop also ends the pty keeper that holds the bridge, and
   Resume starts a new keeper.
3. For a background agent, wait until it finishes its task, then click
   **Resume**. If it waits for your input or a permission answer, answer it
   first. Resume starts a new worker that continues the conversation. Claude Code
   can keep the id or start a copy under a new id (see
   [A fork from the Claude desktop app shows as a background agent](#a-fork-from-the-claude-desktop-app-shows-as-a-background-agent-and-it-stops-after-an-idle-hour)).
   If its row shows no **Resume**, the agent has no recorded session, and you
   cannot resume it.
   Do not click **Stop** first: Stop removes the agent from the list, and you
   cannot resume it after that. Claude Code starts background agents from its
   own supervisor process, which Clauster does not manage. If new agents still
   get the warning, the likely cause is that the supervisor has the old
   environment. End every background agent so that the supervisor can exit, then
   start the agents again.
4. For Direct Sessions, end each session, then stop the claustrum daemon process.
   Its command line contains `-serve -socket <state_dir>/claustrum/daemon.sock`
   (or the `claustrum.socket_path` that you configured). Then restart Clauster,
   which starts a new daemon at startup. Every Direct Session gets its
   environment from the daemon.

To see if one process still has the old environment, run this on the Linux host.
No output means that the process is clean:

```sh
tr '\0' '\n' < /proc/<pid>/environ | grep -E '^(LD_LIBRARY_PATH=(.*:)?[^:]*/_MEI|_PYI_)'
```

Do not run this check on a pty keeper's own pid. In the binary, a current keeper
always has these variables: on Linux and macOS it runs as its own copy of the
binary, with its own `_MEI…` directory. It removes them from the bridge that it
starts. Check the bridge pid instead.

## An Interactive Session (pty) bridge is wedged

### The live log tail is silent or frozen

**What you see:** the dashboard's live log view stops updating.

**Most likely cause:** the WebSocket stream died, not the bridge. Check
whether the on-disk log is still growing:

```sh
tail -f ~/.clauster/logs/<label>-*.log
```

If it grows, the bridge is fine — reload the dashboard to reconnect the
stream. If it is silent too, treat it as a wedged bridge: stop and resume it
from the card.

### The bridge survived a restart and I can't stop it

**What you see:** after a Clauster restart there is a `claude` process (and
its keeper) still running with no project card that controls it.

**Most likely cause:** pty (Interactive Session) bridges are designed to
survive a `systemctl restart` under the shipped unit's `KillMode=process`;
normally Clauster reattaches to them at startup. One that was orphaned
instead is cleaned up with:

```sh
clauster keepers                      # list orphaned pty keepers (no project card)
clauster keepers --kill <pid>         # stop one by its keeper PID
clauster keepers --kill <pid> --force # stop a keeper still on a project card (recovery path)
```

**Mechanism:** [`clauster keepers`](reference/cli.md#clauster-keepers-stop-an-orphaned-pty-keeper)
· [the `KillMode` / restart caveat](operations.md#restart).

### Is the bridge dead, or is the stream dead? — how to tell

Three probes, from cheapest to most direct:

1. **On-disk log growing?** (`tail -f` as above) — growing means the bridge is
   alive and only the dashboard stream is stale; reload the page.
2. **Card status** — `crashed`/`error` mean the bridge is gone (the status
   table is in
   [Reading the bridge debug log](operations.md#reading-the-bridge-debug-log)).
   A session of a crashed standard bridge can still run. The same section says
   what Resume does to it.
3. **Process there?** `pgrep -a -f 'claude.*remote-control'` — a live process
   with a dead card usually means an orphaned keeper (previous section).

### "Connect link unavailable — this session's screen could not be read."

**What you see:** a green **Running** Interactive Session card with no **Open in
Claude** button and no QR button, carrying that sentence where the buttons
would be.

**The bridge is fine.** Only its deep link is missing. The session runs, the
live log tail works, and Stop and the live terminal all behave normally.

**Cause:** the keeper reads the connect link off a terminal screen it rebuilds
from the bridge's output. Three faults stop it:

1. A rare byte sequence, a double-width character left half-overwritten, makes
   one frame fail to render. The keeper skips the bad chunk and retries on the
   next one, which normally succeeds within the 30-second capture window.
2. The screen emulator rejects an escape sequence before the link is found. The
   emulator skips the rest of that chunk. If the link was in that chunk and the
   bridge does not print it again, the link is lost. The screen and the live
   terminal keep working.
3. A failure disables the screen emulator for the rest of the session.

This message means capture never succeeded. If fault 2 is the only fault, the
card instead says "Connect link unavailable — part of this session's output was
skipped by the terminal emulator." The cause and the fix are the same.

**Where it happens:** Windows always, and Linux or macOS only with
`claude.pty_screen_enabled: true`. The keeper builds that screen unconditionally
on Windows, because a Windows console fragments the link across the raw byte
stream. Elsewhere it builds one only for the live-terminal view, and without a
screen there is no screen fault to report.

**The fix:** open the session from
[claude.ai/code](https://claude.ai/code) and pick it from your session list, or
Stop the card and start a new session. Nothing needs repairing on the host.

**Mechanism:** the keeper writes the reason into its sidecar next to the
bridge's log, and Clauster lifts it onto the card. The exact fault is also
logged on a line that begins with `clauster.pty_keeper:`. The three faults log
`screen could not be rendered`, `rejected an escape sequence` (once for each
error type), and `failed and was disabled`:

```sh
grep clauster.pty_keeper ~/.clauster/logs/<label>-*.keeper.log
```

## Everything looks fine but the session never responds

### Hosted / Direct Session: "cannot connect to claustrum"

This applies when `claustrum` is the selected transport.

**What you see:** a Direct Session fails with
`cannot connect to claustrum at <state_dir>/claustrum/daemon.sock`, or the
API returns `hosted channel unavailable: claustrum daemon not connected`.

**Most likely cause:** the claustrum daemon is not running (or not installed —
it is an optional dependency), or its socket path is wrong.

```sh
curl -s http://127.0.0.1:7621/healthz      # the claustrum block names the reason
clauster deps list                         # is claustrum installed?
tail ~/.clauster/claustrum/daemon.log      # what did the daemon last say?
```

Start with `/healthz`: its `claustrum` block carries an `error` describing why
the last start attempt failed — including the commonest case, the binary not
being found.

Authenticate that request on a deploy with `auth.enabled` — an unauthenticated
caller gets liveness only, with no `claustrum` block at all. The block is also
absent when Direct Sessions are off, and when the stream keeper is the transport. See
[Health checks](operations.md#health-checks) for what `/healthz` returns to whom.

**Mechanism:** [`claustrum` config
reference](reference/config.md#claustrum-hosted-live-view-channel-claustrumconfig).

### Direct Sessions refused on Windows with the stream keeper

**What you see:** a Direct Session fails, and the API returns
`hosted channel unavailable: the stream keeper transport needs POSIX; Windows keeps
the claustrum daemon`. `clauster doctor` shows a `hosted-transport` failure.

**Cause:** `hosted.transport` is `stream-keeper`, and the stream keeper runs only
on Linux and macOS. Clauster does not fall back to claustrum.

**Fix:** on Windows, remove `hosted.transport` from `clauster.yml`, so that the
Windows default (`claustrum`) applies, then restart Clauster. The `claustrum`
transport needs the claustrum binary (`clauster deps install claustrum`). It is
deprecated, and Clauster 2.0 removes it.

### A Direct Session shows "not reattached: this session's agent runs under ..."

**What you see:** after a restart, a Direct Session card shows the red `Error`
badge with `not reattached: this session's agent runs under the claustrum daemon,
which Clauster did not use for this restore`, or the same text with `the clauster
stream keeper`.

**Cause:** the session was running or crashed when the transport changed. The transport
changes when you edit `hosted.transport`, and when you upgrade to a Clauster that uses
the stream keeper by default (see [Upgrading](upgrading.md)). Clauster
uses one transport at a time, so it does not reattach a session of the other
one. Its `claude` process can still run. So Clauster refuses Stop, Kill, Forget
and Resume of the card, with text such as `cannot forget: the agent may still be
running, and the claustrum daemon cannot be reached to end it`.

**Fix:** to end the agent, set `hosted.transport` to the transport of the session
(`claustrum` or `stream-keeper`) and restart Clauster. Then stop the session, set
`hosted.transport` back, and restart Clauster again. A session
of the other transport that you ended with Stop or Kill does not need this: Resume
starts a new agent with `--resume` under the selected transport, and the
conversation continues. If Direct Sessions are off (`hosted.enabled: false`),
Clauster shows no hosted sessions. A stream keeper agent then runs on with no card.
Turn Direct Sessions on again to see and end it.

### "claustrum daemon unavailable at startup"

**What you see** (server log): `claustrum daemon unavailable at startup: ...`
— Clauster keeps running, but Direct Sessions are unavailable. Related
messages: `running claustrum daemon rejected the persisted token` and
`claustrum daemon connection lost`.

**Most likely cause:** the daemon failed to start or an old daemon is running
with a token Clauster no longer holds. `/healthz` reflects claustrum health;
restarting Clauster retries the connect-or-spawn cycle.

### Reattach failed after a restart

**What you see:** after a Clauster restart, a previously live Direct Session
card shows an error like `reattach failed: ...` (server log:
`hosted: reattach of <id> failed: ...`).

**Most likely cause:** the underlying daemon process ended while Clauster was
down, so there was nothing to reattach to. The transcript is not lost — start
a new Direct Session for the project and resume from the captured session.

### "stream lost: internal error (...)" on a Direct Session

**What you see:** a Direct Session card shows the red `Error` badge, and its
view shows `stream lost: internal error (<ExceptionName>)` (server log:
`hosted: pump for process <id> failed`, followed by a traceback).

**Most likely cause:** a bug in Clauster. Clauster could not process one line of
the session output and stopped reading that session. The view does not show the
exception message, because it can contain session output. The server log has
the full traceback. Its formatter masks known token and id shapes, but the
message can still quote session output. Please report the traceback as a bug.

Clauster then ends the agent at once with a forced kill (SIGKILL on Linux and
macOS; claustrum ends the job object on Windows), with no grace period, because
nothing can read its output or answer its prompts any more. A tool command that
the agent runs at that time also stops. An open permission prompt shows
`— session ended`, and Clauster sends no answer for it to the agent. The
transcript of `claude` keeps the conversation up to the last line that `claude`
wrote before the kill. If the card offers **Resume**, use it to continue the
conversation in a new agent.

A `stream lost:` line with any other text than `internal error (...)` means
that the claustrum daemon refused a request for the session, or that Clauster
lost its connection to the daemon. Clauster handles the session the same way:
it ends the agent and resolves open prompts. If Clauster cannot confirm the
kill, the server log shows `hosted: could not end agent <id> after pump
failure`. That can mean that the connection was gone and the kill failed, or
that the daemon received the kill but its reply did not arrive. Before you
resume such a session, make sure that its `claude` process is not still running
on the host.

### "output lost (N frames)" after a restart

**What you see:** a reattached Direct Session's view opens with a yellow
`output lost (N frames)` marker ahead of the replayed output (server log:
`hosted: daemon replay buffer evicted frames <first>-<last> for process <id>`).

**Most likely cause:** the agent produced more output while Clauster was down
than the claustrum daemon's per-process replay buffer holds, so the daemon
dropped the oldest frames before Clauster could read them. The marker is
deliberate — those frames are gone from the daemon and Clauster will not
pretend the stream is continuous. The conversation itself is unaffected: the
session keeps running and `claude` has still written its own transcript to
disk. Restarting Clauster promptly, or keeping sessions shorter, narrows the
window. The same marker can show after Clauster reconnected to the daemon while
it kept running: see
[When the daemon connection drops](concepts/how-it-works.md#when-the-daemon-connection-drops).

### A Direct Session shows "claustrum connection dropped" or "the reconnect failed"

**What you see:** a Direct Session card shows the red `Error` badge with one of
these texts. The server log has a `hosted: session <id> marked lost: ...` line
for the session. If the daemon
closed the connection, an earlier line says `claustrum: the daemon closed the
connection; reconnecting`.

- `claustrum connection dropped and the daemon no longer has this session`
- `claustrum connection lost; reattach failed: ...`
- `claustrum daemon connection lost and the reconnect failed: ...`

**Most likely cause:** the connection to the claustrum daemon ended, and Clauster
could not move the session to a new connection. In the first case the daemon
reconnected but no longer had the process: the process ended, or the daemon
restarted and lost it. In the other two cases the daemon did not answer, or
Clauster could not reach or start a daemon. Read `daemon.log` in the `claustrum/`
directory under `state_dir` for the reason that the daemon gives.

A card with the orange `orphan` badge instead means that the `claude` process
still runs, but Clauster could not reattach it. Its text says
`still running, but Clauster could not reattach it`. The cause can be a daemon
restart, a dropped connection or a request that timed out. While the dashboard
is open, Clauster checks each orphan again on every refresh. If the `claude`
process exits, the card loses the `orphan` badge and shows
`the agent exited after Clauster could not reattach it; session lost`.

If only the connection was lost, Clauster reattaches the session again over the
next daemon connection. If the daemon still has the process, the card shows
`Running` again. After `the reconnect failed`, that next connection comes only
when you start a new Direct Session, or use Resume or Restart on a Direct
Session. See
[When the daemon connection drops](concepts/how-it-works.md#when-the-daemon-connection-drops)
for each case.

The transcript is not lost. If the card offers **Resume**, use it to continue the
conversation in a new agent. If it offers **Kill**, the old `claude` process is
still running: kill it first. Resume on an `Error` card first ends the old agent
through the daemon. If the daemon refuses or does not answer that kill, Resume
refuses with `cannot resume: the old agent may still be running`. Read
`daemon.log` for the reason, and try again. Forget on an `Error` card does the
same. It refuses with `cannot forget: the agent may still be running, and the
claustrum daemon cannot be reached to end it` when Clauster cannot connect, and
with `cannot forget: the old agent may still be running, and the daemon refused
or did not answer the kill` when the daemon does not take the kill. A Stop or
Kill of an `Error` row through the API refuses the same way, with `cannot stop`
or `cannot kill`. With claustrum selected and no daemon connected, the text ends
`cannot be reached to end it (claustrum daemon not connected)`. With the stream
keeper selected, it ends `(this session runs under the claustrum transport, but
hosted.transport is stream-keeper)`. After the daemon kill, Resume, Forget, Stop and
Kill also end the agent by its process id when Clauster has one, so an agent
that outlived a daemon restart ends too.

### A Direct Session names a lost permission prompt

**What you see:** after a Clauster restart or a dropped daemon connection, a
Direct Session card shows an error that ends with `the agent was waiting on a permission prompt that Clauster could
not restore, so it cannot be answered here: Bash (request ...)`.

**Most likely cause:** the agent was waiting on that prompt when Clauster
stopped, and the reattach did not find the agent running. The daemon no longer
had the process, it refused the reattach, or the connection dropped. If the card
offers **Kill**, the `claude` process may still run and wait on the prompt: kill
it, then Resume the conversation. After a dropped connection, the next daemon
connection reattaches the session and opens the prompt again. On an `Error`
card whose agent may still run, or an `orphan` card, the text comes back after
each restart until you Resume, Kill or Forget the card, or until the agent exits.
The same text can show after a reconnect, with no restart. On a `Crashed` card
with no `orphan` badge, or a card that reads `claustrum connection dropped and
the daemon no longer has this session` with no `orphan` badge, the agent is gone,
so the text shows once. An `orphan` card whose agent exits shows it once too,
after `the agent exited after Clauster could not reattach it; session lost`. See
[A Direct Session's view after a restart](concepts/how-it-works.md#a-direct-sessions-view-after-a-restart).

## Getting more detail

### Raising the log level

> **New in 1.1:** the `log_level` key and its `CLAUSTER_LOG_LEVEL` override.
> Before that the server logged at `info` in every deployment.

Set `log_level` (default `info`) to raise the server's own verbosity — it
covers Clauster's loggers and uvicorn's alike:

```yaml
log_level: debug   # debug | info | warning | error
```

For a one-shot run, or in a container or unit file, use the env override
instead of editing the config:

```bash
CLAUSTER_LOG_LEVEL=debug clauster run -c clauster.yml
```

Either way the level is read **once at startup**, so restart Clauster after
changing it. What `debug` mostly adds is **uvicorn's own** debug records —
per-request and per-connection detail — plus a handful of Clauster's
best-effort cleanup diagnostics (a stop signal that was a no-op, a worktree
unlock that failed) and claustrum daemon lifecycle notes. It is a wider view of
the same events, not a separate decision trace.

Treat it as a diagnostic setting, not a steady state: it is high-volume, and
although every line still goes through the same redaction as `info` (see
[log redaction](security.md#log-redaction)), it records much more about what
the server is doing — so treat a `debug` log as sensitive and skim it before
attaching it to an issue.

Note the `logs.*` config keys are a different thing entirely: they control the
**bridge debug log** stream (rotation, ANSI stripping, redaction), not server
verbosity.

### Reading the bridge debug log (on-disk vs the redacted stream)

The dashboard's live tail is ANSI-stripped and redacted; the on-disk file
under `<state_dir>/logs/` is, by default, the **verbatim** debug log
(`logs.redact_session_url: false` — redaction happens only over the
WebSocket). Full walkthrough:
[Reading the bridge debug log](operations.md#reading-the-bridge-debug-log) ·
[`logs` config
reference](reference/config.md#logs-bridge-log-rotation-redaction-logsconfig) ·
[how redaction works](security.md#log-redaction).

### What `clauster doctor` checks actually mean

Doctor's output has two kinds of rows. The table lists the **core rows**,
present in every run:

| Row | OK means | A warn/fail usually means |
| --- | --- | --- |
| `config` | `clauster.yml` found and valid | `no config found: ...` / `config unreadable: ...` / `config is not valid YAML ...` / `invalid config: ...` (the "no config found" section above breaks these down) |
| `claude` | binary found, version ≥ `min_version` | not on PATH, too old, or a version that cannot be compared — see above |
| `claude-login` | usable `claude` credentials | not logged in — bridges fail to start |
| `projects_root` | the directory exists | wrong path in config |
| `git` | `git` on PATH | create/clone features unavailable |
| `state_dir` | writable | permissions — see above |
| `auth` | configuration consistent | one of the two auth refusals above |
| `port` | port free, or held by this deployment's own healthy server ([how doctor proves it](operations.md#show-the-running-servers-results)) | `already in use (Clauster already running?)` |
| `version` | build up to date | upstream has a newer release / stale checkout |
| `systemd` | `KillMode=process` (bridges survive a restart) | a restart would kill live pty bridges |
| `node-toolchain` | node resolvable for npx MCP servers | nvm-only node invisible to bridges |
| `workspace-trust` | `N/M discovered projects trusted` (OK when all are) | any untrusted discovered project — a session there will stall on the trust prompt (see above) |
| `bundle-env` | no running bridge, background agent or claustrum daemon has an older binary's environment (Linux only) | a process that an older standalone binary started; restart it as [described above](#in-a-session-node-fails-with-glibc_238-not-found-or-clauster-cannot-load-libpython). `could not be read` or `check not completed` means doctor could not read that process's environment, so it does not know. Check the process with [the `/proc` command](#in-a-session-node-fails-with-glibc_238-not-found-or-clauster-cannot-load-libpython), run as the user that owns the process (or with `sudo`) |

The rest belong to two **prefixed families** that grow as optional pieces are
added, so read the prefix rather than expecting this page to enumerate them:

- **`extra:<name>`** — an optional Python extra. Today: `extra:pyte` (live
  terminal view), `extra:apprise` (outbound notifications), and on Windows
  `extra:pywinpty` (Interactive Sessions). A warn carries the exact install
  hint (e.g. `pip install 'clauster[notify]'`). `apprise` is shown **only when
  notifications will actually send** — `notifications.enabled` with at least one
  `notifications.urls` entry (#1016); with the channel off or no URL configured,
  runtime never imports apprise, so it isn't a nag worth carrying here. `pyte` and
  `pywinpty` are always shown when missing: pyte also reassembles the bridge
  connect-URL and pywinpty is the Windows Interactive-Session backend, so they
  matter beyond the opt-in live-terminal view.
- **`binary:<name>`** — a bundled companion binary managed by
  `clauster deps`. Today: `binary:claustrum` (Direct Session daemon, shown
  when Direct Sessions are on and `claustrum` is the transport) and on Windows
  `binary:shawl` (service wrapper).
  A warn shows the `clauster deps install <name>` remedy. Presence is resolved
  the same way the daemon spawns, so a configured
  [`claustrum.binary`](reference/config.md#claustrum-hosted-live-view-channel-claustrumconfig)
  path (the minimal-PATH workaround) counts as present rather than warning falsely.
  For claustrum the row also reports the **detected version** from `claustrum
  --version` and warns (advisorily — never a doctor failure) when it can't be
  confirmed at or above the release clauster pins. A `go install`-built binary
  keeps the unstamped `claustrum-dev` sentinel, and a local build can report a
  bare commit SHA. Neither is a version, so when `--version` can't confirm
  the floor doctor reads the module version Go embeds in every binary and names
  the release outright — `claustrum v1.3.1 < required v1.7.1` rather than a
  can't-tell shrug. That fallback stays quiet unless it is certain: a build info
  blob that is absent, unreadable, records `(devel)`, or belongs to some other Go
  program leaves the original advisory in place. A separate `binary:<name>:shadow` warn
  appears when a managed `deps/bin` install exists but a different `PATH`/configured
  binary wins resolution, so you know which copy actually runs.

Family rows appear only when applicable on your platform and config, and they
warn, never fail: a missing optional piece leaves a feature dormant without
flipping doctor's exit code. `clauster deps list` shows the same inventory
with install state.

One more row appears only when Direct Sessions are on. `hosted-transport`
names the transport that runs Direct Sessions. With the stream keeper it reads
`stream keeper: hosted sessions run without claustrum`, and doctor does not check
for claustrum. With `hosted.transport: stream-keeper` on Windows that row is a
failure, because the stream keeper needs Linux or macOS. See
[Direct Sessions refused on Windows](#direct-sessions-refused-on-windows-with-the-stream-keeper).
With the Windows default, the row reads `claustrum daemon (the Windows default)`.

A `claustrum-deprecated` warning appears when a `claustrum` key is in
`clauster.yml`, when you set `hosted.transport: claustrum`, or when Direct
Sessions run on claustrum. claustrum is deprecated, and Clauster 2.0 removes it.
The warning says which transport runs Direct Sessions on this host, then names
the keys to change. The same text is in the server log at startup. To clear the warning on Linux or macOS, replace
`claustrum.enabled` with `hosted.enabled`, and remove the `claustrum` section and a
`hosted.transport: claustrum`. Read [Upgrading](upgrading.md) first, because a
running claustrum session cannot be stopped after the switch.

## Still stuck — filing a useful issue

### What to attach

- `clauster --version` and your OS / install method (pip, binary, Docker...).
- Full `clauster doctor` output — it is designed to be safe to share.
- The relevant server-log excerpt (`journalctl -u clauster` / `docker logs`).
  If `info` doesn't show the cause, reproduce with
  [`log_level: debug`](#raising-the-log-level) and attach that excerpt instead —
  scrubbed, as below.
- For bridge problems: the tail of the bridge's
  `<label>-<timestamp>-<seq>.log` — **scrubbed first, see below**.

The issue tracker is the support channel — see [Support](support.md).

### Scrubbing logs before you post them

!!! warning "The on-disk bridge log is not redacted by default"
    The redaction you see in the dashboard applies to the live stream only —
    with the default `logs.redact_session_url: false`, the on-disk log under
    `<state_dir>/logs/` is verbatim, including session URLs that act as
    bearer-equivalent credentials. Set `logs.redact_session_url: true` and
    reproduce if possible, then **review the log and scrub any remaining
    session URLs or secrets before sharing it** — even with redaction
    enabled, the redactor recognizes only the ids Clauster learned and known
    token shapes.

**Mechanism:** [Log redaction](security.md#log-redaction).
