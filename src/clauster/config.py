"""Configuration loading for Clauster.

Search order:  $CLAUSTER_CONFIG  ->  ./clauster.yml  ->  $CLAUSTER_HOME/clauster.yml
Any scalar or list key is overridable via env: CLAUSTER_<UPPER_SNAKE_CASE_PATH>=value
(lists comma-separated); dict keys (projects, claude.env, webhooks.events) are file-only.
Every such var also has a CLAUSTER_<...>_FILE form that reads the value from a file
(file wins; trailing whitespace stripped) — for secrets rendered to /run/secrets by
Docker/K8s/Vault, keeping them out of the process environment.
Schema is additive-only: old configs must always validate against newer versions.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import types
from pathlib import Path
from typing import Literal, Union, get_args, get_origin

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from .logging_config import LogLevel
from .reconcile import resume_mode_to_launch_mode, show_cost_to_mode

_log = logging.getLogger("clauster.config")

SCHEMA_VERSION = 1
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

# The spawn/permission modes `claude remote-control` accepts (this list last
# verified against `claude remote-control --help` at claude 2.1.156 — a check
# version, distinct from the `min_version` support floor below). worktree requires
# a git repo; bypassPermissions is footgun-gated (see `ProjectConfig.allow_bypass_permissions`).
SpawnMode = Literal["same-dir", "worktree", "session"]
PermissionMode = Literal[
    "default", "plan", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "inherit"
]
# How a bridge is launched. "standard" = Server Mode: the headless `claude remote-control`
# subcommand server (multi-session, survives a restart, no conversation resume).
# "pty" = Interactive Session: the `claude --remote-control` flag form under a PTY keeper,
# which is single-session but genuinely restores prior context on restart.
ResumeMode = Literal["standard", "pty"]
# Orthogonal to ResumeMode: which substrate hosts a managed session. "remote-control"
# is the bridge (standard/pty modes above); "hosted" is the Direct Session channel — the
# claustrum-daemon headless stream-json channel (CL-4). ResumeMode applies only to the
# remote-control channel.
SessionChannel = Literal["remote-control", "hosted"]
# Display-name <-> wire-token map (UI/docs say the left, code/config keep the right):
#   "Server Mode"         == ResumeMode "standard"  (claude remote-control, multi-session)
#   "Interactive Session" == ResumeMode "pty"       (claude --remote-control, true resume)
#   "Direct Session"      == SessionChannel "hosted" (claustrum stream-json channel)
#   "Background Agent"    == claude --bg agent-view run (no ResumeMode/SessionChannel token)
# Never rename the wire tokens above — only the display names are user-facing.
SPAWN_MODES: tuple[str, ...] = ("same-dir", "worktree", "session")
RESUME_MODES: tuple[str, ...] = ("standard", "pty")
# The per-launch sandbox option (#780, disabled since #1037) is REMOVED. Claude Code 2.1.300
# dropped `--sandbox` / `--no-sandbox` from `claude remote-control` (they never reached the
# session worker), and passing either now makes the bridge exit at once, so no spawn path
# builds either flag. Sessions are sandboxed through `sandbox.enabled` in a Claude Code
# settings file instead. An old API body, MCP call or `clauster start --sandbox` may still
# carry a value: it is accepted and ignored with SANDBOX_REMOVED_NOTE, never refused. The
# old `instances.sandbox_mode` column stays in the schema, unread and unwritten, so an older
# Clauster can still open the database.
LEGACY_SANDBOX_VALUES: tuple[str, ...] = ("default", "on", "off")
SANDBOX_REMOVED_NOTE = (
    "the per-launch sandbox option is removed and was ignored; to sandbox sessions, set "
    "sandbox.enabled in a Claude Code settings file (with config_write enabled, the dashboard "
    "Settings tab can edit it)"
)


def removed_sandbox_note(value: object) -> str | None:
    """Return :data:`SANDBOX_REMOVED_NOTE` when a caller still sent a ``sandbox`` value.

    ``None`` (the field is absent) returns ``None``. Any other value, of any type, is
    accepted and ignored: the caller logs the note and shows it as a spawn warning.
    """
    return None if value is None else SANDBOX_REMOVED_NOTE


# The sentinel that means "force nothing" (#1231): every spawn channel OMITS
# `--permission-mode` entirely for this value, so the session starts in whatever
# permission mode the plan/CLI would give it on its own. It is NOT a claude mode
# string and must never reach a subprocess argv or a claude `settings.json`
# `permissions.defaultMode` (see `config_write_permissions.RECOGNIZED_MODES`).
# Passing the flag is not equivalent to reaching the same mode at runtime — claude
# bakes `--permission-mode` into the session's spawn-time system prompt — so this
# is the only way to launch with that spawn-time effect absent.
INHERIT_PERMISSION_MODE = "inherit"
PERMISSION_MODES: tuple[str, ...] = (
    "default",
    "plan",
    "acceptEdits",
    "auto",
    "dontAsk",
    "bypassPermissions",
    INHERIT_PERMISSION_MODE,
)
# The modes the per-project `allow_bypass_permissions` ceiling gates (TASK-335). The
# ceiling has to gate `inherit` as well as `bypassPermissions`: with no flag passed, a
# `permissions.defaultMode: bypassPermissions` in user, managed or `--settings` settings
# takes effect, and clauster cannot read every one of those sources (server-managed and
# MDM/registry policy among them), so the gate refuses the mode itself instead of
# probing files.
CEILING_GATED_MODES: frozenset[str] = frozenset({"bypassPermissions", INHERIT_PERMISSION_MODE})

# Canonical permission-mode labels — the SINGLE source of truth for every label
# surface (#685). Each mode carries three forms:
#   short  — compact chips/badges (Run button, hosted row): "Plan only"
#   long   — pickers/dropdowns (launch <select>, config editor): "Plan only (read-only)"
#   effect — the plain-language inline hint under the picker: a full sentence.
# Server-injected into the template once; the launch <select>, the JS permLabel()/
# permissionEffect() helpers, and the config editor's choice labels all read from
# THIS map — never a hand-maintained copy. The bypassPermissions "(Desktop only)"
# caveat lives OUT of the label as a separate contextual hint (BYPASS_DESKTOP_HINT)
# so it isn't baked into the label string.
PERMISSION_LABELS: dict[str, dict[str, str]] = {
    "default": {
        "short": "Ask each time",
        "long": "Ask each time (default)",
        "effect": "Asks before each tool use — the safe default.",
    },
    "plan": {
        "short": "Plan only",
        "long": "Plan only (read-only)",
        "effect": "Read-only planning; makes no changes until you switch modes.",
    },
    "acceptEdits": {
        "short": "Auto-accept edits",
        "long": "Auto-accept edits",
        "effect": "Auto-accepts file edits; still asks for other tools.",
    },
    "auto": {
        "short": "Auto-approve safe",
        "long": "Auto-approve safe",
        "effect": "The model auto-approves what it judges safe; asks otherwise.",
    },
    "dontAsk": {
        "short": "Never prompt",
        "long": "Never prompt — deny unknowns",
        "effect": "Never prompts — denies anything not pre-approved.",
    },
    "bypassPermissions": {
        "short": "Skip all checks ⚠",
        "long": "Skip all checks ⚠",
        "effect": "Skips every permission check — the agent may do anything.",
    },
    # Listed LAST deliberately: the six above are ordered by how much they let the
    # agent do, and "don't force a mode" isn't a point on that axis — it opts out of
    # the choice entirely. It never REQUESTS anything itself — but with no flag
    # passed, a settings.json `permissions.defaultMode` takes effect, including a
    # `bypassPermissions` in user or managed settings that clauster refuses to write.
    # So it is offered only where the bypass ceiling is on (CEILING_GATED_MODES).
    INHERIT_PERMISSION_MODE: {
        "short": "No forced mode",
        "long": "No forced mode (session default)",
        "effect": "Forces nothing — the session starts in its own default permission mode.",
    },
}

# Contextual hint for bypassPermissions in the launch picker — kept OUT of the
# label (#685) because it is true only of the Desktop/bridge launch, not of the
# mode itself. The picker appends it to the long label only on that option.
BYPASS_DESKTOP_HINT = "(Desktop only)"


class ClaudeConfig(BaseModel):
    """Settings for the `claude` binary and bridge-spawn behavior."""

    binary: str = Field(
        default="claude",
        description="The `claude` binary name or path (resolved to an absolute path "
        "before spawning).",
    )
    min_version: str = Field(
        default="2.1.145",
        description="Minimum acceptable `claude` version, as a numeric version such as `2.1.145`. "
        "A single number is allowed (`2` means `2.0.0`). `clauster doctor` fails the `claude` "
        "check if it cannot compare this value.",
    )
    agents_json_poll_interval_seconds: int = Field(
        default=30,
        ge=1,
        description="How often (≥1) the inspector cross-checks `claude agents --json` "
        "for liveness; lower = snappier live indicators + crash detection, at the cost of "
        "more subprocess spawns.",
    )
    startup_grace_seconds: float = Field(
        default=60.0,
        gt=0,
        description="How long (>0) a freshly-spawned bridge may stay alive without "
        'registering an environment before it is marked `ERROR`. Liveness alone is not "running". '
        "The time starts after the 15-second readiness wait of the spawn, so a bridge that never "
        "registers reads `ERROR` about 15 seconds plus this value after the spawn (about 75 "
        "seconds at the default).",
    )
    auto_enable_remote_control: bool = Field(
        default=True,
        description="Before the first spawn, mark remote control acknowledged "
        "(`hasUsedRemoteControl` / `remoteDialogSeen`) in `~/.claude.json` so a "
        "detached-stdin bridge isn't stuck on the one-time \"Enable Remote Control? "
        '(y/n)" prompt. Set `false` to manage it yourself.',
    )
    resume_recap: bool = Field(
        default=False,
        description="Install a `SessionStart` hook in the runtime user's "
        "`~/.claude/settings.json` that recaps the most recent prior transcript for the "
        "cwd into a restarted (standard-mode) bridge. Opt-in: edits the user's Claude "
        "settings and injects prior turns. A `settings.json` that cannot be read, or that "
        "holds content other than a JSON object, is never rewritten: the hook is skipped "
        "with a warning and the bridge still starts. A missing or empty file gets the hook.",
    )
    resume_recap_max_chars: int = Field(
        default=8000,
        ge=500,
        description="Character budget (≥500) for the recap injection (most recent turns kept).",
    )
    launch_mode: ResumeMode = Field(
        default="standard",
        description="Launch mode for **new** bridges. `pty` = native true-resume under a "
        "PTY keeper (a POSIX pty, or a ConPTY keeper on Windows with the `pty` extra "
        "installed; falls back to standard when that extra is absent). A bridge keeps the "
        "mode it launched with — editing this never re-modes a running or stopped bridge. "
        "(Renamed from `resume_mode`, still accepted as a deprecated alias.)",
    )
    pty_screen_enabled: bool = Field(
        default=False,
        description="(pty mode) Publish a redacted, read-only render of the bridge's live "
        "terminal screen for the dashboard's live-terminal view (#534). Off by default; "
        "needs the optional `pyte` dependency (`pip install 'clauster[pty]'`) — without it the "
        "feature stays dormant. The standalone binary does not bundle `pyte` (LGPL): install "
        "it there with `clauster deps install pty` (#904), or manually side-load `pyte` by "
        "setting `CLAUSTER_PYTE_PATH` to a directory holding an installed "
        "`pyte` (#702) — the binary appends it to `sys.path` only when set. The "
        "render is best-effort secret-redacted, so treat the live view as auth-gated, not "
        "secret-proof. It also masks a real identifier welded onto the word before it by a "
        "discarded escape, so `agentenv_01<id>` masks while an ordinary name such as "
        "`resolve_session_transcript` stays readable. A masked identifier shows the neutral "
        "`<redacted>` token here, without the `env_`/`session_`/`cse_` prefix the log keeps. A "
        "welded secret, and a welded identifier without the leading `01` shape, stay visible.",
    )
    pty_launcher: Literal["native", "rex"] = Field(
        default="native",
        description="(pty mode) What holds the terminal of a new pty bridge. `native` = "
        "Clauster's own PTY keeper. `rex` = a tab in Rex (the terminal multiplexer from "
        "superlogical.com), so you can watch the bridge and type into it from the Rex app while "
        "Clauster still manages it: one Rex session per project, labeled `clauster:<project>`, "
        "and one tab per bridge. Linux and macOS only. Clauster runs the bridge with no shell, so "
        "Rex never restarts it on its own, and Clauster resolves `rex` on the PATH of the "
        "bridge. A missing `rex` or an unreachable Rex server gives an `ERROR` row with the "
        "reason; Clauster never falls back to the keeper. Caveats: Rex keeps the full "
        "scrollback of each tab on its server unredacted; Rex saves the environment of each "
        "terminal, so Clauster refuses the launch when a variable name in the bridge's "
        "environment looks like a credential (for example `ANTHROPIC_API_KEY`); every process "
        "of the same user can drive the tabs through the Rex socket; a variable that only the Rex "
        "server's environment has also reaches the bridge, such as `SSH_AUTH_SOCK`, which lets "
        "the agent use the user's SSH agent (a native bridge does not get it). Clauster never "
        "starts a Rex server (`REX_AUTOSTART=0`): start it yourself, and when Clauster runs as a "
        "system service, set `REX_SERVER` or `XDG_RUNTIME_DIR` in `claude.env` so `rex` finds it. "
        "A Rex server that stops takes its bridges down with it, so run `loginctl enable-linger` "
        "for that user on Linux. Standard bridges are not affected.",
    )
    path_append: list[str] = Field(
        default_factory=list,
        description="Directories appended to the bridge subprocess `PATH` so a `claude` "
        "session can resolve user-local tools (e.g. `~/.local/bin`) that a minimal service "
        "`PATH` omits. `~` is expanded; entries are appended in order after the inherited "
        "`PATH`, never replacing it. Applies to both standard and pty bridges.",
    )
    node_from_nvm: bool = Field(
        default=True,
        description="Resolve nvm's `default` node version at each bridge spawn and prepend "
        "its bin dir to the bridge subprocess `PATH` (before the base PATH). Puts `node`/"
        "`npx`/`npm` AND any nvm-global CLI (e.g. `agent-browser`) — all of which live in "
        "that one bin dir — on the raw process `PATH`, so they resolve in EVERY spawn "
        "context, not just `bash -c`: dash/`sh -c`, direct `execvp` (how Claude Code "
        "spawns MCP stdio servers), and subagents all inherit it, unlike a `BASH_ENV` "
        "nvm-init which only non-interactive bash sources. Fixes `npx`/`node`-based MCP "
        "servers (e.g. codecov, context7) showing `✘ Failed to connect` under a systemd "
        "deployment. On by default and fail-safe: a no-op (never raises) when nvm, its "
        "`default` alias, or POSIX `bash` aren't available — spawn is never blocked by "
        "this. Prepended (not appended, #1018) so nvm's node WINS over a distro `node` "
        "already on the base `PATH` (e.g. `/usr/bin/node`) — so it also takes precedence "
        "over a `node` in `path_append`. POSIX-only (nvm is a bash function); ignored on "
        "Windows. Set to `false` "
        "to opt out (e.g. you pin node another way).",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Extra environment variables overlaid on the bridge subprocess. Applied "
        "AFTER Clauster's secret scrub, so a key matching a Clauster secret name "
        "(`CLAUSTER_*` with SECRET/PASSWORD/TOKEN/HASH) is dropped and can never "
        "re-introduce a scrubbed credential. Applies to both standard and pty bridges. "
        "In the standalone binary it is also applied after Clauster removes the binary's "
        "own runtime variables (`_PYI_*`, and its unpack directory in `LD_LIBRARY_PATH`), "
        "so an `LD_LIBRARY_PATH` set here reaches the bridge.",
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_resume_mode(cls, data: object) -> object:
        """Accept the legacy `resume_mode` key as an alias for the renamed `launch_mode`.

        `claude.resume_mode` was renamed to `claude.launch_mode` (the old name read like a
        resume on/off toggle, #540). Existing `clauster.yml` files keep working: the legacy
        key maps to `launch_mode` with a deprecation warning. If both are set, `launch_mode`
        wins and the legacy key is ignored (also warned) rather than silently picking one.
        """
        if isinstance(data, dict) and "resume_mode" in data:
            data = dict(data)
            legacy = data.pop("resume_mode")
            if "launch_mode" in data:
                _log.warning(
                    "config: both `claude.launch_mode` and the deprecated `claude.resume_mode` "
                    "are set — using `launch_mode`, ignoring `resume_mode`. Remove `resume_mode`."
                )
            else:
                data["launch_mode"] = resume_mode_to_launch_mode(legacy)
                _log.warning(
                    "config: `claude.resume_mode` was renamed to `claude.launch_mode`; the old "
                    "key still works but is deprecated. Please rename it in your clauster.yml."
                )
        return data


class InstanceDefaults(BaseModel):
    """Per-bridge defaults: spawn/permission mode, session-name prefix, and capacity limits."""

    spawn_mode: SpawnMode = Field(
        default="same-dir",
        description="Default spawn mode for new **bridge** sessions (the standard / pty launch "
        "flow) — where the session's working directory lives. `worktree` requires a git repo, "
        "and for an Interactive Session at least one commit; `session` runs in a fresh "
        "sandbox. Bridge launches only — hosted (browser) sessions ignore this.",
    )
    permission_mode: PermissionMode = Field(
        default="default",
        description="Default permission mode for new bridges, for background runs that "
        "name no mode, and for background resumes. `inherit` is a Clauster "
        "sentinel, not a claude mode: it passes **no** `--permission-mode` flag, so the "
        "session starts in whatever mode it would pick on its own. With no flag passed, a "
        "`permissions.defaultMode: bypassPermissions` in user or managed settings takes "
        "effect, so `inherit` is gated like `bypassPermissions`: a project accepts it only "
        "with `allow_bypass_permissions: true`, and refuses it with a 403 otherwise.",
    )
    verbose: bool = Field(
        default=False,
        description="Pass `--verbose` to spawned standard `claude remote-control` bridges "
        "for detailed connection/session logs — every spawn mode (same-dir/worktree/session). "
        "The pty (flag-form) bridge is never passed --verbose. Off by default.",
    )
    allow_force_restart: bool = Field(
        default=False,
        description="Show a **Force restart** button on standard bridge cards. Force restart "
        "stops the bridge, **archives its cloud environment** (`env_…`), deletes its bridge "
        "pointer, and starts it again with `--no-create-session-in-dir`: a new environment "
        "and no session until you open one. Every session in the old environment ends and "
        "its claude.ai link stops working. Plain Restart, Resume and the pty (Interactive "
        "Session) bridge are unchanged. Off by default.",
    )
    bridge_task_limit: int | None = Field(
        default=None,
        ge=128,
        le=4194304,
        description="Start each bridge in its own systemd user scope with this task limit "
        "(`TasksMax`; threads count). One runaway project then cannot use up the service "
        "limit for the others. For example `30000`, which no heavy workload has confirmed "
        "yet. Off by default. **Caveats:** needs "
        "Linux, systemd and `loginctl enable-linger`; without them bridges start with no "
        "limit and `clauster doctor` warns. A standard bridge shares one limit across its "
        "sessions, and a bridge at its limit can still fail or die. When the limit refuses "
        "forks of a running bridge, its card shows it, and `notifications.notify_on_task_limit` "
        "and the `task-limit` webhook event alert at most once per bridge process in 10 "
        "minutes (both off by default). Scoped bridges leave the "
        "service cgroup, so the unit's resource limits no longer apply to them. Accepts 128 "
        "to 4194304. Applies at the next bridge start. Set it in the config file: the "
        "dashboard config editor cannot change it.",
    )
    session_name_prefix: str | None = Field(
        default=None,
        description="Optional prefix for auto-generated Remote Control session names (maps to "
        "`claude remote-control --remote-control-session-name-prefix`); applies to the standard "
        "multi-session bridge only. Unset → claude's default (the hostname).",
    )
    capacity: int = Field(
        default=32,
        ge=1,
        description="Max concurrent sessions a single standard bridge runs in `same-dir`/"
        "`worktree` spawn mode (≥1); passed to `claude remote-control --capacity`. Ignored for "
        "`session` spawn mode and the pty bridge (both single-session).",
    )
    max_bridges: int | None = Field(
        default=None,
        ge=1,
        description="Best-effort clauster cap on concurrent remote-control bridges "
        "(standard/pty; ≥1) — NOT hosted/bg-agent sessions. EVERY live bridge counts, "
        "including further bridges of the project being started: one project can hold a "
        "standard bridge and several interactive sessions at once, and all of them count. "
        "A bridge spawn over the cap is refused (409); cross-project concurrent spawns may "
        "transiently overshoot by a few. Unset → no limit. Distinct from `capacity` "
        "(per-bridge sessions).",
    )


class ProjectConfig(BaseModel):
    """Per-project config (the `projects:` map). Additive-only; unknown keys ignored.

    `allow_bypass_permissions` is the *hard ceiling* for the bypassPermissions footgun
    gate — see its `description` below (the generated docs' copy) and
    :meth:`ClausterConfig.bypass_denied`, the one place every spawn channel consults it.
    """

    allow_bypass_permissions: bool = Field(
        default=False,
        description="The **hard ceiling** for the bypassPermissions footgun gate. A "
        "project can never be spawned with `--permission-mode bypassPermissions`, or with "
        "the `inherit` mode (no flag, so a `bypassPermissions` default in user or managed "
        "settings would take effect), unless this is set here in `clauster.yml`. The "
        "dashboard's per-session typed-confirm for bypassPermissions is the second layer.",
    )


class ReverseProxyConfig(BaseModel):
    """Trusted-reverse-proxy auth: user header, HMAC-signed secret, and IP allowlist."""

    enabled: bool = Field(default=False, description="Enable trusted-reverse-proxy auth.")
    user_header: str = Field(
        default="Remote-User", description="Header carrying the authenticated user."
    )
    shared_secret_header: str = Field(
        default="X-Proxy-Auth",  # noqa: S105 — HTTP header name, not a secret
        description="Header carrying the HMAC signature.",
    )
    trusted_ips: list[str] = Field(
        default_factory=list,
        description="Peer-IP allowlist for the proxy. Each entry is an IP or CIDR, validated "
        "at load (a malformed entry fails fast rather than silently never matching).",
    )
    shared_secret: str | None = Field(
        default=None, description="HMAC key the proxy signs `X-Proxy-Auth` with."
    )
    hmac_window_seconds: int = Field(
        default=60, ge=0, description="Clock-skew / replay window (≥0)."
    )
    require_hmac: bool = Field(
        default=True,
        description="When true (default, higher assurance), a request from a `trusted_ips` "
        "peer must also carry a valid HMAC in `shared_secret_header` to authenticate. Set "
        "false ONLY behind a forward-auth proxy (Authelia, authentik, Caddy `forward_auth`, "
        "Traefik, oauth2-proxy) that asserts `user_header` but signs no HMAC: clauster then "
        "trusts `user_header` from a trusted peer alone — so the proxy MUST strip that header "
        "from inbound client requests and be the sole route to clauster, since anyone able to "
        "reach a `trusted_ips` peer can forge the user.",
    )

    @field_validator("trusted_ips")
    @classmethod
    def _validate_trusted_ips(cls, v: list[str]) -> list[str]:
        """Reject a malformed IP/CIDR rather than letting ``auth.peer_trusted`` skip it.

        A quiet no-op entry in an auth allowlist is a footgun: ``peer_trusted`` skips an
        unparseable entry at runtime, so the proxy peer it was meant to admit never matches.
        """
        for entry in v:
            ipaddress.ip_network(entry, strict=False)
        return v

    @model_validator(mode="after")
    def _require_secret_or_trusted_ips(self) -> ReverseProxyConfig:
        """Refuse an enabled proxy config that could never authenticate anyone."""
        # `trusted_ips` is the FIRST gate for BOTH modes: every enforcement point
        # checks `peer_trusted(peer_ip, trusted_ips)` before anything else, and that is
        # always False with an empty list — so an empty allowlist makes proxy auth admit no
        # one regardless of mode. HMAC mode additionally needs a `shared_secret` to verify
        # the signature the proxy adds on top of the peer-IP gate.
        if not self.enabled:
            return self
        if not self.trusted_ips:
            raise ValueError(
                "reverse_proxy.enabled is true but trusted_ips is empty — the peer-IP "
                "allowlist is the first gate for both HMAC and header-only modes "
                "(peer_trusted() is always False with an empty list, so proxy auth would "
                "admit no one). Pin the proxy's IP/CIDR in trusted_ips."
            )
        if self.require_hmac and not self.shared_secret:
            raise ValueError(
                "reverse_proxy.require_hmac is true but no shared_secret is set — HMAC mode "
                "needs the key the proxy signs with. Set shared_secret, or set "
                "require_hmac: false for a forward-auth (header-only) proxy."
            )
        return self


class AuthConfig(BaseModel):
    """v0.2 auth foundation. Parsed (and ignored) since v0.1; enforced when enabled."""

    enabled: bool = Field(
        default=False,
        description="**Master auth switch.** Must be `true` for password / "
        "reverse-proxy auth to actually gate requests. The `false` default is safe "
        "only on loopback: a non-loopback bind **refuses to start** without enforced "
        "auth (fail-closed) unless `allow_unauthenticated_network` explicitly opts "
        "out.",
    )
    password_required: bool = Field(
        default=False, description="Require password login. Needs `password_hash`."
    )
    password_hash: str | None = Field(
        default=None, description="argon2id hash from `clauster hash-password`."
    )
    api_token_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of an inbound API bearer token from "
        "`clauster hash-token`. Enables `Authorization: Bearer <token>` auth for "
        "headless/API clients. Only the hash is stored; the raw token is shown once.",
    )
    reverse_proxy: ReverseProxyConfig = Field(
        default_factory=ReverseProxyConfig,
        description="Trusted-reverse-proxy auth settings.",
    )
    trusted_proxies: list[str] = Field(
        default_factory=list,
        description="Proxy peers whose `X-Forwarded-For` header Clauster reads, as IPs or "
        "CIDRs, validated at load. Only when the TCP peer is in this list does Clauster "
        "take the client IP from that header: the right-most entry that is not itself in "
        "this list. The login throttle then locks that client on its own (an IPv6 client by "
        "its /64), and its failures still count toward the global backoff. The server log "
        "shows it as `<client> via <peer>`. It does not depend on `reverse_proxy`, and it "
        "never authenticates anyone: every `reverse_proxy.trusted_ips` check still uses "
        "the TCP peer. Caveat: anything that can connect to Clauster from a listed address "
        "(every local process, if you list `127.0.0.1`) can forge the header. It can then "
        "dodge its own per-client lock (the global backoff still applies), lock out another "
        "client by naming its IP, and put any IP in the log. List "
        "only proxies that are the sole route to Clauster and that append the address they "
        "see.",
    )
    allow_unauthenticated_network: bool = Field(
        default=False,
        description="Explicit opt-out: permit a non-loopback bind **without** enforced "
        "auth (e.g. a trusted LAN). `ops._check_auth` downgrades this to a warning. "
        "When `auth.enabled` is `false`, **anyone who can reach the port has full "
        "operator control of this host** — the dashboard drives a shell; treat it "
        "accordingly. A non-loopback bind auto-allows no `Origin`, so pair this with "
        "`allowed_origins` (the cross-site gate runs even with auth off) or the "
        "dashboard's own writes and live views are rejected.",
    )
    cookie_secure: Literal["auto", "always", "never"] = Field(
        default="auto",
        description="Session-cookie `Secure` flag. `auto` = Secure only over https (or "
        "a trusted proxy's `X-Forwarded-Proto=https`).",
    )
    session_max_age_seconds: int = Field(
        default=604800, ge=1, description="Session lifetime (≥1; default 7 days)."
    )
    allowed_origins: list[str] = Field(
        default_factory=list,
        description="Extra WebSocket / CSRF origins (e.g. the proxy domain). The `Origin` "
        "allowlist is enforced on unsafe methods and WebSocket handshakes **even when "
        "`enabled` is `false`** — it is a cross-site defence, not an authentication "
        "method. A loopback bind auto-allows only `127.0.0.1`/`localhost`/`[::1]` **at "
        "the configured port**, so list your real browser-facing origin here whenever it "
        "differs: a non-loopback bind, a reverse proxy or tunnel, or an SSH port-forward "
        "onto a different local port.",
    )

    @field_validator("trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, v: list[str]) -> list[str]:
        """Reject a malformed IP/CIDR, as for ``reverse_proxy.trusted_ips``.

        ``auth.peer_trusted`` skips an unparseable entry at runtime, so a typo would quietly
        never match and the throttle would keep keying on the proxy's own IP.
        """
        for entry in v:
            ipaddress.ip_network(entry, strict=False)
        return v

    @field_validator("api_token_hash", mode="before")
    @classmethod
    def _blank_token_hash_is_none(cls, v: object) -> object:
        """Treat a blank token hash as unset, and reject one that is not SHA-256 hex."""
        # Neither a blank/whitespace-only hash nor a non-64-char-lowercase-hex one can ever
        # match a presented token (`hash_token` always returns SHA-256 hex) — yet either is
        # truthy enough to satisfy _missing_enforced_auth and PERMIT a non-loopback bind no
        # token can unlock: a locked-out dashboard flying a false "enforced auth" flag.
        # Normalize blank to None (mirroring the empty password_hash) and reject a malformed
        # hash loudly, so the operator fixes the config instead.
        if isinstance(v, str) and not v.strip():
            return None
        if isinstance(v, str) and not re.fullmatch(r"[0-9a-f]{64}", v):
            raise ValueError(
                "api_token_hash must be a 64-character lowercase hex string "
                "(the SHA-256 output from `clauster hash-token`)"
            )
        return v

    @field_validator("password_hash", mode="before")
    @classmethod
    def _blank_password_hash_is_none(cls, v: object) -> object:
        """Treat a blank password hash as unset so only a REAL hash counts.

        Defense-in-depth, not the sole guard: ``auth.verify_password`` already ends in
        ``return bool(stored_hash)``, so an empty hash can never authenticate against the
        source-visible dummy hash its timing guard verifies against (CWE-798). What this
        adds is that ``password_hash`` is genuinely ``None`` rather than falsy-yet-not-None
        for the ``password_hash is None`` unset checks — closing the ``password_hash: ""``
        yaml path and the present-but-empty ``CLAUSTER_AUTH_PASSWORD_HASH`` env-var path at
        load time, mirroring ``_blank_token_hash_is_none``. No hex-format check here: an
        argon2id hash is a structured ``$argon2id$...`` string, not a fixed-width digest.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v


class ApiConfig(BaseModel):
    """The versioned `/api/v1` public API surface (#302)."""

    openapi_enabled: bool = Field(
        default=False,
        description="Serve the OpenAPI docs (`/docs`) and schema (`/openapi.json`). "
        "**Off by default** — the documented HTTP surface isn't exposed until "
        "explicitly opted in. When `true`, both paths still require the same "
        "authentication as any `/api/...` route (a session cookie, reverse-proxy "
        "auth, or a Bearer token) whenever `auth.enabled` is set; an unauthenticated "
        "request gets a `401`, not a login redirect.",
    )


class UiConfig(BaseModel):
    """Web-dashboard kill switch (#806): serve the JSON API without the browser UI.

    ``enabled: false`` 404s the dashboard surface: the ``/`` page, ``/login`` +
    ``/logout``, ``/static/*``, and the internal HTML-fragment / per-session
    interactive routes (`/api/projects/{name}/row`, `/api/widget`, and the
    per-instance ``message`` / ``permissions/{request_id}`` / ``forget`` / ``qr``
    routes) that #302 already classified as "internal/unversioned only". Every
    other route — the rest of the bare ``/api/...`` JSON surface, ``/api/v1/...``,
    ``/healthz``, ``/metrics`` (per its own gate), and the WebSocket streams —
    keeps working exactly as before, behind whatever auth is configured.

    Deliberately **decoupled** from ``api.openapi_enabled`` and every ``auth.*``
    knob: this is an independent axis (web-UI+API, API-only, UI-only, docs
    on/off — any combination), never implied by another setting. Read once when
    the app is built, so a change needs a restart; **not** web-editable (see
    ``config_editor.EXCLUDED_FIELDS``) — a browser toggle that can kill the
    browser surface is a footgun with no way back in from the browser itself.

    With the UI off there is no login page, so session-cookie (and password)
    auth is unreachable — only a Bearer token or a trusted reverse proxy can
    authenticate. If ``auth.enabled`` is on with neither configured, Clauster
    logs a loud startup warning (never refuses to start; see ``app.py``).
    """

    enabled: bool = Field(
        default=True,
        description="Serve the web dashboard (`/`, `/login`, `/logout`, `/static/*`) and "
        "the internal HTML-fragment / per-session interactive routes (`/api/projects/"
        "{name}/row`, `/api/widget`, the per-instance `message`/`permissions`/`forget`/"
        "`qr` routes). Default `true` — zero behavior change. Set `false` to serve only "
        "the JSON API (the rest of `/api/...`, `/api/v1/...`, `/healthz`, `/metrics`, and "
        "the WebSocket streams): the dashboard surface then 404s. Independent of "
        "`api.openapi_enabled` and `auth.*` — turning the API on never implies turning "
        "the UI off, or vice versa. Restart-required.",
    )


def _missing_enforced_auth(host: str, auth: AuthConfig) -> bool:
    """Return True when binding ``host`` would NOT actually enforce authentication.

    The runtime guard gates on ``auth.enabled``, so a non-loopback bind only enforces
    auth when ``auth.enabled`` is set together with a method (``password_required``,
    ``reverse_proxy.enabled``, or an ``api_token_hash``). Loopback never needs auth. The
    explicit ``allow_unauthenticated_network`` opt-out is intentionally left to callers
    (the config validator permits it; ``ops._check_auth`` downgrades it to a warning) so
    both use one shared definition of "enforced auth" without conflating the opt-out.
    """
    if host in _LOOPBACK_HOSTS:
        return False
    method = auth.password_required or auth.reverse_proxy.enabled or bool(auth.api_token_hash)
    return not (auth.enabled and method)


class CloneConfig(BaseModel):
    """Project clone/create guards (spec §11 clone+trust chain).

    Clone URLs are user-supplied and hit the network from the host, so the
    defaults are strict.
    """

    enabled: bool = Field(default=True, description="Allow cloning/creating projects.")
    allowed_schemes: list[str] = Field(
        default_factory=lambda: ["https", "ssh"],
        description="Permitted clone URL schemes.",
    )
    allow_private_hosts: bool = Field(
        default=False,
        description="When false (default), block clone URLs whose host is a private/LAN/"
        "loopback IP (SSRF guard); when true, allow them — prefer `allowed_private_cidrs` for "
        "a targeted opt-in over opening every private range.",
    )
    allowed_private_cidrs: list[str] = Field(
        default_factory=list,
        description="Targeted LAN opt-in. Each entry is validated as a CIDR at load (a "
        "malformed entry fails fast rather than silently never matching).",
    )
    timeout_seconds: int = Field(default=300, ge=1, description="Clone timeout (≥1).")
    max_mb: int = Field(
        default=2048, ge=0, description="Post-clone size cap (≥0; `0` = unlimited)."
    )

    @field_validator("allowed_private_cidrs")
    @classmethod
    def _validate_cidrs(cls, v: list[str]) -> list[str]:
        """Reject a malformed CIDR — a no-op entry in an SSRF allowlist is a footgun."""
        for cidr in v:
            ipaddress.ip_network(cidr, strict=False)
        return v


class ReaperConfig(BaseModel):
    """Ghost-environment reaper (spec §11) dashboard gate.

    The CLI (`clauster reap-environments`) is always available; this gates only
    the *dashboard* surface, which exposes a destructive first-party API in the
    browser. Off by default — opt in explicitly.
    """

    ui_enabled: bool = Field(
        default=False,
        description="Expose the ghost-environment reaper in the **dashboard**. The CLI "
        "(`clauster reap-environments`) is always available; this gates only the "
        "destructive browser surface.",
    )


class ConfigWriteConfig(BaseModel):
    """Trust tier for code-executing config writes (#347/#687) — a fail-closed gate.

    Gates the (future) dashboard surface that writes Claude Code's *own* config
    (MCP servers, hooks, permission rules, skills). Every one of those is code the
    spawned ``claude`` will execute as the clauster runtime user, so a browser that
    can write them is transitively RCE — the gate assumes the browser is the threat.

    Both flags default **off** and are deliberately **not** in the config-editor
    Tier-A allowlist: the code-execution capability is file/CLI-managed only and can
    never be turned on from the browser (mirrors the auth/bind/secret exclusions).
    An absent flag means *off* (fail closed); an unparseable one fails config load
    loudly rather than being coerced. Note pydantic's lax bool parsing accepts ``yes``
    / ``on`` / ``1`` as true, so a sloppy-but-truthy value turns this RCE gate ON.
    """

    enabled: bool = Field(
        default=False,
        description="Master switch for the code-executing config-write capability "
        "(MCP servers / hooks / permission rules / skills). Off by default; the whole "
        "dashboard surface 404s when off. **Not** web-editable — file/CLI-managed only, "
        "exactly like the auth/bind/secret fields, because it is an RCE surface.",
    )
    allow_user_scope: bool = Field(
        default=False,
        description="A **second, independent** opt-in for user-scope writes "
        "(`~/.claude.json` / `~` settings), which affect every project and the live "
        "account — strictly more dangerous than a single project's `.mcp.json`. "
        "Project-scope can run with this off. Off by default; **not** web-editable.",
    )


class LoginShepherdConfig(BaseModel):
    """Dashboard-driven `claude` account login (#839) — a fail-closed gate.

    Gates the browser surface that drives a **live OAuth login** for the runtime
    `claude` account (`claude auth login` / `claude setup-token`) so an operator
    whose runtime account has logged out (or whose token expired) doesn't need SSH
    to fix it. This is security-sensitive: the flow writes the runtime user's own
    Claude Code credentials, so — mirroring `config_write.enabled` — it defaults
    **off** and is not offered anywhere unless explicitly turned on.
    """

    enabled: bool = Field(
        default=False,
        description="Master switch for the dashboard login-shepherd surface (`claude "
        "auth login` / `claude setup-token`, driven from the browser). Off by default; "
        "the whole surface 404s when off, same invisible-surface invariant as "
        "`config_write.enabled` and the reaper UI.",
    )
    allow_setup_token: bool = Field(
        default=False,
        description="A **second, independent** opt-in for the `setup-token` mode "
        "(`claude setup-token`), which mints a long-lived `CLAUDE_CODE_OAUTH_TOKEN` the "
        "operator copies out of the browser — a durable credential, strictly more "
        "dangerous than the ordinary `login` mode's short-lived OAuth handshake. Requires "
        "`login_shepherd.enabled` too; with this off, only the `login` mode is offered "
        "(a `setup-token` request 404s, the same invisible-surface shape as the whole "
        "disabled surface). Off by default; **not** web-editable.",
    )


class McpConfig(BaseModel):
    """Capability gate for the ``clauster mcp`` stdio server (#527/#950/#1010).

    The stdio MCP surface is **local-privileged and unauthenticated by design** —
    reachable only by a process the operator already launched on the host, so it
    carries no token auth. Its read tools (``list_sessions`` / ``session_status``)
    are always exposed; the write tools (``spawn_session`` / ``stop_session`` /
    ``resume_session``, added in #950) mutate bridge state and are gated behind this
    switch.

    ``allow_writes`` defaults **off** — the surface is read-only until the operator
    opts in — so attaching the server to an agent cannot start, stop, or resume a
    bridge unless writes are explicitly enabled. An absent flag means *off* (fail
    closed); an unparseable one fails config load loudly rather than being coerced —
    though pydantic's lax bool parsing does accept ``yes`` / ``on`` / ``1`` as true.
    **Not** in the config-editor Tier-A allowlist: a privileged-
    capability switch is file/CLI-managed only, never web-editable (mirrors the
    auth / config_write / login_shepherd exclusions).
    """

    allow_writes: bool = Field(
        default=False,
        description="Expose the `clauster mcp` **write** tools (`spawn_session` / "
        "`stop_session` / `resume_session`) that start, stop, and resume bridges. Off "
        "by default: the stdio MCP surface is read-only (`list_sessions` / "
        "`session_status` only) until you opt in. The surface is local-privileged and "
        "unauthenticated, so turning this on lets any agent the server is attached to "
        "drive the bridge lifecycle. **Not** web-editable — file/CLI-managed only, like "
        "the auth / config_write / login_shepherd gates.",
    )


class LogsConfig(BaseModel):
    """Bridge-log rotation sizing, retention caps, and stream-hygiene toggles.

    The three ``retention_*`` caps prune whole bridge-log sets on each spawn — distinct
    from ``bridge_log_max_size_mb`` / ``keep_rotated``, which size the rotation of a
    single live log (``bridge_launch.rotate_debug_log``), and from
    ``stderr_log_max_size_mb``, which caps a standard bridge's ``.stderr.log``
    (``bridge_launch.trim_capture_log``). ``redact_session_url`` and
    ``strip_ansi_in_stream`` govern what reaches the WebSocket (and, for the former, the
    on-disk log too).
    """

    bridge_log_max_size_mb: int = Field(
        default=10,
        ge=1,
        description="Rotation size of a running bridge's debug log, in MB (≥1). When the "
        "log `<stem>.log` passes it, Clauster copies it to `<stem>.1.log` and cuts the live "
        "log back to its first 256 KiB of lines (the startup lines that name the session) "
        "plus a note. Checked on each poll, so the log can pass the size by one poll interval "
        "of output. A line the bridge writes during the copy can be lost. With "
        "`redact_session_url: true` the private `.raw.log` is rotated, so the copies are "
        "verbatim `0600` `<stem>.raw.<n>.log` files.",
    )
    keep_rotated: int = Field(
        default=5,
        ge=0,
        description="Number of rotated copies of a bridge debug log to keep (≥0). Copy "
        "`.1.log` is the newest. A rotation deletes copies above this number. `0` keeps "
        "no copies: a rotation only cuts the live log.",
    )
    stderr_log_max_size_mb: int = Field(
        default=1,
        ge=1,
        description="Size cap of a running standard bridge's `.stderr.log` (its stdout and "
        "stderr), in MB (≥1). The bridge status screen redraws on stdout all the time, so "
        "on each poll Clauster cuts a larger file back to its first 64 KiB of lines and "
        "adds a note. Applies only to a file that starts with the Clauster header line. "
        "When Direct Sessions run on the stream keeper, it is also the size of the output "
        "that each stream keeper keeps for its agent, in two log segments.",
    )
    redact_session_url: bool = Field(
        default=False,
        description="`false` = hybrid: the bridge debug log is verbatim on disk, "
        "redacted only over the WebSocket. `true` also redacts the on-disk bridge "
        "debug log — the bridge writes a private `0600` raw copy (which Clauster still "
        "parses for readiness + the deep link) and the public log becomes a redacted "
        "mirror of it. Scope is the bridge log only: the pty keeper sidecar and "
        "`state.json` still record session/environment ids as operational state, "
        "protected by `state_dir` permissions.",
    )
    strip_ansi_in_stream: bool = Field(
        default=True,
        description="Strip ANSI escape sequences from the streamed log. Turning this off "
        "keeps a line's colour only when that line is provably as redacted with the "
        "escapes as without them; otherwise the stripped form is streamed instead, so "
        "colour is never kept at the cost of a leak.",
    )
    retention_max_age_days: int = Field(
        default=30,
        ge=0,
        description="Delete a spawn's bridge-log set once its newest file is older than "
        "this many days (`0` = keep forever). Bounds unbounded disk growth and at-rest "
        "retention of session logs (which by default include the session URL). Pruned on "
        "each spawn. All three `retention_*` limits skip the files that the `claude` CLI "
        "writes in the logs folder: the `bridge-transcript-<id>.jsonl` session transcripts, "
        "the debug logs of the bridge's session processes (`<stem>-<session id>.log`, or "
        "`<stem>.raw-<session id>.log` with redaction on), their copies, and the `latest` "
        "link. Clauster never deletes them, so you manage them yourself (see the operations "
        "guide). The same age applies to the agent folders of Direct Sessions under "
        "`<state_dir>/stream-keeper/` (Linux and macOS). These folders hold the unredacted "
        "output of the agent. While Direct Sessions run on the stream keeper, Clauster "
        "removes a folder that nothing wrote to for this many days, at startup and then "
        "every hour, once the agent and its keeper both no longer run. It keeps the folder "
        "of every session that is still in the dashboard list, so a folder goes only after "
        "you forget or resume its session. It also keeps the folder of an agent or keeper "
        "that it cannot prove ended, and of an agent whose state it cannot read. With Direct "
        "Sessions off, or on claustrum, or when the startup restore of Direct Sessions "
        "fails, the folders stay.",
    )
    retention_max_files: int = Field(
        default=0,
        ge=0,
        description="Keep at most this many of the most recent bridge-log sets, deleting "
        "the oldest beyond it (`0` = unlimited). A 'set' is one spawn's `.log` + its "
        "`.raw.log` / `.stderr.log` / `.keeper.json` siblings and its rotated copies. Every "
        "other file in the logs folder counts as a set of its own, except the files that the "
        "`claude` CLI writes there: they never count and are never deleted.",
    )
    retention_max_total_mb: int = Field(
        default=0,
        ge=0,
        description="Cap the total size of the bridge-logs directory in MB, deleting the "
        "oldest sets until under the cap (`0` = unlimited). The files that the `claude` CLI "
        "writes there do not count toward the cap and are never deleted.",
    )


class UsageConfig(BaseModel):
    """Per-project cost/token badge on the dashboard.

    ``mode`` selects what the badge shows:

    - ``"cost"``  — an approximate cost (token totals × a hand-maintained USD price
      table; see ``usage.py``), multiplied by ``fx_rate`` and prefixed with
      ``currency_symbol``.
    - ``"tokens"`` — the total token count only (no cost/currency at all).
    - ``"off"``   — hide the badge entirely; the dashboard also skips the
      ``/api/projects/{name}/usage`` fetch.

    The price table is **USD**. ``fx_rate`` is a *static, user-supplied* multiplier
    applied to the USD figure before display — there is no live FX lookup, so leave
    it ``1.0`` for USD and set it explicitly for any other currency. ``currency`` is
    the code shown in the tooltip; ``currency_symbol`` is what ``cost`` mode renders
    (defaults to ``$`` when unset and ``currency`` is ``USD``, otherwise the code).
    A non-USD ``currency`` left at ``fx_rate: 1.0`` is almost certainly a mistake — it
    stamps a foreign symbol on a dollar amount — so it is logged at load, but only in
    ``cost`` mode (the other modes render no cost figure to mislabel).

    ``token_total_includes_cache`` controls whether cache (creation + read) tokens
    count toward the displayed token total; they usually dominate, so set it false
    for a leaner "conversation size" figure. The per-category breakdown is always in
    the tooltip.

    ``show_cost`` is a **deprecated** back-compat alias. ``usage.mode`` is authoritative;
    ``show_cost: false`` is honored (mapped to ``mode: "off"``) only when ``mode`` is not
    set explicitly — if both are given, ``mode`` wins.
    """

    mode: Literal["cost", "tokens", "off"] = Field(
        default="cost",
        description="What the badge shows. `cost` = approximate cost (USD price table × "
        "`fx_rate`, prefixed with `currency_symbol`); `tokens` = total token count only; "
        "`off` = hide the badge and skip the `/api/projects/{name}/usage` fetch. "
        "(`mode: off` may be written unquoted — YAML's boolean `off` is coerced back.)",
    )
    currency: str = Field(
        default="USD",
        description="Currency code shown in the tooltip (normalized to upper-case).",
    )
    currency_symbol: str | None = Field(
        default=None,
        description="Symbol rendered in `cost` mode. Defaults to `$` when `currency` is "
        "`USD`, otherwise the currency code.",
    )
    fx_rate: float = Field(
        default=1.0,
        gt=0,
        description="**Static, user-supplied** multiplier applied to the USD cost before "
        "display (>0; no live FX lookup). Leave `1.0` for USD; a non-USD `currency` left "
        "at `1.0` logs a warning (it would label a USD figure with a foreign symbol).",
    )
    token_total_includes_cache: bool = Field(
        default=True,
        description="Whether cache (creation + read) tokens count toward the displayed "
        "token total; they usually dominate, so set `false` for a leaner figure. The "
        "per-category breakdown is always in the tooltip.",
    )
    show_cost: bool = Field(
        default=True,
        description="**Deprecated** back-compat alias. `usage.mode` is authoritative; "
        "`show_cost: false` maps to `mode: off` only when `mode` is unset "
        "(mode wins if both are set).",
    )

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, v: object) -> object:
        """Strip and upper-case the currency code so ``usd`` compares equal to ``USD``.

        Otherwise a lowercase code spuriously trips the no-FX warning and the symbol
        fallback, both of which compare against the literal ``"USD"``.
        """
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("currency_symbol", mode="before")
    @classmethod
    def _blank_symbol_to_none(cls, v: object) -> object:
        """Treat a blank currency symbol as unset so ``effective_symbol`` falls back.

        An empty / whitespace-only symbol would otherwise render a blank badge.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("mode", mode="before")
    @classmethod
    def _coerce_yaml_off(cls, v: object) -> object:
        """Map the boolean YAML 1.1 turns an unquoted ``off`` into back to the string."""
        # YAML 1.1 parses an unquoted ``off`` as the boolean False (like yes/no/on/off),
        # so ``usage: {mode: off}`` would otherwise fail the Literal. Map it back to the
        # string so the config works without quoting. (``on``/True isn't a valid mode.)
        return "off" if v is False else v

    @model_validator(mode="after")
    def _resolve_mode_and_warn(self) -> UsageConfig:
        """Fold the deprecated ``show_cost`` into ``mode``, warning when ``mode`` wins."""
        # Mirrors the launch_mode/resume_mode alias precedence.
        if not self.show_cost:
            if "mode" in self.model_fields_set:
                if self.mode != "off":
                    _log.warning(
                        "usage.show_cost=false is ignored because usage.mode=%r is set "
                        "explicitly (mode wins); show_cost is deprecated — remove it and "
                        "set usage.mode='off' to hide the badge.",
                        self.mode,
                    )
            else:
                _log.warning(
                    "usage.show_cost=false is deprecated; mapping it to usage.mode='off'. "
                    "Set usage.mode='off' instead.",
                )
                # Reuse the reconcile registry's transform so the false->off mapping is
                # defined in exactly one place (clauster.reconcile.show_cost_to_mode).
                self.mode = show_cost_to_mode(self.show_cost)  # type: ignore[assignment]
        # A foreign currency with no FX rate paints a foreign symbol on a USD figure.
        if self.mode == "cost" and self.currency != "USD" and self.fx_rate == 1.0:
            _log.warning(
                "usage.currency=%r but usage.fx_rate=1.0 — the cost badge will show a "
                "USD amount labelled %r; set usage.fx_rate to convert from USD.",
                self.currency,
                self.currency,
            )
        return self

    @property
    def effective_symbol(self) -> str:
        """The symbol the ``cost`` badge renders (explicit, or ``$``/code fallback)."""
        if self.currency_symbol is not None:
            return self.currency_symbol
        return "$" if self.currency == "USD" else f"{self.currency} "


class MetricsConfig(BaseModel):
    """Live per-bridge resource metrics (CPU / memory / disk) on the dashboard card.

    A point-in-time sample of the bridge's process tree (see ``metrics.py``), shown
    only while a bridge runs. ``enabled`` hides the line **and** skips both the
    ``/api/projects/{name}/metrics`` fetch and the server-side sample.
    ``normalize_cpu`` divides the summed CPU% by the host core count (0–100% of the
    machine) instead of the raw across-cores figure (which can exceed 100%).
    ``show_disk`` toggles the disk read/write rate portion. ``sample_interval_seconds``
    is the two-snapshot window — longer is steadier but each fetch blocks a worker
    thread for that long. ``poll_seconds`` is the dashboard's metrics refresh cadence
    (decoupled from the status poll).
    """

    enabled: bool = Field(
        default=True,
        description="Show the per-session resource metrics line — live CPU, memory, and disk "
        "I/O for each running bridge, each row reporting its own bridge, plus CPU and memory "
        "for each live session listed under a standard bridge when the session's process "
        "is found inside that bridge's process tree. When `false`, the "
        "line is hidden and Clauster skips the work behind it entirely: no `/api/metrics` "
        "polling from the browser and no server-side resource sampling.",
    )
    normalize_cpu: bool = Field(
        default=False,
        description="Divide summed CPU% by the host core count (0–100% of the machine) "
        "instead of the raw across-cores figure (which can exceed 100%).",
    )
    show_disk: bool = Field(default=True, description="Toggle the disk read/write rate portion.")
    sample_interval_seconds: float = Field(
        default=0.15,
        gt=0,
        le=2.0,
        description="Two-snapshot sampling window (>0, ≤2.0). Longer is steadier but "
        "each fetch blocks a worker thread for that long.",
    )
    poll_seconds: float = Field(
        default=4.0,
        ge=1.0,
        description="Dashboard metrics refresh cadence (≥1.0), decoupled from the status poll.",
    )


class ObservabilityConfig(BaseModel):
    """Read-only observability surfaces (a Prometheus ``/metrics`` exposition).

    ``prometheus_enabled`` gates a text-format ``/metrics`` endpoint that exposes
    point-in-time gauges from live runner state (build info, bridge counts by status,
    project count, per-project cpu/rss summed across that project's live bridges, a
    crash counter, hosted/claustrum gauges). Off by default — opt in explicitly. When
    off, ``/metrics`` returns 404.

    The endpoint stays **behind** the auth guard UNLESS ``metrics_token_hash`` is set:
    a request carrying a valid scrape token is then admitted to ``/metrics`` alone with
    no session, since Prometheus cannot log in.
    """

    prometheus_enabled: bool = Field(
        default=False,
        description="Gate a text-format `/metrics` endpoint (build info, bridge counts "
        "by status, project count, per-project cpu/rss summed across that project's live "
        "bridges, crash counter, hosted/claustrum gauges). Off by default; when off, "
        "`/metrics` returns 404. The endpoint stays "
        "**behind** the auth guard unless `metrics_token_hash` is set.",
    )
    metrics_token_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of an optional bearer token that lets a scraper (e.g. "
        "Prometheus) reach `/metrics` without a browser session — the scraper presents "
        "the raw token as `Authorization: Bearer <token>`. When set, a valid token OR a "
        "normal session grants access; when unset, `/metrics` stays behind the auth "
        "guard. Only the hash is stored (parity with `auth.api_token_hash`); the raw "
        "token is shown once by `clauster hash-metrics-token`. Supply via "
        "`CLAUSTER_OBSERVABILITY_METRICS_TOKEN_HASH_FILE` to keep it out of the config "
        "file.",
    )

    @field_validator("metrics_token_hash", mode="before")
    @classmethod
    def _blank_metrics_hash_is_none(cls, v: object) -> object:
        """Treat a blank metrics hash as unset, and reject one that is not SHA-256 hex."""
        # Mirrors auth.api_token_hash's validator: blank -> None, and a value that is not
        # 64-char lowercase hex is rejected loudly (``hash_token`` always returns SHA-256
        # hex) rather than shipping a /metrics token nothing can present successfully.
        if isinstance(v, str) and not v.strip():
            return None
        if isinstance(v, str) and not re.fullmatch(r"[0-9a-f]{64}", v):
            raise ValueError(
                "metrics_token_hash must be a 64-character lowercase hex string "
                "(the SHA-256 output from `clauster hash-metrics-token`)"
            )
        return v


# The notification event taxonomy (#541). Each maps to a ``notify_on_*`` toggle on
# :class:`NotificationsConfig`. ``crash`` is the original event and stays default-ON
# (no behaviour regression); every other event is default-OFF, so an existing config
# keeps firing only crash alerts until the operator opts each new event in. Order is
# the documented taxonomy, not significant.
_NOTIFY_EVENTS: dict[str, str] = {
    "crash": "notify_on_crash",
    "ready": "notify_on_ready",
    "stop": "notify_on_stop",
    "permission-needed": "notify_on_permission",
    "session-ended": "notify_on_session_end",
    "reconnect-failed": "notify_on_reconnect_failed",
    "task-limit": "notify_on_task_limit",
}


class NotificationsConfig(BaseModel):
    """Lifecycle notifications, over an outbound (Apprise) channel and/or the browser.

    Two independent channels, each with its own switch:

    * **Outbound** (``enabled`` + ``urls``) — sent via Apprise (the optional
      ``notify`` extra; ``pip install 'clauster[notify]'``). If enabled but Apprise
      isn't installed, Clauster logs a warning at startup and sends nothing
      (fail-closed — a notify failure never affects the bridge lifecycle). Sends are
      best-effort and run off the event loop.
    * **Browser** (``browser_enabled``) — Web Notifications shown by the dashboard
      via the JS ``Notification`` API; needs no extra and no URL, but the browser
      grants it only after the user accepts the permission prompt.

    Both channels read the per-event ``notify_on_*`` toggles, but the browser channel
    observes only ``crash`` / ``ready`` / ``stop`` — the three statuses the dashboard
    poll can see. ``permission-needed``, ``session-ended``, ``reconnect-failed`` and
    ``task-limit`` are outbound-only and have no browser effect. ``crash`` defaults ON
    (the historical behaviour); every other event defaults OFF, so an upgrade never starts
    emitting a new "come look" signal without an explicit opt-in.
    """

    enabled: bool = Field(
        default=False, description="Master switch for the outbound (Apprise) channel."
    )
    urls: list[str] = Field(
        default_factory=list,
        description="Apprise notification URLs (e.g. `slack://`, `discord://`, "
        "`tgram://`). Requires the `notify` extra. A non-loopback secret in a URL is "
        "the operator's responsibility to keep out of shared configs.",
    )
    browser_enabled: bool = Field(
        default=False,
        description="Master switch for the browser (Web Notifications) channel — the "
        "dashboard shows a desktop notification once the browser grants permission.",
    )
    notify_on_crash: bool = Field(
        default=True,
        description="Notify when a bridge exits unexpectedly (CRASHED — i.e. not via "
        "the Stop button).",
    )
    notify_on_ready: bool = Field(
        default=False,
        description="Notify when a bridge finishes starting and becomes ready (RUNNING).",
    )
    notify_on_stop: bool = Field(
        default=False,
        description="Notify when a bridge is stopped normally (via the Stop button).",
    )
    notify_on_permission: bool = Field(
        default=False,
        description="Notify when a hosted session parks a tool-permission prompt — the "
        "'come look' signal.",
    )
    notify_on_session_end: bool = Field(
        default=False,
        description="Notify when a session ends (a single-shot session bridge exits "
        "after its session completes).",
    )
    notify_on_reconnect_failed: bool = Field(
        default=False,
        description="Notify when a resume/reconnect attempt fails to bring a bridge back up.",
    )
    notify_on_task_limit: bool = Field(
        default=False,
        description="Notify when the task limit of a running bridge refuses a new process or "
        "thread (`instance_defaults.bridge_task_limit`). At most one notification per bridge "
        "process in 10 minutes. Outbound only.",
    )

    def event_enabled(self, event: str) -> bool:
        """Whether ``event`` should fire a notification (looks up its ``notify_on_*`` toggle).

        ``event`` is a key of :data:`_NOTIFY_EVENTS`; an unknown key returns False so a
        typo never silently emits.
        """
        attr = _NOTIFY_EVENTS.get(event)
        return bool(getattr(self, attr)) if attr is not None else False


# The four original bridge-lifecycle events (#371). An absent key for one of these
# defaults to ENABLED — the historical contract, preserved so an existing config that
# only lists a subset keeps emitting the rest.
_WEBHOOK_DEFAULT_ON_EVENTS = frozenset({"spawn", "ready", "stop", "crash"})

# Lifecycle events added beyond the original bridge four (#432). These default to
# DISABLED when absent: they can carry a "come look" signal (a parked permission
# prompt) or fire from a subsystem the operator didn't opt into, so a config that
# turns webhooks on must explicitly request each one rather than have it appear
# silently on upgrade. Order is the documented event taxonomy, not significant.
_WEBHOOK_DEFAULT_OFF_EVENTS = frozenset(
    {"bg-settled", "permission-needed", "clone-done", "task-limit"}
)

# Every accepted ``events`` key. A key outside this set is a typo and fails load.
_WEBHOOK_KNOWN_EVENTS = _WEBHOOK_DEFAULT_ON_EVENTS | _WEBHOOK_DEFAULT_OFF_EVENTS


class WebhooksConfig(BaseModel):
    """Outbound HTTP webhooks on Clauster lifecycle transitions (the first extension seam).

    Off by default. When enabled, each configured URL receives a JSON ``POST`` on a
    lifecycle event. The original four are bridge events (``spawn`` / ``ready`` /
    ``stop`` / ``crash``); #432 adds ``bg-settled`` (a ``claude --bg`` background job
    settled), ``permission-needed`` (a hosted session parked a tool-permission prompt
    — the "come look" signal), and ``clone-done`` (a project clone finished). TASK-589
    adds ``task-limit`` (the task limit of a running bridge refused forks). **Fail-
    open:** a slow or failing webhook is bounded by ``timeout_seconds`` and its error
    is logged and swallowed — it never blocks or breaks a lifecycle transition. URLs
    come only from this config (an operator-trusted source), not from runtime/user
    input.

    Default policy differs by event age: the **original four default to enabled** when
    their key is absent (the historical contract); the **#432 events and ``task-limit``
    default to disabled** when absent (an operator must opt in to each, so a sensitive "come look"
    signal never starts egressing on upgrade alone).

    Scope: bridge events fire for bridges Clauster spawns and manages. A bridge
    **adopted** from an external session, or **reattached** on a Clauster restart, does
    not emit ``spawn``/``ready`` (it was not spawned here) — so ``ready`` is not a
    guarantee of "every bridge that is RUNNING", just "every bridge Clauster brought to
    RUNNING".

    ``block_private_targets`` (default off) is an opt-in SSRF guard that drops webhook
    URLs whose host is a loopback/link-local/private IP literal — or a DNS name that
    resolves to one; see its field description.
    """

    enabled: bool = Field(default=False, description="Master switch for outbound webhooks.")
    urls: list[str] = Field(
        default_factory=list,
        description="HTTP(S) endpoint URLs that receive a JSON POST per lifecycle event. "
        "Only `http`/`https` schemes are accepted; others are rejected at startup. A "
        "secret embedded in a URL is the operator's responsibility to keep out of shared "
        "configs.",
    )
    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="Per-request POST timeout in seconds (>0). A slow endpoint can't stall "
        "a lifecycle transition beyond this.",
    )
    events: dict[str, bool] = Field(
        default_factory=lambda: {"spawn": True, "ready": True, "stop": True, "crash": True},
        description="Which lifecycle events to emit. Bridge keys `spawn`/`ready`/`stop`/"
        "`crash` default to enabled when absent; the #432 keys `bg-settled`/"
        "`permission-needed`/`clone-done` and `task-limit` default to DISABLED when absent "
        "(opt in explicitly).",
    )
    block_private_targets: bool = Field(
        default=False,
        description="Opt-in SSRF guard. When True, skip any webhook URL whose host is — or "
        "resolves to — an internal/non-routable IP: loopback, link-local (incl. the "
        "169.254.169.254 metadata IP), RFC1918 private, unspecified (0.0.0.0/::), reserved, "
        "multicast, IPv6 ULA (fc00::/7), and CGNAT (100.64/10) — including the non-canonical "
        "IPv4 encodings the resolver still honors (decimal-int, hex, short 127.1). A DNS "
        "hostname is resolved best-effort at filter time so a name pointing straight at a "
        "private IP can't bypass the guard; a rebinding domain that re-resolves at dial time "
        "is an acknowledged TOCTOU residual (same class as the clone-URL guard). Exotic IPv6 "
        "embeddings (NAT64, IPv4-compatible) are not normalized. Default False preserves the "
        "LAN-receiver use case.",
    )

    @field_validator("events")
    @classmethod
    def _known_event_keys(cls, value: dict[str, bool]) -> dict[str, bool]:
        """Reject an unknown event key so a typo (e.g. `spwan`) fails loudly, not silently."""
        unknown = set(value) - _WEBHOOK_KNOWN_EVENTS
        if unknown:
            raise ValueError(
                f"webhooks.events has unsupported key(s) {sorted(unknown)}; "
                f"allowed: {sorted(_WEBHOOK_KNOWN_EVENTS)}"
            )
        return value

    def event_enabled(self, event: str) -> bool:
        """Whether ``event`` should emit, applying the per-event absent-key default.

        An explicit key in ``events`` always wins. When absent, an original bridge
        event defaults to enabled and a #432 event defaults to disabled — so a new
        "come look" signal never starts egressing without an explicit opt-in.
        """
        if event in self.events:
            return self.events[event]
        return event in _WEBHOOK_DEFAULT_ON_EVENTS


#: The values of ``hosted.transport`` (TASK-611.4). They are the transport kinds that
#: :mod:`clauster.hosted_transport` records on each hosted row.
HostedTransportName = Literal["claustrum", "stream-keeper"]


def _stream_keeper_supported() -> bool:
    """Whether a stream keeper can run on this host (:func:`clauster.stream_keeper.is_supported`).

    Read at call time, so a test that patches ``is_supported`` sees the same answer here.
    """
    from . import stream_keeper  # local: stream_keeper's imports reach back into config

    return stream_keeper.is_supported()


def _join_and(items: list[str]) -> str:
    """Join ``items`` as English prose: ``a``, ``a and b``, ``a, b and c``."""
    if len(items) < 3:
        return " and ".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


class HostedConfig(BaseModel):
    """The hosted (Direct Session) channel: its on/off switch and its transport.

    ``enabled`` turns the channel on (TASK-611.5). Unset, the deprecated
    ``claustrum.enabled`` decides, so a configuration from before the switch keeps its
    state. ``transport`` picks what runs the agents (TASK-611.4). Unset, it is
    ``stream-keeper`` on Linux and macOS and ``claustrum`` on Windows, where no stream
    keeper runs. Selecting a transport never turns the channel on. Only one transport is in
    use at a time: a session that ran under the other one is shown as an error row that is
    not reattached. :class:`ClausterConfig` resolves both (``hosted_enabled``,
    ``hosted_transport``).
    """

    enabled: bool | None = Field(
        default=None,
        description="Turns Direct Sessions (the hosted channel) on or off. Off by "
        "default. If this key is not set, Clauster reads the deprecated "
        "`claustrum.enabled` instead, so a configuration that turned Direct Sessions on "
        "with `claustrum.enabled: true` keeps them on. When this key is set, Clauster "
        "ignores `claustrum.enabled`. Selecting a transport with `hosted.transport` does "
        "not turn Direct Sessions on. Restart Clauster for a change to take effect.",
    )
    transport: HostedTransportName | None = Field(
        default=None,
        description="The transport that runs hosted (Direct Session) agents. If this key "
        "is not set, Clauster uses `stream-keeper` on Linux and macOS and `claustrum` on "
        "Windows. `stream-keeper` runs each agent under a Clauster stream keeper, a "
        "detached helper process that holds the agent's pipes and keeps its output in "
        "files under `<state_dir>/stream-keeper/`. It needs no claustrum binary and reads "
        "no `claustrum` key except `claustrum.enabled`, which turns Direct Sessions on "
        "while `hosted.enabled` is not set. It needs Linux or macOS: on Windows, hosted "
        "sessions are refused and `clauster doctor` reports a failure. `claustrum` uses "
        "the claustrum daemon. It is deprecated, and Clauster 2.0 removes it. Clauster "
        "uses one transport at a time. After a change, a session still running under the "
        "other transport shows as an error and is not reattached, stopped or forgotten. "
        "To end its agent, select that transport again. If Direct Sessions are off "
        "(`hosted.enabled`), Clauster shows no hosted sessions, and a stream keeper agent "
        "runs on until you turn them on again. "
        "Restart Clauster for a change to take effect.",
    )


class ClaustrumConfig(BaseModel):
    """Settings for the optional claustrum hosted live-view channel (CL-2).

    Off by default. When enabled, Clauster connect-or-spawns a single
    ``claustrum`` daemon per deployment (the maintainer's Go ``claude-ssh``
    reimpl) and surfaces its health in ``/healthz``. The daemon self-daemonizes
    (it survives Clauster restarts; Clauster reconnects + reattaches), so it is
    deliberately not a systemd unit in v1. Fail-closed: an unreachable daemon or
    rejected auth surfaces in health and never affects the bridge lifecycle.
    """

    enabled: bool = Field(
        default=False,
        description="Deprecated: use `hosted.enabled`. Turns Direct Sessions on, but only "
        "when `hosted.enabled` is not set. With `claustrum` as the selected "
        "`hosted.transport`, Clauster then connect-or-spawns the daemon at startup.",
    )
    binary: str = Field(
        default="claustrum",
        description="The `claustrum` binary name or path (resolved to an absolute "
        "path before spawning).",
    )
    socket_path: str | None = Field(
        default=None,
        description="Path to the daemon's AF_UNIX socket. Defaults to "
        "`<state_dir>/claustrum/daemon.sock`.",
    )
    spawn_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="How long (>0) to wait for a freshly spawned daemon to detach "
        "and accept its first connection before giving up.",
    )
    keep_children: bool = Field(
        default=True,
        description="Spawn the daemon with -keep-children so a daemon restart/upgrade "
        "leaves hosted sessions running (Clauster reattaches or offers recovery on "
        "reconnect). Set false for clean-slate-on-restart. POSIX-only (the daemon "
        "ignores it with a warning on Windows).",
    )
    request_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Per-request timeout (>0) for RPCs on the daemon connection.",
    )


def resolve_cert_path(field: str, raw: str) -> Path:
    """Resolve a TLS material path to a readable absolute file, or fail closed.

    Expands ``~`` and canonicalises to an absolute path (``..`` and symlinks collapsed,
    so the value that reaches uvicorn is the one shown in any error), then confirms the
    target is a regular file the process can read. There is no containment check — any
    readable file on the host is accepted, wherever it sits. Every failure raises
    ``ValueError`` — a missing cert/key must abort startup, never fall back to plain
    HTTP. The path is echoed in the message (a filesystem path, not the key material),
    the bytes never.
    """
    expanded = Path(raw).expanduser()
    # resolve() collapses `..`/symlinks to a single canonical absolute path; strict
    # would raise its own FileNotFoundError, but we want our explicit message + the
    # readable-file checks below, so resolve non-strict then validate.
    resolved = expanded.resolve()
    if not resolved.exists():
        raise ValueError(f"tls.{field} does not exist: {resolved}")
    if not resolved.is_file():
        raise ValueError(f"tls.{field} is not a regular file: {resolved}")
    if not os.access(resolved, os.R_OK):
        raise ValueError(f"tls.{field} is not readable: {resolved}")
    return resolved


class TlsConfig(BaseModel):
    """Native HTTPS termination: serve TLS directly from a cert + key pair.

    Off when absent. When set, uvicorn is handed ``ssl_certfile`` / ``ssl_keyfile``
    and terminates TLS itself — an alternative to an external reverse proxy or
    ``tailscale serve`` for operators who want neither.

    Two operating modes, selected by ``provision``:

    ``provision = off`` (default)
        Supply an already-provisioned cert + key via ``cert_file`` / ``key_file``.
        Both paths are validated at config-load (existence + readable + absolute,
        traversal collapsed) and re-checked at server start; a missing/unreadable
        file aborts startup rather than silently serving plain HTTP.

    ``provision = self-signed``
        Clauster generates a self-signed RSA-2048 cert+key pair under
        ``state_dir/tls/`` at startup (``cryptography`` package required).
        The cert is regenerated automatically when it is near-expiry or the
        SAN set changes. ``hostnames`` must list at least one name or IP.
        ``cert_file`` / ``key_file`` must be absent — they are written by the
        provisioner and passed to uvicorn directly.

    ACME / Let's Encrypt provisioning is not planned yet.
    """

    provision: Literal["off", "self-signed"] = Field(
        default="off",
        description="TLS provisioning mode. `off` (default) = supply `cert_file` + "
        "`key_file` pointing at an already-provisioned cert + key. `self-signed` = "
        "Clauster generates a self-signed cert+key under `state_dir/tls/` at startup "
        "(requires the `cryptography` package; regenerates on expiry or SAN change). "
        "ACME / Let's Encrypt is not planned yet.",
    )
    hostnames: list[str] = Field(
        default_factory=list,
        description="Hostnames and/or IP addresses to include as Subject Alternative "
        "Names in the generated certificate. The first entry becomes the Common Name. "
        "Required when `provision = self-signed`; ignored otherwise.",
    )
    cert_file: str | None = Field(
        default=None,
        description="Path to the PEM certificate (chain) file. `~` is expanded and "
        "the path is resolved to an absolute file at load — it must exist and be "
        "readable. Required when `provision = off`; must be absent when "
        "`provision = self-signed` (the cert is written by the provisioner).",
    )
    key_file: str | None = Field(
        default=None,
        description="Path to the PEM private-key file. `~` is expanded and the path "
        "is resolved to an absolute file at load — it must exist and be readable. "
        "Required when `provision = off`; must be absent when "
        "`provision = self-signed` (the key is written by the provisioner).",
    )

    @model_validator(mode="after")
    def _validate_material(self) -> TlsConfig:
        """Validate the TLS material for the chosen provision mode, resolving paths at load."""
        # Store the resolved paths back so the server hands uvicorn canonical absolutes
        # and a second defense-in-depth check at start-up sees the same values.
        if self.provision == "self-signed":
            if self.cert_file is not None or self.key_file is not None:
                raise ValueError(
                    "tls.cert_file / tls.key_file must not be set when "
                    "tls.provision = self-signed — the provisioner writes them under "
                    "state_dir/tls/; remove them from your config."
                )
            # Strip each entry and reject blank/whitespace-only ones: a "  " entry would
            # otherwise survive into a bogus (blank) DNSName SAN. Malformed-but-nonempty
            # entries are allowed through as DNS names (documented) — only truly empty
            # SANs are rejected here. Zero-padded IPv4 like "192.168.001.010" is NOT a
            # valid IP per ipaddress and becomes a DNS SAN (documented behaviour).
            stripped = [h.strip() for h in self.hostnames]
            if any(not h for h in stripped):
                raise ValueError(
                    "tls.hostnames contains a blank / whitespace-only entry; every "
                    "hostname or IP address must be non-empty."
                )
            self.hostnames = stripped
            if not self.hostnames:
                raise ValueError(
                    "tls.hostnames must list at least one hostname or IP address "
                    "when tls.provision = self-signed."
                )
        else:
            # provision = off: both paths are required and must be resolvable now.
            if self.cert_file is None:
                raise ValueError("tls.cert_file is required when tls.provision = off.")
            if self.key_file is None:
                raise ValueError("tls.key_file is required when tls.provision = off.")
            self.cert_file = str(resolve_cert_path("cert_file", self.cert_file))
            self.key_file = str(resolve_cert_path("key_file", self.key_file))
        return self


class DbConfig(BaseModel):
    """Persistence-layer knobs (#795)."""

    backup_before_migrate: bool = Field(
        default=True,
        description="Snapshot `clauster.db` (via `VACUUM INTO`) to `state_dir/backups/` "
        "before running a **pending** Alembic migration — never on a plain restart "
        "already at head. The last 5 pre-migration snapshots are kept, older ones "
        "pruned. A snapshot write failure is logged as a WARNING and startup "
        "proceeds (the migration itself is transactional and safe on its own); set "
        "this to `false` to skip the snapshot attempt entirely.",
    )


class ClausterConfig(BaseModel):
    """Top-level Clauster configuration (the parsed, validated ``clauster.yml``)."""

    schema_version: int = Field(
        default=SCHEMA_VERSION, description="Config schema version (additive-only)."
    )
    projects_root: Path = Field(
        description="Directory whose children become project cards. Must exist, be a "
        "directory, and be readable — validated at load. A `projects_root` that does not "
        "answer within 1 second (a hung mount) fails the load. `~` is expanded.",
    )
    host: str = Field(
        default="127.0.0.1",
        description="Bind address. A non-loopback host requires enforced auth (see Networking).",
    )
    port: int = Field(default=7621, ge=1, le=65535, description="Bind port (1–65535).")
    state_dir: Path = Field(
        default=Path("~/.clauster"),
        description="Where `clauster.db` and runtime state live (`state.json` is a "
        "legacy import source). `~` is expanded. A hash of the resolved path names the "
        "login cookie, so a new path logs every browser out once.",
    )
    root_path: str = Field(
        default="",
        description="ASGI `root_path` for serving under a reverse-proxy sub-path.",
    )
    log_format: Literal["text", "json"] = Field(
        default="text",
        description="Application log format. `text` (default) is the human single-line "
        "format; `json` emits one structured JSON object per record. Both modes redact "
        "session URLs / bearer ids before the line is written.",
    )
    log_level: LogLevel = Field(
        default="info",
        description="Minimum severity written to the application log, applied to "
        "Clauster's own loggers and uvicorn's alike. `debug` mostly adds uvicorn's own "
        "debug records (per-request and per-connection detail), plus a handful of "
        "Clauster best-effort cleanup diagnostics and claustrum daemon lifecycle notes "
        "— a wider view of the same events, meant for diagnosis rather than steady "
        "state: it is high-volume, and while every line is still redacted the same way "
        "(see `log_format`), it records far more about what the server is doing, so the "
        "log is worth treating as sensitive. Names are case-insensitive (`DEBUG` works). "
        "Applied once at startup — restart Clauster for a change to take effect.",
    )
    instance_name: str | None = Field(
        default=None,
        max_length=32,
        pattern=r"^[A-Za-z0-9_.-]+$",
        description="Optional label (≤32 chars, `[A-Za-z0-9_.-]`). When set, retitles "
        "the process to `clauster[<name>]` so co-resident instances are distinguishable "
        "in `ps`/`pgrep`. Cosmetic only.",
    )

    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    instance_defaults: InstanceDefaults = Field(default_factory=InstanceDefaults)
    projects: dict[str, ProjectConfig] = Field(
        default_factory=dict,
        description="Per-project settings, keyed by project name (additive-only; "
        "unknown keys ignored). See the `projects` section.",
    )
    auth: AuthConfig = Field(default_factory=AuthConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    logs: LogsConfig = Field(default_factory=LogsConfig)
    clone: CloneConfig = Field(default_factory=CloneConfig)
    reaper: ReaperConfig = Field(default_factory=ReaperConfig)
    config_write: ConfigWriteConfig = Field(default_factory=ConfigWriteConfig)
    login_shepherd: LoginShepherdConfig = Field(default_factory=LoginShepherdConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    usage: UsageConfig = Field(default_factory=UsageConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    webhooks: WebhooksConfig = Field(default_factory=WebhooksConfig)
    hosted: HostedConfig = Field(default_factory=HostedConfig)
    claustrum: ClaustrumConfig = Field(default_factory=ClaustrumConfig)
    tls: TlsConfig | None = Field(
        default=None,
        description="Native HTTPS termination. Unset (default) = serve plain HTTP and "
        "rely on a reverse proxy / `tailscale serve` for TLS. Set `tls` to have "
        "Clauster terminate TLS itself. Two modes: `provision = off` (default) requires "
        "`cert_file` + `key_file` pointing at an existing cert + key (validated "
        "fail-closed); `provision = self-signed` generates a self-signed cert+key under "
        "`state_dir/tls/` automatically (`cryptography` package required). ACME is "
        "not planned yet.",
    )

    _source_path: Path | None = PrivateAttr(default=None)

    @property
    def source_path(self) -> Path | None:
        """Filesystem path the config was loaded from, or None if not yet loaded."""
        return self._source_path

    @property
    def tls_active(self) -> bool:
        """Whether a ``tls`` section is present, i.e. native HTTPS termination is requested.

        Intent, not validated material: with ``provision = self-signed`` no cert/key
        exists at config-load time (the pair is generated at startup). Read by the
        cookie-Secure startup warning, which stays quiet because the connection is now
        https; the server bring-up tests ``config.tls`` directly rather than this.
        """
        return self.tls is not None

    @property
    def hosted_transport(self) -> HostedTransportName:
        """Return the transport that runs hosted sessions (TASK-611.5).

        ``hosted.transport`` when it is set. Unset, ``stream-keeper`` where a stream keeper
        can run (Linux and macOS) and ``claustrum`` on Windows, so a new Windows install
        does not get a transport that refuses every spawn. An explicit ``stream-keeper`` on
        Windows stays selected and is refused there (fail closed, no fallback).
        """
        if self.hosted.transport is not None:
            return self.hosted.transport
        return "stream-keeper" if _stream_keeper_supported() else "claustrum"

    @property
    def hosted_enabled(self) -> bool:
        """Whether the hosted (Direct Session) channel is on (TASK-611.5).

        ``hosted.enabled`` decides when it is set, either way. Unset, the deprecated
        ``claustrum.enabled`` decides, so a configuration from before the switch keeps its
        state. Both default to off. The transport never turns the channel on. The stream
        keeper on Windows still counts as on: the dashboard offers the channel and a spawn
        answers with the reason it cannot run, rather than the choice silently disappearing.
        """
        if self.hosted.enabled is not None:
            return self.hosted.enabled
        return self.claustrum.enabled

    @property
    def uses_claustrum(self) -> bool:
        """Whether the claustrum daemon runs the hosted channel (TASK-611.4).

        True only when the channel is on and claustrum is the transport
        (:attr:`hosted_transport`). With the stream keeper selected, the ``claustrum``
        section is ignored, except ``claustrum.enabled`` while ``hosted.enabled`` is unset
        (:attr:`hosted_enabled`).
        """
        return self.hosted_enabled and self.hosted_transport == "claustrum"

    @property
    def claustrum_deprecation(self) -> str | None:
        """Return the claustrum deprecation notice for this configuration, or ``None``.

        TASK-611.5. A notice is due when a ``claustrum.*`` key is set, or when claustrum is
        the selected transport: set explicitly, or the Windows default with the channel on.
        The Windows default with the channel off stays quiet, because nothing runs on it.
        The text names keys only, never a value or a path. It reads in one order (TASK-628):
        the deprecation, then what runs Direct Sessions now, then the steps that clear it.
        """
        keys = sorted(f"claustrum.{name}" for name in self.claustrum.model_fields_set)
        selected = self.hosted_transport == "claustrum" and (
            self.hosted.transport is not None or self.hosted_enabled
        )
        if not keys and not selected:
            return None
        # claustrum.enabled still decides the channel only while hosted.enabled is unset.
        move_enabled = "claustrum.enabled" in keys and self.hosted.enabled is None
        replace = "replace claustrum.enabled with hosted.enabled (same value)"
        steps = [replace] if move_enabled else []
        rest = [k for k in keys if not (move_enabled and k == "claustrum.enabled")]
        if rest:
            steps.append(f"delete {_join_and(rest)}")
        parts = ["claustrum is deprecated, and Clauster 2.0 removes it."]
        if selected and _stream_keeper_supported():
            switch = _join_and(["change hosted.transport to stream-keeper", *steps])
            if self.hosted_enabled:
                parts.append(
                    "Direct Sessions here run on claustrum, because hosted.transport is "
                    "claustrum. To switch to the stream keeper, end every running claustrum "
                    f"session first (see Upgrading). Then {switch}."
                )
            else:  # an explicit transport with the channel off: nothing runs on it
                parts.append(
                    "Direct Sessions are off, but hosted.transport selects claustrum. To use "
                    f"the stream keeper instead, {switch} (see Upgrading)."
                )
        elif selected:
            parts.append(
                "Direct Sessions here run on claustrum, because the stream keeper does not run "
                "on this system."
                if self.hosted_enabled
                else "Direct Sessions are off, but hosted.transport selects claustrum."
            )
            if move_enabled:  # the other keys still configure the running transport
                parts.append(f"{replace[0].upper()}{replace[1:]}.")
        elif self.hosted_transport == "claustrum":  # the Windows default, channel off
            parts.append(f"Direct Sessions are off. To clear this warning, {_join_and(steps)}.")
        else:
            except_enabled = (
                ", except claustrum.enabled, which still turns Direct Sessions on"
                if move_enabled
                else ""
            )
            parts.append(
                "Direct Sessions here use the stream keeper, not claustrum, so Clauster "
                f"ignores the claustrum section{except_enabled}. To clear this warning, "
                f"{_join_and(steps)}. A Direct Session that was running on claustrum before "
                "the upgrade is not reattached (see Upgrading)."
            )
        return " ".join(parts)

    def allows_bypass(self, project_name: str) -> bool:
        """Whether the config hard-ceiling permits bypassPermissions for this project."""
        pc = self.projects.get(project_name)
        return bool(pc and pc.allow_bypass_permissions)

    def bypass_denied(self, project_name: str, permission_mode: str | None) -> bool:
        """Whether a mode that can end in bypass is requested but the ceiling forbids it.

        The single decision every spawn channel shares: it is the one place that
        combines "can this mode end in bypass" with the per-project hard ceiling
        (:meth:`allows_bypass`). Each channel calls this and raises its own
        exception type, so a new spawn path cannot diverge from the ceiling by
        hand-rolling the check. Returns ``True`` when the effective mode is in
        :data:`CEILING_GATED_MODES` (``bypassPermissions``, or ``inherit``, which
        passes no flag and so lets a ``bypassPermissions`` default from user or
        managed settings through) and the project does not allow it (fail closed:
        callers raise when this is ``True``).
        """
        return permission_mode in CEILING_GATED_MODES and not self.allows_bypass(project_name)

    @staticmethod
    def bypass_denied_detail(project_name: str, *, permission_mode: str | None) -> str:
        """Return the operator-facing 403 detail for a request :meth:`bypass_denied` refused.

        One source for the wording every channel returns (the bridge refusal and the
        hosted and background-agent 403s), so they cannot drift apart. ``inherit``
        gets its own reason, because it does not name bypass itself.
        """
        if permission_mode == INHERIT_PERMISSION_MODE:
            return (
                f"The inherit permission mode is not enabled for project {project_name!r}: "
                "it passes no --permission-mode flag, so a permissions.defaultMode of "
                "bypassPermissions in user or managed settings would take effect. Pick an "
                "explicit mode, or set projects.<name>.allow_bypass_permissions: true in "
                "clauster.yml."
            )
        return (
            f"bypassPermissions is not enabled for project {project_name!r}. Set "
            "projects.<name>.allow_bypass_permissions: true in clauster.yml first."
        )

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, v: object) -> object:
        """Accept the conventional uppercase level names (`DEBUG`, `WARNING`, …).

        The `Literal` is lowercase because uvicorn's `log_level` is, but "DEBUG" is what
        a reader of Python logging (or of `CLAUSTER_LOG_LEVEL=DEBUG` in a unit file)
        writes. Case-fold rather than reject; anything that is not a known name still
        fails the `Literal` and lists the valid ones.
        """
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("projects_root", "state_dir", mode="before")
    @classmethod
    def _expand_user(cls, v: object) -> object:
        """Expand a leading ``~`` in the path fields before the rest of validation runs."""
        if isinstance(v, (str, Path)):
            return Path(v).expanduser()
        return v

    @field_validator("projects_root")
    @classmethod
    def _projects_root_exists(cls, v: Path) -> Path:
        """Require ``projects_root`` to be an existing, readable directory.

        The check is bounded (TASK-602): a ``projects_root`` on a hung mount fails the load
        after :data:`~clauster.discovery.PROBE_TIMEOUT_SECONDS` instead of blocking it, so
        ``clauster doctor`` reports it and a config write is refused.
        """
        # Deferred: discovery imports models, which imports this module.
        from .discovery import PROBE_TIMEOUT_SECONDS, dir_state

        state = dir_state(v)
        if state is None:
            raise ValueError(
                f"projects_root did not answer within {PROBE_TIMEOUT_SECONDS:.1f}s "
                f"(a hung mount?): {v}"
            )
        is_dir, readable = state
        if not is_dir:
            raise ValueError(f"projects_root does not exist or is not a directory: {v}")
        if not readable:
            raise ValueError(f"projects_root is not readable: {v}")
        return v

    @model_validator(mode="after")
    def _loopback_or_authed(self) -> ClausterConfig:
        """Refuse a non-loopback bind without enforced auth, and a hash-less password login.

        The non-loopback rule has an explicit escape hatch —
        ``auth.allow_unauthenticated_network`` permits an unauthenticated non-loopback
        bind. The second rule (``password_required`` set with no ``password_hash``) is
        host-independent and has no opt-out: it raises on loopback too.
        """
        # The runtime guard enforces auth only when `auth.enabled` is true; with it false
        # every request passes through unauthenticated, so `password_required` /
        # `reverse_proxy.enabled` *without* `auth.enabled` is a silent open door — the
        # operator sets a password, the validator accepted it, yet the dashboard is served
        # to anyone. Require enforcement to be real here (fail closed) instead. Shared with
        # ops._check_auth via _missing_enforced_auth so validation and diagnostics agree.
        a = self.auth
        if _missing_enforced_auth(self.host, a) and not a.allow_unauthenticated_network:
            raise ValueError(
                f"refusing non-loopback host={self.host!r} without enforced auth. Set "
                "auth.enabled: true together with auth.password_required (+ a hash from "
                "`clauster hash-password`), auth.reverse_proxy.enabled, or auth.api_token_hash "
                "(from `clauster hash-token`) — or, to opt out on a trusted LAN, "
                "auth.allow_unauthenticated_network."
            )
        # Fail closed: password auth required but no hash configured would lock everyone out
        # (or, worse, be skipped) — refuse to start with a clear message.
        if self.auth.password_required and not self.auth.password_hash:
            raise ValueError(
                "auth.password_required is set but auth.password_hash is empty. "
                "Generate one with `clauster hash-password` (or set CLAUSTER_AUTH_PASSWORD_HASH)."
            )
        return self


def _candidate_paths(explicit: Path | None) -> list[Path]:
    """List the config paths to try in precedence order, or just ``explicit`` when given."""
    if explicit is not None:
        return [explicit]
    paths: list[Path] = []
    env_config = os.environ.get("CLAUSTER_CONFIG")
    if env_config:
        paths.append(Path(env_config).expanduser())
    paths.append(Path.cwd() / "clauster.yml")
    home = os.environ.get("CLAUSTER_HOME")
    if home:
        paths.append(Path(home).expanduser() / "clauster.yml")
    return paths


def first_config_path(path: str | os.PathLike | None = None) -> Path:
    """Return the path :func:`load_config` reads (and writes) first (#978).

    The first-run setup wizard writes here so the re-exec'd ``load_config`` finds it: an
    explicit ``-c`` path when given, else the highest-priority default in the search order
    (``$CLAUSTER_CONFIG`` → ``./clauster.yml`` → ``$CLAUSTER_HOME/clauster.yml``).
    """
    explicit = Path(path).expanduser() if path is not None else None
    return _candidate_paths(explicit)[0]


def _nested_model(ann: object) -> type[BaseModel] | None:
    """Return the nested ``BaseModel`` an annotation wraps for env-var recursion, or ``None``.

    Handles a bare ``BaseModel`` subclass and an ``Optional[BaseModel]`` (``X | None``,
    e.g. ``tls: TlsConfig | None``) so an optional nested section's scalar leaves still
    get ``CLAUSTER_<SECTION>_<LEAF>`` env vars — without the ``Optional`` case the field
    short-circuits to a bogus ``CLAUSTER_TLS`` scalar no string could ever satisfy.

    Deliberately does NOT unwrap ``dict``/``list`` containers (e.g.
    ``dict[str, ProjectConfig]``): those stay unmappable leaves, because a single env
    var can't address one entry of a map — recursing into the value model would invent
    phantom keys like ``CLAUSTER_PROJECTS_<LEAF>`` that pollute the ``projects`` map.
    """
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        return ann
    if get_origin(ann) in (Union, types.UnionType):
        for arg in get_args(ann):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
    return None


def _env_leaf_kind(ann: object) -> str | None:
    """Classify a leaf annotation for env-override purposes.

    Returns ``"scalar"`` when one env var carries the value verbatim, ``"list"`` when
    a comma-separated value can express it, and ``None`` for a leaf no single env var
    can address unambiguously (``dict`` maps such as ``projects``), which is therefore
    left unmapped rather than advertised-but-broken.

    ``Optional`` wrappers are unwrapped, so ``list[str] | None`` still classifies as a
    list.
    """
    for candidate in (ann, *(a for a in get_args(ann) if a is not type(None))):
        origin = get_origin(candidate) or candidate
        if origin is dict:
            return None
        if origin in (list, set, tuple, frozenset):
            # Only a list of SCALARS can be carried by a delimited string. A list of
            # models or nested containers has no such spelling, so it is left unmapped
            # rather than advertised — mapping it would assign `list[str]` into it and
            # crash config load, which is precisely the #1072 class this map removes.
            # No such field exists today; this keeps one from being added silently.
            items = [a for a in get_args(candidate) if a is not Ellipsis]
            if items and all(_is_scalar_item(a) for a in items):
                return "list"
            return None
    return "scalar"


def _is_scalar_item(ann: object) -> bool:
    """Whether a list's item type is a plain scalar a delimited string can carry."""
    origin = get_origin(ann)
    if origin is Literal:
        return True
    if origin is not None:  # a nested container (list/dict/union) inside the list
        return False
    return isinstance(ann, type) and not issubclass(ann, BaseModel)


def _env_leaf_map(
    model: type[BaseModel], prefix: tuple[str, ...] = ()
) -> dict[str, tuple[tuple[str, ...], str]]:
    """Map CLAUSTER_<UPPER_SNAKE_PATH> -> (dotted path, leaf kind) for env-addressable leaves.

    Nested models recurse (including ``Optional`` ones). ``dict`` leaves (``projects``,
    ``claude.env``, ``webhooks.events``) are omitted: a single env var cannot address one
    entry of a map, so they stay file-only. Before #1072 they were mapped anyway and the
    raw string was assigned straight into the field, so *setting* one crashed config load
    at startup — the var was discoverable but unusable.
    """
    out: dict[str, tuple[tuple[str, ...], str]] = {}
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        nested = _nested_model(field.annotation)
        if nested is not None:
            out.update(_env_leaf_map(nested, path))
            continue
        kind = _env_leaf_kind(field.annotation)
        if kind is None:
            continue
        out["CLAUSTER_" + "_".join(path).upper()] = (path, kind)
    return out


def _split_env_list(value: str) -> list[str]:
    """Split a comma- or newline-separated env value into a list, dropping blank entries.

    Container tooling passes lists as comma-separated strings, so a comma is the primary
    separator. A **newline** separates too, because the same value can arrive through the
    ``_FILE`` secret-file form, where one-entry-per-line is the natural thing to write —
    splitting on commas alone turned such a file into a single bogus entry holding the
    raw newline. That entry then matches nothing, which for an allowlist
    means a silent misconfiguration surfacing only as ``origin check failed``. Origins,
    URLs, CIDRs, schemes and hostnames cannot contain a newline, so treating it as a
    separator cannot split a legitimate value.

    Blanks are dropped so a trailing separator yields ``[]`` rather than ``[""]``, which
    would fail validation in a way that hides the operator's intent. An empty value is
    therefore an empty list — it does NOT fall through to the YAML value.

    An entry containing a literal comma or newline cannot be expressed this way and must
    be set in the YAML file — a filesystem path in ``claude.path_append``, or an Apprise
    URL in ``notifications.urls`` whose query carries comma-separated targets.
    """
    return [item.strip() for item in value.replace("\n", ",").split(",") if item.strip()]


def _set_nested(d: dict, path: tuple[str, ...], value: object) -> None:
    """Set ``value`` at the nested ``path``, creating intermediate dicts as needed."""
    cur = d
    for key in path[:-1]:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[key] = nxt
        cur = nxt
    cur[path[-1]] = value


def _read_secret_file(file_var: str, file_path: str) -> str:
    """Return the secret in ``file_path``, surrounding whitespace stripped. Fail closed.

    Secret files (Docker/K8s/Vault render them under ``/run/secrets``) usually carry a
    trailing newline, so the value is stripped — at BOTH ends, so a secret whose first
    byte is whitespace is altered too. Every failure mode surfaces rather than silently
    falling back to the plain env var: an unreadable path, non-UTF-8 bytes (a binary/
    corrupt mount), or a file that is empty or whitespace-only (a blank-rendered secret)
    all raise.
    """
    try:
        value = Path(file_path).read_text(encoding="utf-8").strip()
    except UnicodeDecodeError:
        # The error carries the offending bytes (a secret fragment) — keep them out of
        # the message AND the traceback (``from None``) so nothing leaks.
        raise ValueError(f"{file_var} file {file_path!r} is not valid UTF-8 text") from None
    except OSError as exc:
        raise ValueError(f"{file_var} points to an unreadable file {file_path!r}: {exc}") from exc
    if not value:
        raise ValueError(f"{file_var} points to an empty file {file_path!r}")
    return value


# Legacy env-var aliases for renamed config keys: old name -> new dotted path. The new
# name always wins; the legacy var is honored (with a deprecation warning) only when the
# new one is unset, so a renamed key never silently loses its env override.
_LEGACY_ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "CLAUSTER_CLAUDE_RESUME_MODE": ("claude", "launch_mode"),  # renamed in #540
}


def _apply_env_overrides(data: dict) -> dict:
    """Overlay the ``CLAUSTER_*`` variables (and their ``_FILE`` twins) onto ``data``."""
    leaves = _env_leaf_map(ClausterConfig)
    kinds = {path: kind for path, kind in leaves.values()}
    for env_name, (path, kind) in leaves.items():
        # Secret indirection: for any CLAUSTER_<X>, a CLAUSTER_<X>_FILE wins and reads
        # the value from a file, keeping the argon2 hash / session secret out of the
        # process environment. A blank _FILE is treated as unset (falls through).
        file_path = os.environ.get(f"{env_name}_FILE", "").strip()
        if file_path:
            raw_value = _read_secret_file(f"{env_name}_FILE", file_path)
        elif env_name in os.environ:
            raw_value = os.environ[env_name]
        else:
            continue
        _set_nested(data, path, _split_env_list(raw_value) if kind == "list" else raw_value)
    for env_name, path in _LEGACY_ENV_ALIASES.items():
        if path not in kinds:
            # The alias points at a leaf no env var can address (a dict, or a field since
            # removed). Honoring it would assign a raw string into a non-scalar and crash
            # config load — the same #1072 class — so it is skipped, not resurrected.
            continue
        new_env = "CLAUSTER_" + "_".join(path).upper()
        legacy_set = bool(env_name in os.environ or os.environ.get(f"{env_name}_FILE", "").strip())
        # The new name wins: skip the legacy var when the new one is set — but if the operator
        # set BOTH, warn that the legacy var is ignored (mirrors the YAML both-keys warning) so
        # a stale env override is never silently dropped.
        if new_env in os.environ or os.environ.get(f"{new_env}_FILE", "").strip():
            if legacy_set:
                _log.warning(
                    "config: both %s and the deprecated %s are set — using %s, ignoring %s.",
                    new_env,
                    env_name,
                    new_env,
                    env_name,
                )
            continue
        file_path = os.environ.get(f"{env_name}_FILE", "").strip()
        if file_path:
            value: str | None = _read_secret_file(f"{env_name}_FILE", file_path)
        elif env_name in os.environ:
            value = os.environ[env_name]
        else:
            continue
        _log.warning(
            "config: env var %s is deprecated; use %s. Honoring the old name for now.",
            env_name,
            new_env,
        )
        # Coerce by the same rule as the new name: an alias pointing at a list leaf must
        # comma-split too, or the deprecated spelling would crash where the new one works.
        _set_nested(data, path, _split_env_list(value) if kinds.get(path) == "list" else value)
    return data


class FixedDetailYamlError(yaml.YAMLError):
    """A parse failure whose entire message is a Clauster literal, never document text.

    PyYAML raises some parse failures **outside** :class:`yaml.YAMLError`, and their payload
    is the offending document scalar. ``clauster doctor`` echoed that scalar into
    `/api/doctor` on the ``ValueError`` shapes and tracebacked outright on the others
    (#1395), so :func:`load_config` re-raises the whole family as subclasses of this — one
    "the file does not parse" contract instead of four exception families to enumerate at
    every call site.

    ``__init__`` **takes no arguments**, which is the guard: a caller physically cannot pass
    a document scalar in, so the message can only ever be :data:`DETAIL`. That is what makes
    it safe for ``run_doctor`` to print, rather than falling back to the class name — and it
    is why a new member subclasses this rather than :class:`yaml.YAMLError` directly.
    """

    #: The whole message. A subclass overrides it with a literal; never an f-string.
    DETAIL = "the config does not parse"

    def __init__(self) -> None:
        """Carry :data:`DETAIL` and nothing else."""
        super().__init__(self.DETAIL)


class UnconstructableYamlValueError(FixedDetailYamlError):
    """A scalar PyYAML could not build into the type it resolved for it.

    Covers the **explicit** tag (``!!int "abc"``) and the **implicit** resolver alike: an
    ordinary ``a: 2020-13-45`` is resolved to a timestamp and fails the same way, with no
    ``!!`` anywhere in the file. Naming only the tag case would send an operator hunting for
    a tag they never wrote.

    Reproduced per shape: ``!!int``/``!!float`` -> ``ValueError`` (the second lowercases the
    scalar but still carries it), ``!!bool`` -> ``KeyError``, ``!!timestamp`` and a
    bad implicit date -> ``AttributeError``/``ValueError``. Every other tag already fails as
    a ``ConstructorError``, which is a ``YAMLError``. That list records where each class was
    SEEN, not a proof of exhaustiveness — which is why :func:`load_config` names exception
    classes rather than trusting the list.

    The cost is real and deliberate: PyYAML's own ``month must be in 1..12`` was more useful
    than this sentence. It is withheld because the same code path also produces
    ``invalid literal for int() with base 10: '<your token>'``, and nothing at this seam can
    tell the two apart.
    """

    DETAIL = "a value could not be built into the type YAML resolved for it"


class TooDeeplyNestedYamlError(FixedDetailYamlError):
    """A config whose flow collections overflow PyYAML's composer before it can finish.

    ``RecursionError`` is not a ``YAMLError`` either, so ``clauster doctor`` — the command
    whose job is diagnosing a broken config — tracebacked on one, and `/api/doctor` answered
    500. Same structural verdict as any other parse failure: we could not read the file.
    """

    DETAIL = "the config is nested too deeply to parse"


def load_config(path: str | os.PathLike | None = None) -> ClausterConfig:
    """Load, env-override, and validate the Clauster config.

    Raises FileNotFoundError if no config file is found in the search order, and a
    :class:`yaml.YAMLError` if it does not parse — including the :class:`FixedDetailYamlError`
    subclasses above, which exist so that "does not parse" is one contract rather than four
    exception families.
    """
    explicit = Path(path).expanduser() if path is not None else None
    candidates = _candidate_paths(explicit)
    found: Path | None = next((p for p in candidates if p.is_file()), None)
    if found is None:
        searched = ", ".join(str(p) for p in candidates)
        raise FileNotFoundError(f"no clauster.yml found (searched: {searched})")

    # newline="" so no line-ending translation happens: `ReaderError.position` is a plain
    # character offset into the string handed to `safe_load`, so under universal newlines a
    # CRLF config reported an offset short by one per preceding line — and `run_doctor` now
    # names that offset as being "of the file". PyYAML normalizes line breaks itself, so a
    # CRLF document still parses identically (verified, including block scalars).
    #
    # `Path.open`, not `Path.read_text(newline=…)`: that keyword only exists on 3.13+, and
    # this project supports 3.11. It would have been a TypeError on two of the three
    # supported interpreters, invisible to a suite that runs on 3.13.
    with found.open(encoding="utf-8", newline="") as fh:
        text = fh.read()
    try:
        raw = yaml.safe_load(text) or {}
    except RecursionError as exc:
        raise TooDeeplyNestedYamlError from exc
    except (ValueError, AttributeError, KeyError, IndexError) as exc:
        # Scoped to the `safe_load` call alone, so nothing past the parse is reclassified,
        # and nothing of ours runs inside it (no custom constructor is registered anywhere).
        # The `fh.read()` above is deliberately OUTSIDE: a non-UTF-8 file raises
        # UnicodeDecodeError, which is a ValueError, and is an encoding fault, not a YAML one.
        #
        # Fails closed in one direction only: this converts a crash (or a leak) into a
        # rejection, never a rejection into an accept.
        raise UnconstructableYamlValueError from exc
    if not isinstance(raw, dict):
        raise ValueError(f"config root must be a mapping, got {type(raw).__name__}: {found}")

    raw = _apply_env_overrides(raw)
    config = ClausterConfig.model_validate(raw)
    config._source_path = found
    # database_url was removed in 0.13 (#796): clauster is SQLite-only. The old setting is
    # dropped so an old config still LOADS (additive-only), but do NOT drop it silently — an
    # operator who set a Postgres DSN would otherwise believe their data lives there while
    # every write goes to local SQLite ("fail closed, never silently"). Catch BOTH sources:
    # the YAML key AND the CLAUSTER_DATABASE_URL[_FILE] env override — removing the model
    # field also drops the env var from `_env_leaf_map`, so it never reaches `raw` and the
    # `in raw` check alone would miss the env path (Greptile #801 R2).
    env_dsn_set = "CLAUSTER_DATABASE_URL" in os.environ or bool(
        os.environ.get("CLAUSTER_DATABASE_URL_FILE", "").strip()
    )
    if "database_url" in raw or env_dsn_set:
        from .db.engine import resolve_url  # local import: avoid a config->db import cycle

        _log.warning(
            "`database_url` (config key or CLAUSTER_DATABASE_URL env) is no longer supported "
            "and was IGNORED — clauster is SQLite-only (#796). Data is stored at "
            "%s. Remove it to silence this warning.",
            resolve_url(config.state_dir),
        )
    return config
