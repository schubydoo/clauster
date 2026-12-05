# Security

Clauster's guiding principle is **fail closed, never silently**: auth gates
default to denial, and a configuration that would serve an unauthenticated
dashboard to the network is refused at startup rather than quietly accepted.

For what Clauster keeps on disk — and how to purge it — see
[Privacy & data at rest](privacy.md).

## Authentication (fail-closed)

The auth foundation lives in `auth.py` as pure, FastAPI-free functions (the web
wiring — middleware and cookie handling in `app.py`, route handlers in the
`routes/*.py` modules — sits above it). It offers
three trust paths:

- **Password login** → a signed-cookie session (`issue_session` /
  `read_session`).
- **Bearer token** → `Authorization: Bearer …`, checked against
  `auth.api_token_hash` or the `api_tokens` table (`verify_token`).
- **Reverse proxy** → peer-IP allowlist + an HMAC-signed header (`peer_trusted`
  / `verify_proxy_hmac`).
- **Cross-site guard** → a strict `Origin` allowlist (`build_allowed_origins` /
  `normalize_origin`). Unlike the credential paths above, this one is **not**
  gated on `auth.enabled` — see below.

### The master switch

`auth.enabled` is the master switch **for the credential paths**. The runtime
guard gates them on it, so **`password_required` or `reverse_proxy.enabled`
without `auth.enabled: true` is a silent open door** — the operator sets a
password, but the dashboard is still served to anyone. The config validator
refuses that combination on a non-loopback bind.

**The cross-site `Origin` guard is deliberately outside that switch.** It is a
CSRF/WS-hijack defence, not an authentication method: a browser page the operator
visits can reach a loopback-bound service regardless of whether a password is
set, so the allowlist is enforced on every unsafe method and every WebSocket
handshake **even when `auth.enabled` is false**. With auth off there is no
credential to exempt, so the gate rejects only a *present* `Origin` that isn't
allowlisted — an absent `Origin` (a CLI/script client, never a browser) still
passes.

`build_allowed_origins` auto-allows `127.0.0.1`/`localhost`/`[::1]` **at
`config.port`** for a loopback bind, and *nothing* for a non-loopback bind — so the
default deployment needs no configuration. Note what the auto-allow keys on: the
**bind host**, not the address the browser used. So a non-loopback bind rejects even
`http://localhost:<port>` — a published Docker port (the image binds `0.0.0.0`) is
the common case — and must list its browser-facing origin in `auth.allowed_origins`.
A loopback bind needs the entry too whenever the browser arrives by some other route:
a reverse proxy or tunnel (the `Origin` is the public hostname), or an SSH
port-forward onto a *different* local port (`-L 9000:localhost:7621` →
`http://localhost:9000`, port mismatch). With auth enabled this was already true; the
change extends the same requirement to auth-off deployments, which previously skipped
the check entirely. It fails closed and visibly — a rejected write with
`origin check failed`, or a WS that won't connect.

### Two startup validators

`ClausterConfig` runs a model validator (`_loopback_or_authed`) that refuses to
start when either of these holds:

1. **Non-loopback bind without enforced auth.** A `host` outside
   `{127.0.0.1, ::1, localhost}` requires `auth.enabled: true` together with
   `password_required` (and a hash), an `api_token_hash`, or `reverse_proxy.enabled` — unless you
   explicitly opt out with `auth.allow_unauthenticated_network`.
2. **`password_required` with no `password_hash`.** This would lock everyone out
   (or be silently skipped), so startup is refused with a clear message.

The "is auth actually enforced?" question is answered by a single shared helper
(`_missing_enforced_auth`) so the config validator and the `clauster doctor`
diagnostics agree.

### Passwords

Passwords are hashed with **argon2id**. Generate a hash with:

```sh
clauster hash-password
```

Store the resulting `$argon2id$…` string in `auth.password_hash` (or
`CLAUSTER_AUTH_PASSWORD_HASH`). Verification uses a constant-time path even when
no password is configured / the attempt is empty, to avoid a "no password set"
timing oracle.

### Login throttle (brute-force friction)

Failed logins are rate-limited in two layers, returning **`429` with a
`Retry-After`** when blocked:

- **Per-key** — a distinguishable client (its peer IP, a reverse-proxy-asserted
  user, or the client IP that an `auth.trusted_proxies` peer reports) is locked
  after 5 failures within 5 minutes. Anything that connects from a listed proxy
  address can forge that client IP, see
  [Client IP from `X-Forwarded-For`](networking.md#client-ip-from-x-forwarded-for).
- **Global backoff** — behind a trusted proxy that asserts *no* user and reports
  no usable client IP, every login shares the proxy's socket IP, so a per-IP lock
  would lock **everyone**
  out (one attacker DoS-ing all users). In that shared-IP case the per-key lock is
  skipped; instead, once failures across all clients cross a ceiling, attempts must
  wait an exponentially-growing interval (capped). A flood degrades to a delay, not
  a blanket lockout a legitimate user can never get past. A client IP from an
  `auth.trusted_proxies` peer gets both layers: its own per-key lock, and its
  failures count toward this ceiling. A direct client never meets this ceiling.

!!! warning "In-process only — not an account-security boundary"
    The throttle counters live in memory: they **reset on restart** and are **not
    shared across workers or replicas**. This is brute-force *friction*, not a
    durable lockout. For an internet-exposed deployment, put Clauster behind a
    fronting **IdP / IAP** (or use the reverse-proxy auth) as the real access
    control — see [Networking](networking.md).

### Sessions and cookies

- Sessions are **signed cookies** (`itsdangerous`) with server-side revocation —
  "log out everywhere" bumps a persistent session epoch; cookies issued before
  the bump are rejected even if they have not yet expired. (The signing secret
  itself is constant across logouts.)
- `session_max_age_seconds` defaults to 7 days.
- Each instance names its cookies after a short hash of its resolved `state_dir`,
  for example `clauster_session_1a2b3c4d5e6f`. Browsers scope cookies by host
  name, not by port. The per-instance name lets two instances on one host, at
  different ports, keep separate sessions. A cookie under any other name,
  including the old `clauster_session`, is ignored.
- Two instances with the same `state_dir` path still share one cookie name. Two
  containers from the Clauster image hit this, because each one uses the same path
  inside its container. If you run two containers under one host name, give each
  one a different `state_dir`, or serve each one on its own host name.
- `cookie_secure` controls the `Secure` flag: `auto` sets it only over https (or
  behind a trusted proxy reporting `X-Forwarded-Proto=https`); `always` forces
  it; `never` disables it.
- Clauster warns at startup when password auth is on but the cookie would likely
  ship **without** `Secure` (plain-http LAN, no TLS proxy). Put Clauster behind
  https / a TLS proxy, or set `auth.cookie_secure: always`.

### WebSockets & origins

WebSocket connections are **authenticated before accept** and origin-checked —
and the origin check runs **even when `auth.enabled` is `false`** (see
[The master switch](#the-master-switch)), because a cross-site page can open a
socket to a loopback service regardless of whether a password is set.
Add the proxy domain or any extra trusted origins to `auth.allowed_origins`.

## HTTP security headers

A `security_headers` middleware (`app.py`) stamps a set of defence-in-depth
headers on **every** response — including the auth guard's own 401/403/redirect
replies, not just route responses. They layer *behind* the primary
Origin/CSRF gate above; they are belt-and-suspenders, not the access control.

- **Content-Security-Policy** — a per-request, **nonce-gated** policy. The
  baseline is `default-src 'self'`; `script-src` lists a fresh per-request
  `'nonce-<value>'` (a `secrets.token_urlsafe(16)`, never a process-wide
  constant) so only the inline `<script>` blocks carrying the matching
  `nonce="…"` attribute run. `'unsafe-inline'` is **dropped** from `script-src`
  entirely — that is what blocks an injected inline script that lacks the
  nonce — and `'unsafe-eval'` is **dropped** too: Clauster ships the
  CSP-friendly `@alpinejs/csp` build (`alpine.csp.min.js`, `'self'`-allowed), so
  Alpine no longer needs a `new Function()` evaluator. `frame-ancestors 'none'`
  and `object-src 'none'` round out the clickjacking / plugin surface.
  `style-src` is **nonce-gated the same way**: its inline `<style>` blocks carry
  the matching nonce and `'unsafe-inline'` is dropped from it too — the only
  constraint that leaves is that Alpine `:style` bindings must use the object
  form. (If the nonce is ever absent on a degraded path the policy stays
  *stricter*, never looser — `'unsafe-inline'` is omitted from both regardless.)
- **`X-Frame-Options: DENY`** — refuses framing outright (a legacy companion to
  `frame-ancestors 'none'`).
- **`X-Content-Type-Options: nosniff`** — stops MIME-type sniffing.
- **`Referrer-Policy: same-origin`** — deliberately `same-origin`, **not**
  `no-referrer`. Under `no-referrer` a spec-compliant browser serializes the
  `Origin` of a same-origin native `<form>` POST navigation as the literal
  `null`, which the CSRF `Origin` gate then rejects — silently `403`-ing the
  login/logout forms. `same-origin` keeps the real `Origin` on same-origin
  navigations while still suppressing the referrer cross-origin. (Safe only
  while no secret rides a same-origin URL — Clauster credentials are all
  cookie/header-borne.)
- **`Strict-Transport-Security`** — emitted **only over HTTPS** (reusing the
  same secure-cookie detection), so a plain-HTTP LAN deployment never pins a
  browser to a scheme it can't serve. No `includeSubDomains`, to avoid bricking
  a sibling subdomain on a shared parent domain.

## Exposing beyond the LAN

Clauster defaults to a loopback bind and assumes **trusted host-local
infrastructure** — the gates above harden *that* model. But the README pitches
phone/remote use, and many will expose Clauster to a hostile network (Tailscale
Funnel, Cloudflare Tunnel, a public reverse proxy). Host hardening itself — OS
patching, firewalling, and the tunnel/proxy you front with — stays your
responsibility; the notes below are the Clauster-side minimums for that case.

### Require TLS

Never serve the dashboard or its session cookie over plain HTTP off-host.
Terminate TLS at a proxy or tunnel and force the secure cookie with
`auth.cookie_secure: always`, so the cookie can't ride a downgraded request in
the clear. Clauster already warns at startup when password auth is on but the
cookie would likely ship without `Secure` — on a hostile network, treat that
warning as a hard stop.

### Front with an identity-aware proxy

A single shared password is the weakest link for an internet-exposed deployment.
Put an **IdP / IAP** in front — an SSO/forward-auth proxy (Authelia, Authentik,
Cloudflare Access, Pomerium, oauth2-proxy) or a private overlay (Tailscale,
WireGuard) — so a real identity is checked *before* a request reaches Clauster.
The reverse-proxy path (peer-IP allowlist + an HMAC-signed user header,
`auth.reverse_proxy`) is built to trust exactly such a proxy. The proxy's
identity check is **admission, not access control**: Clauster is single-operator
by design, so whoever the IdP admits acts with the one operator's full host
control, and the config-write audit trail attributes actions to the constant
`admin` actor rather than the IdP identity. The IdP group is an on/off switch
for the whole host — it should contain exactly one person. Once it is your
primary gate, prefer **dropping `password_required` entirely** — the `/login`
route is deliberately exempt from the auth middleware (so a locked-out operator
can always reach it), which means there is *no* Clauster-side option to restrict
it to loopback. If you need to keep a password fallback, the fronting proxy must
block or `403` `POST /login` from non-loopback sources — that is the only
enforcement point.

### The login lockout is friction, not a boundary

The built-in failed-login throttle (per-key lock + a global backoff, returning
`429` + `Retry-After`) raises the cost of brute force, but its counters are
**in-process only** — they reset on restart and aren't shared across workers or
replicas, and behind a shared-IP proxy the global path degrades to a bounded
delay rather than a hard lockout. It is brute-force friction, not an
account-security boundary — the fronting IdP/IAP above is. See
[Login throttle](#login-throttle-brute-force-friction).

### CSRF & sessions on a hostile network

- Add the public origin(s) to `auth.allowed_origins`: the strict `Origin`
  allowlist on unsafe methods (and on WebSocket accept) is the CSRF guard, so an
  origin you don't list is rejected. Set it to your **public URL** (e.g.
  `https://clauster.example.com`), not the internal `host:` bind address — when
  TLS terminates at a proxy, the `Origin` Clauster sees is the public hostname,
  so a bind-address value silently `403`s every request.
- Sessions are signed cookies with server-side revocation — logout bumps a
  persistent epoch, so "log out everywhere" instantly kills a cookie that may
  have leaked. Keep `session_max_age_seconds` short for an exposed deployment.
- `SameSite=Lax` + `Secure` (above) limit cross-site cookie replay; the fronting
  proxy must not strip or forge the `Origin` / forwarded headers Clauster checks.

## Workspace trust

A bridge **refuses to spawn in an untrusted directory**. Trust lives in
`~/.claude.json` under `projects[<resolved-abs-path>].hasTrustDialogAccepted`. A
**git repository requires its own** trust grant: Claude Code 2.1.232 stopped
honoring a parent directory's grant for nested git repos, so a projects-root grant
no longer cascades to the repos under it. A non-repo directory still inherits from a
trusted ancestor. Clauster mirrors this exactly, so the dashboard never shows a repo
as trusted that the CLI would reject at spawn — it fails **closed**.

On Windows the key uses forward slashes (`C:/work/proj`), because that is the only
form the CLI reads. Older Clauster versions wrote `C:\work\proj`. Clauster still
counts such an older key and never deletes it. When Clauster starts a session in
that directory or below it, it copies to the forward-slash key the one older grant
that its trust check used, so the CLI does not stop at its trust prompt. Until that
first start, the dashboard shows the directory as trusted, but `claude` started by
hand in it still asks.

Two trust actions, both setting the flag for the project's own key:

- **Trust & start** — launching a session in an untrusted directory shows a
  confirm dialog (with a safety checkbox) that trusts the directory, then spawns.
  If you cancel while the trust request runs (**Cancel**, Escape, **Run Claude here**,
  or a click outside the popover), no session starts. The request already went
  out, so the directory is still trusted if the request succeeds.
- **Trust all** — a dashboard banner, shown while any discovered project is
  untrusted, grants every discovered project its own key at once. It exists to
  reconcile an install after the 2.1.232 change, where repos trusted only via a
  parent grant now read untrusted.

Trusted directories show a green shield and start with no prompt.

The `claude` CLI writes the same file concurrently, so the trust writer
(`trust.py`) guards it with two layers:

- **Atomic replace** (temp file + `os.replace`) so no reader ever sees a
  half-written file, and every key Clauster doesn't touch is preserved.
- **An advisory `flock`** held across the whole read-modify-write, taken on a lock
  file under `<state_dir>/locks/` keyed by the target's real path — never the
  target itself (`os.replace` swaps the inode) and never a `<file>.lock` sidecar
  beside it, which for a project `.claude/settings.json` would land inside your
  git-tracked tree. This serializes Clauster's own concurrent writers and shrinks
  the window against the CLI to the gap between the read-under-lock and the
  replace. POSIX only; on platforms without `fcntl` it degrades to a best-effort
  no-op (the atomic replace still prevents a torn file). Because the lock file is
  keyed under one deployment's `state_dir`, the cross-process guarantee covers a
  single Clauster deployment — the same scope as the config and `CLAUDE.md`
  writers, which share this lock.

A one-time `.bak` is taken before the first modification.

The writer changes `~/.claude.json` only when the file is missing or parses as a JSON
object that holds no `Infinity`, `NaN` or number too large for a double-precision
float (such as `1e400`, or an integer with 400 digits). If the file exists but does not
parse, or holds such a number, every write stops with an error and the file stays
byte-identical. A write that would add such a number stops the same way, so Clauster
never writes one. The `claude mcp` CLI saves the whole file again and writes such a
number as `null`. The `claude plugin` CLI does the same on `enable` and `uninstall`, and
any `claude` command does it when a start-up migration of a new CLI version is pending.
So before a config-write runs the `claude mcp` CLI, or a plugin or marketplace action
runs the `claude plugin` CLI, Clauster reads the file the same way and stops with the
same refusal. This check and the CLI run are two steps, and the CLI takes no lock. A
change that another program makes to the file between them is not seen. Every read of
the Plugins tab (a list, the plugin details, the plugins that a marketplace offers) and
every other `claude` process that Clauster starts, such as a bridge, run without this
check. So after a CLI upgrade, the first of them can still write such a number as
`null`.
Clauster does not replace a file that it cannot read with only the keys it sets. See [Troubleshooting](troubleshooting.md#claudejson-exists-but-is-not-a-valid-json-object)
for the repair.

> **Upgrading from 1.0.2 or earlier?** Those versions wrote the sidecar beside the
> target, so you may still have a 0-byte `settings.json.lock` / `.mcp.json.lock` /
> `.claude.json.lock` on disk. Clauster no longer creates or uses them and
> deliberately does not delete them — a file inside your project is yours, and
> unlinking a lock file is the very race the pattern avoids. Remove them by hand
> (and, if you committed one, `git rm` it) once no older Clauster is running.

## Auto-enable remote control

Before the first spawn, Clauster marks remote control acknowledged
(`hasUsedRemoteControl` / `remoteDialogSeen`) in the runtime user's
`~/.claude.json`. Without this a detached-stdin bridge would block forever on the
one-time interactive "Enable Remote Control? (y/n)" prompt it can never answer.
On by default (`claude.auto_enable_remote_control`); set `false` to manage the
flags yourself.

## Redaction guarantee

Clauster masks secrets in two ways. Only the first one is a guarantee.

1. **Exact values (guaranteed).** Clauster knows some secret values itself. For
   each bridge, these are the environment id (`env_…`), the session id
   (`session_…`), the code-session id that Clauster derives from it (`cse_…`)
   and the bridge id (a UUID). For each background job, this is its `cse_…`
   id. An environment id or a session id opens a remote session for anyone who
   has it. Clauster stores a value in memory whenever a bridge record gets it,
   for example from the bridge debug log, the bridge pointer file, the connect
   URL that the pty keeper reads, or the record that rediscovery rebuilds after
   a restart. It also stores the id from the state file of a background job.
   From the moment Clauster stores a value, the outputs that reach the browser
   mask it by exact match: the bridge-log stream, the live pty-screen view,
   hosted-session frames, transcript turns, `error_detail`, clone-job errors,
   agent text and the error texts of the ghost-environment reaper. The on-disk
   mirror masks it too when `logs.redact_session_url` is on. The store is never
   written to disk. Clauster drops the values of an instance when you forget
   the instance. The match ignores every character outside `[A-Za-z0-9_-]`, so a
   wrap, a hanging indent, a box border, padding, an escape sequence or an
   invisible character cannot split a value past the mask. Each piece of a
   split value is masked where it stands. A leak of a known value blocks a
   release.
2. **Shapes (best effort).** Every other secret is masked by its shape: ids and
   UUIDs that Clauster did not learn, and third-party tokens that Claude prints.
   [Log redaction](#log-redaction) below describes these masks and their known
   residue. [Config-write masking](#config-write-masking-best-effort) describes
   the masks of the config editor. A new gap in a shape mask goes to a later milestone. It does not
   block a release.

!!! warning "Limits of the exact-value guarantee"
    - A run of fewer than 7 characters of the random part of a value can show.
      The random part is the value without its `env_`, `session_` or `cse_`
      prefix. Such a run shows where the rest of the value is not visible (it
      scrolled off the screen, the program drew over it, it is not printed yet,
      or a shape mask already hides it), and in the cases of the next two
      items. Apart from those cases, a run of 7 or more characters never shows,
      whole or put back together across rows.
    - The bridge-log stream and the hosted `stderr` and `text` events are
      masked one line at a time, and a hosted-session frame one string at a
      time. If a value is split across lines or strings
      there, each piece is masked only when it holds 7 or more characters of the
      random part. The on-disk mirror, a transcript turn, `error_detail`,
      clone-job errors and agent text are masked as one block, so a line break
      inside them does not split a value.
    - A `_` or `-` between two pieces of a value is not ignored, because a value
      can hold these characters. Each piece is masked only when it holds 7 or
      more characters of the random part.
    - Hosted sessions stream each reply as many small partial-message frames
      (`content_block_delta` events) before the frame that holds the whole
      message. A value split across those frames cannot be matched, so Clauster
      empties their text before they reach the WebSocket, the event ring and
      the replay. The rest of each frame stays: its type, its index and the type
      of its delta. The frame with the whole message is masked as usual, and the
      dashboard shows that frame. A client that reads the delta text from the
      WebSocket gets empty deltas.
    - The guarantee starts when Clauster learns the value. The bridge-log stream
      reads the environment, session and bridge ids from the marker lines itself:
      from the top of the log when it opens, and from each line before it sends
      that line. So the line that first names an id is masked too. The stream
      takes the first id of each kind from any marker line. It takes a further
      one only from a line with a `[bridge:…]` or `[remote-bridge]` tag before
      the id. The count for each bridge run lets the stream store 4 ids of each
      kind from that run, counted over all connections to that run, so a client
      that reconnects cannot add more. Each start or resume of a bridge is a new
      run with a new log, and it gets a new count. The ids of earlier runs stay
      stored and masked until the instance is forgotten. The stream also keeps
      the first 4 ids of each kind over the life of the instance. The count for
      a run does not stop a store under that rule, so one run can hold more
      than 4.
      All runs of one instance keep at most 68
      ids of each kind. The ids the instance record holds do not count against
      these limits.
      Echoed text can carry such a tag too, so the tag does not prove that the
      bridge wrote the line. It only limits how many ids the store can gain. On
      the live
      pty-screen view, the keeper masks the session id from the first frame after
      it reads the connect URL. Before that moment, the keeper applies only the
      shape masks to that id. The Clauster process masks every value it knows
      again when it relays the frame. `error_detail` is masked when Clauster
      records it, so text recorded before Clauster learned an id keeps only the
      shape masks.
    - Clauster stores a value only if it has the form of a real id: letters,
      digits, `_` and `-` only, at least 16 characters after the prefix, and no
      run of 7 characters that occurs twice. Any other value gets only the shape
      masks.
    - On the live pty-screen view, a masked run of fewer than 10 cells shows as
      `*` characters, so that the row keeps its width.
    - Fields whose purpose is to give an id to the signed-in operator keep it.
      These are the instance record (`environment_id`, `starter_session_id`,
      `bridge_id`, and the `url` and `session_url` links behind the Open
      buttons), `starter_session_id` in the session detail of `clauster mcp`,
      `bridge_session_id` of a background job, and the ids that the
      [ghost-environment reaper](#ghost-environment-reaper) lists for you to
      select. Free text in the instance record and in a background-job record
      is masked. The reaper lists the name and the directory of each
      environment as the API returns them.
    - When `logs.redact_session_url` is false (the default), the debug log on
      disk keeps every id verbatim. See [Hybrid by default](#hybrid-by-default).

### Config-write masking (best effort)

When `config_write.enabled` is true, the dashboard reads Claude Code settings,
MCP servers, hooks, subagents and skills from disk and shows them in the
browser. Clauster masks the secrets in them by shape and by their place in the
file, so this masking is best effort under the rule above. The
[config editor guide](guides/config-editor.md) describes what each tab masks.

!!! warning "A credential used as a key shows in clear"
    The config editor masks values, not keys (the function `redact_secrets` in
    `src/clauster/config_write.py`). It masks a value under a
    secret-shaped key, a `${...}` reference, a URL with a user name or
    password, and every `env` and `headers` value of an MCP server. It does not
    mask a key by its name. A credential that is itself a key, for example the
    name of an entry in an `env` or `headers` map, therefore shows in clear on
    the config-write read surfaces. Do not use a credential as a key.

## Log redaction

The bridge debug log is streamed over a WebSocket and sanitized line by line
(`redact.py`). Redaction runs against the view a browser **renders**. That view
has the escape sequences removed, including the `OSC`, `DCS`, `SOS`, `PM` and
`APC` string sequences and their payloads. It also has the invisible control
characters removed, and the invisible Unicode characters a browser draws nothing
for: zero-width spaces and joiners, the bidirectional controls, the variation
selectors, the soft hyphen, the byte-order mark and the other code points in the
Unicode `Default_Ignorable_Code_Point` set. None of these can therefore split an
identifier into fragments too short for the word-boundary-anchored regexes. A
side effect is that these characters are deleted from every redacted view this
code produces, not only the streamed log. `sanitize_line` also redacts each
transcript turn (the usage view) and the streamed hosted-agent assistant text,
and `redact_for_disk` redacts `instance.error_detail` (with `redact_log_for_disk`
for a bridge stderr tail), clone-job errors and agent result text. Some of those surfaces are conversational prose, so the effect is
visible there: a joiner inside an emoji sequence (a family emoji) renders as its
separate glyphs, and a bidirectional mark in an Arabic or Hebrew turn is dropped.
Each is a redacted view, not the verbatim on-disk log, so this is accepted:
redaction wins over character fidelity in a redacted copy.

Removing those bytes can also *delete* a word boundary. `user<ESC>[32menv_<ULID>`
renders as `userenv_<ULID>`, which reads exactly like ordinary compound text such
as `userenv_production`. Clauster therefore records where each removal happened
and re-tries the same masks anchored at those positions. Tab, carriage return and
newline are never removed. They are visible separators, and the line structure
depends on them.

Four shape layers, on top of the exact values in
[Redaction guarantee](#redaction-guarantee):

1. **ID redaction (best effort).** Masks `env_` / `session_` / `cse_`
   identifiers (the prefix is kept readable) — these act as bearer-equivalent
   credentials in a URL — and **bare UUIDs** (account / instance identifiers the
   bridge prints in full; not bearer credentials, but kept off the stream). The
   live pty-screen view masks these to the neutral `<redacted>` token instead,
   with no readable prefix. The `<` the token adds is itself a word boundary, so
   it closes an identifier welded to another identifier.
2. **Secret-shape redaction (defense-in-depth).** A conservative allow-list of
   obvious secret shapes — GitHub tokens (`ghp_`/`gho_`/… , `github_pat_`),
   Clauster API tokens (`clauster_pat_…`), GitLab PATs (`glpat-`), AWS access-key
   IDs (`AKIA…`), OpenAI/Anthropic-style
   `sk-…`, Slack `xox[baprs]-…`, and `Authorization: Bearer …` headers.
3. **Secret-flag redaction (best effort, bridge log only).** In the bridge log,
   the value of a secret-named command-line flag shows as `<redacted>`. Claude
   Code copies what an MCP server prints to stderr into the debug log, and a
   server can print its own `args`. A flag is secret-named by the same names as
   in the [config editor](guides/config-editor.md): its name holds `token`,
   `secret`, `password`, `api-key` or a similar word. The forms are
   `--token=abc`, `--token abc`, `[--token abc]` and the list form
   `"--token", "abc"`, also with one dash. A quoted value is masked to the next
   quote of its kind, or to the end of the line. An unquoted value is masked to
   the next space, quote or line end, brackets and parentheses included. This
   mask runs after the other masks and only masks more. It runs on the bridge
   log stream, on `clauster logs`, on the on-disk copy that
   `logs.redact_session_url` writes, and on the stderr tail in the error
   detail of a standard bridge that failed to start. It does not run on the
   reason that a failed pty keeper gives. See the warning below for what it
   does not cover.
4. The bridge's own `[REDACTED]` output for most secrets — never relied on alone.

!!! warning "Limits of secret-flag redaction: these values show in clear"
    - A value after a flag with another name. The mask reads only the flag name.
    - A value on another line than its flag. The mask reads one line at a time,
      and Node prints a long `process.argv` array with one item on each line, so
      `console.error(process.argv)` shows the value.
    - A flag written directly after a word (`x--token abc`), or after a
      character other than a space, a tab, a quote, `[` or `(`.
    - A value after a separator other than `=`, a run of spaces or tabs, or a
      quoted comma (`{"--token": "abc"}`, `--token: abc`).
    - The rest of an unquoted value from a quote in it on
      (`--password=ab"cd` shows `"cd`).
    - An unquoted value that starts with `-`, and the value of a `--no-...`
      flag, unless the value follows `=`.
    - The rest of a quoted value after an escaped quote (`"ab\"cd"` shows `cd"`).
    - The last `]` or `)` of an unquoted value, when the flag comes after `[` or
      `(` (`[--token ab]]` shows one `]`).

A flag that is not a credential can show a mask too, for example the value of
`--max-tokens`. Secret-flag redaction does not run on the live pty-screen view,
on hosted sessions, or on transcripts. There a permission request shows the
command that Allow runs, and a mask could hide part of that command.

!!! warning "Known limitation (by design)"
    The secret-shape layer is a **shape allow-list** anchored on word
    boundaries. It will **not** catch a novel/unstructured high-entropy secret —
    a bearer value that isn't literally `Bearer …`, a raw JWT, or a vendor token
    whose prefix isn't listed. That is acceptable because it is
    defense-in-depth: the guarantee is the exact-value masking in
    [Redaction guarantee](#redaction-guarantee), and the
    `env_`/`session_`/`cse_` + UUID shapes back it. Add new shapes as they
    appear rather than assuming coverage.

!!! warning "Bounded scope: an identifier written mid-token stays visible"
    A mask needs a word boundary before the identifier, or the position of a
    removed escape. An identifier whose preceding characters were written as
    plain text (`xyzenv_<ULID>`) has neither, so it is not masked. That is a
    different threat: producing it means already controlling the whole line, and
    an attacker who can print arbitrary text beside an identifier does not need
    to smuggle it past the mask. The case that matters is the escape weld, where
    Clauster's own bridge prints the real identifier and an injected escape only
    deletes the boundary. This bounded scope is for the streamed log and the
    on-disk mirror. On every surface, a secret welded onto an ordinary word
    before it (`agentghp_<a>`) stays visible. On the live pty-screen view, a
    welded id without the `01` shape stays visible, unless it starts inside a
    masked token. All of this residue applies only to an id that Clauster does
    not know. A known id is masked wherever it stands, see
    [Redaction guarantee](#redaction-guarantee).

Three shapes do not need a word boundary before them, on the streamed log, the
on-disk mirror and the live pty-screen view. A UUID is masked wherever it
appears: welded onto the word before it (`run_<UUID>`), onto the word after it,
or onto another UUID. A secret that starts inside a masked token, or right at
its end, is masked too. So every secret in a chain of secrets written with no
separator is masked, for example `ghp_<a>ghp_<b>`, `AKIA<a>AKIA<b>` or
`bearer <a>bearer <b>`. A secret also needs no word boundary after it, so a
secret welded to the word after it is masked. An identifier (`env_`,
`session_`, `cse_`) that starts inside a masked token, or right at its end, is
masked too, for example `AKIA<a>session_<b>` or `<UUID>env_<b>`.

A real identifier has the `01` shape: `env_`, `session_` or `cse_`, then `01`,
then eight or more letters or digits. Such an identifier needs no word boundary
after it, on every surface. On the streamed log and the on-disk mirror, it still
needs a word boundary before it, or the position of a removed escape. So
`x session_01<a>_backup` is masked, and so is every identifier in a chain
written with no separator, for example `x env_01<a>session_01<b> y`. The mask
covers the whole run of letters and digits after `01`, because nothing marks
where the identifier ends. A word written directly after the identifier, with
no separator, is therefore masked with it. The masked identifier shows as the
neutral `<redacted>` token, without its readable `env_`, `session_` or `cse_`
marker. On the streamed log and the on-disk
mirror, a second identifier joined to the first by `_`
(`x env_01<a>_session_01<b>`) has no word boundary before it, so it stays
visible, unless Clauster knows it. The live pty-screen view masks it.

The whole value of a `bearer` header is masked, also when it holds a UUID, an
identifier or another token (`Bearer <UUID>.<b>`). On the streamed log and the
on-disk mirror, an identifier inside the value keeps its readable `env_`,
`session_` or `cse_` marker: `Bearer env_<a>` shows as
`<redacted>env_<redacted>`.

A terminal has already discarded the escape on the live pty-screen view. So that
view also masks a real identifier welded onto the word before it
(`agentsession_01<a>`). An ordinary compound name such as
`resolve_session_transcript`, or a name that only looks like an identifier, such
as `session_timeout_ms`, stays readable on every surface, unless it is written
directly after a masked token.

On the live pty-screen view, a long token can wrap onto the next row, and
neither half matches a mask alone. Clauster joins the wrapped rows before it
masks. This covers the terminal's own wrap at the right edge, and a wrap that
Claude's TUI makes itself: the row stops short of the edge, and the next row
starts after an indent. Clauster treats two rows as one wrapped line only when
the first word of the lower row does not fit at the end of the upper row, less
a margin of 8 columns. Because of that margin, a separate line can be read as a
wrap when the row above it ends near the right edge. If that row ends in an
identifier or a secret, the first word of the next line is masked with it.

Each check on the live pty-screen view has a fixed amount of work: per row, per
line that the terminal wrapped, and per line that Claude's TUI wrapped. A
crafted screen, for example a long chain of identifiers written with no
separator, cannot make a check slow. If a row or a wrapped line needs more work
than that, Clauster masks all the text in it. It does not skip the check.

Three gaps remain:

- A very short tail under a right margin wider than 8 columns is not joined.
- A first word of wide (CJK) characters counts as one column per character,
  so it can seem to fit when it does not.
- A token that wraps inside one cell of a multi-column table is not at the
  row edge.

### Hybrid by default

Redaction is **hybrid** by default: the on-disk log keeps IDs verbatim (for local
debugging), and only the WebSocket stream is redacted. Set
`logs.redact_session_url: true` to redact the session URL on disk too. ANSI
stripping in the stream is controlled by `logs.strip_ansi_in_stream` (default
on).

## Clone / SSRF guards

Project clone URLs are user-supplied and hit the network from the host, so
`clone` defaults are strict: only `https` / `ssh` schemes, private/LAN IP targets
blocked by default (`allow_private_hosts: false`), a size cap, and a timeout.
Targeted LAN access is an explicit `allowed_private_cidrs` opt-in — each entry is
validated as a CIDR at load so a malformed allow-list entry fails fast instead of
silently never matching.

Outbound lifecycle webhooks (`webhooks.py`) are the host's **other** egress
path, so they carry their own opt-in SSRF deny-list. Set
`webhooks.block_private_targets: true` (default `false`) to drop any webhook URL
whose host is — or resolves to — a loopback / link-local / private / CGNAT /
metadata IP, using the **same** private-range classifier as the clone guard
(it imports `provisioning._EXTRA_PRIVATE_NETS`). Default-off preserves the
LAN-receiver use case. See
[`webhooks`](reference/config.md#webhooks-outbound-lifecycle-webhooks-webhooksconfig)
in the configuration reference for the field.

## bypassPermissions footgun gate

A bridge can never be spawned with `--permission-mode bypassPermissions` unless
the project sets `allow_bypass_permissions: true` in `clauster.yml` (the hard
ceiling). The dashboard's per-session typed-confirm is the second layer.

Clauster checks the ceiling again when you resume a stopped bridge or a hosted
session. It checks the mode that the session was started with against the current
configuration, so a session started in bypass mode gets a 403 on resume after you
remove `allow_bypass_permissions: true`. Clauster reads `clauster.yml` only at
startup, so a changed ceiling takes effect after a restart. The check does not stop
a session that is still running: a session keeps the mode it was started with until
you stop it.

The same ceiling gates the `inherit` permission mode (**No forced mode** in the
launch picker). `inherit` passes no `--permission-mode` flag, so the session takes
its mode from `permissions.defaultMode` in a settings file. Claude Code accepts a
`bypassPermissions` value there from user settings (`~/.claude/settings.json`),
managed settings, and a `--settings` file. Clauster refuses to write that value, but
it cannot prevent a person or an administrator from writing it. Clauster also cannot
read every managed source (server-managed settings, and MDM or registry policies), so
it does not try to inspect the files. Instead, it refuses `inherit` itself:

- The launch picker offers **No forced mode** only on a project with
  `allow_bypass_permissions: true`. On another project, a launch whose configured
  default (`instance_defaults.permission_mode`) is `inherit` or `bypassPermissions`
  starts at **Ask each time**, and a note under the picker gives the reason.
- A Desktop launch with **No forced mode** asks you to type the project name, as
  `bypassPermissions` does.
- Every launch channel (standard bridge, Interactive Session, browser/hosted, and
  background runs) refuses `inherit` with a `403` on any other project. This
  includes a request that names no mode while `instance_defaults.permission_mode`
  is `inherit`.
- A resume of a stopped bridge or a hosted session that was started with `inherit`
  gets the same `403` after you remove the ceiling.
- A resume of an ended background run uses `instance_defaults.permission_mode`, like
  a new background run that names no mode. If that default is `inherit` or
  `bypassPermissions`, the resume needs the ceiling of every project whose directory
  holds the run's directory. This includes each entry under `projects_root`, with or
  without a config entry, so a symlink alias directly under `projects_root` needs its
  own ceiling too. On Windows a junction counts as a symlink. If Clauster cannot list
  `projects_root`, it refuses the resume, and the `403` names the listing error.
  Clauster compares the resolved paths, so a `..` cannot borrow
  another project's ceiling, and a run in no project is refused. A deeper link, or a
  link outside `projects_root`, counts as the directory that it resolves to.
  Clauster resolves the run's directory once and starts the resume in that resolved
  directory, so a link in the recorded path that changes after the check does not
  move the resume.

Claude Code ignores `bypassPermissions` in a project's `.claude/settings.json` and
`.claude/settings.local.json` (the session starts in the default mode), so a value
committed to a repository cannot turn `inherit` into bypass. Claude Code versions
before 2.1.257 did not ignore it. The `inherit` value is a Clauster launch-time
sentinel, not a claude mode, so Clauster never writes it into
`permissions.defaultMode`, and it never reaches the subprocess argv.

## Ghost-environment reaper

The reaper (`clauster reap-environments`) defaults to a **dry run** and fails
closed: if it cannot enumerate the live bridge set it aborts rather than risk
archiving a still-live environment. The destructive **dashboard** surface is off
by default and gated by `reaper.ui_enabled`; archive is reversible, force-delete
requires typing `DELETE`.

It is also **scoped to this instance's `projects_root`**. The environment list is
account-wide while the liveness check is instance-scoped — it sees only this OS
user's sessions and this instance's projects — so an environment outside
`projects_root` is unattributable and never reaped. Without that rail, reaping on
one instance could archive another instance's *live* environment and tear down
its running session. The CLI line and the dashboard panel both say how many
environments were outside `projects_root` and not considered. See
[`clauster reap-environments`](reference/cli.md#clauster-reap-environments-archive-ghost-environments)
for the scope rules, including the shared-`projects_root` caveat.
