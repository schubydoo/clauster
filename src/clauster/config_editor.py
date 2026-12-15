"""Safe-allowlist config editing for the in-app editor (FE-3, #299).

Two explicit allowlists are editable from the web UI: **Tier-A** (operational,
always) and **Tier-B** "Advanced" (#978 — operational-but-sensitive, only behind
the ``config_write`` capability plus a step-up re-auth). Everything else —
security / secret / bind / structural / supply-chain — is excluded and never
round-trips to the browser. Edits are re-validated by
constructing :class:`~clauster.config.ClausterConfig` — which trips the existing
auth fail-closed validator — before any write. Design: ``scratch/fe3-config-editor-spike.md``.

This module is **pure** (allowlist + validation); the disk write (backup +
atomic replace + ruamel round-trip) lives in :mod:`clauster.config_writer`.
"""

from __future__ import annotations

import copy
import re
import types
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

import annotated_types as at
import yaml
from pydantic import ValidationError
from yaml import YAMLError

from .config import (
    _WEBHOOK_DEFAULT_ON_EVENTS,
    PERMISSION_LABELS,
    ClausterConfig,
    load_config,
)
from .config_write import (
    _SECRET_KEY_RE,
    REDACTION_SENTINEL,
    _mask_interps,
    _mask_url_creds,
    hash_bytes,
)

# Tier-A allowlist: dotted paths editable from the web UI. Operational only — no
# auth/secret/bind/structural/clone/supply-chain field appears here (those stay
# file/CLI-managed). Keep in sync with scratch/fe3-config-editor-spike.md.
EDITABLE_FIELDS: tuple[str, ...] = (
    "log_format",
    "api.openapi_enabled",
    "claude.min_version",
    "claude.agents_json_poll_interval_seconds",
    "claude.startup_grace_seconds",
    "claude.auto_enable_remote_control",
    "claude.resume_recap",
    "claude.resume_recap_max_chars",
    "claude.launch_mode",
    "claude.pty_screen_enabled",
    "instance_defaults.spawn_mode",
    "instance_defaults.permission_mode",
    "instance_defaults.verbose",
    "instance_defaults.allow_force_restart",
    "instance_defaults.session_name_prefix",
    "instance_defaults.capacity",
    "instance_defaults.max_bridges",
    "hosted.enabled",
    "claustrum.enabled",
    "claustrum.socket_path",
    "claustrum.spawn_timeout_seconds",
    "claustrum.keep_children",
    "claustrum.request_timeout_seconds",
    "logs.bridge_log_max_size_mb",
    "logs.keep_rotated",
    "logs.stderr_log_max_size_mb",
    "logs.redact_session_url",
    "logs.strip_ansi_in_stream",
    "logs.retention_max_age_days",
    "logs.retention_max_files",
    "logs.retention_max_total_mb",
    "reaper.ui_enabled",
    "usage.mode",
    "usage.currency",
    "usage.currency_symbol",
    "usage.fx_rate",
    "usage.token_total_includes_cache",
    "usage.show_cost",
    "metrics.enabled",
    "metrics.normalize_cpu",
    "metrics.show_disk",
    "metrics.sample_interval_seconds",
    "metrics.poll_seconds",
    "observability.prometheus_enabled",
    "notifications.enabled",
    "notifications.browser_enabled",
    "notifications.notify_on_crash",
    "notifications.notify_on_ready",
    "notifications.notify_on_stop",
    "notifications.notify_on_permission",
    "notifications.notify_on_session_end",
    "notifications.notify_on_reconnect_failed",
    "notifications.notify_on_task_limit",
)
_EDITABLE = frozenset(EDITABLE_FIELDS)

# Tier-B "Advanced" allowlist (#978): operational-but-sensitive scalars editable ONLY
# behind the config_write capability AND a step-up re-auth (see app.require_elevated).
# These are the fields the EXCLUDED registry earmarked "GAP-SENSITIVE: defer behind the
# #347 trust tier" — the clone/webhooks SSRF-adjacent scalars, plus (Slice 4) the three
# NON-SECRET list/map fields: clone.allowed_schemes / clone.allowed_private_cidrs (rows
# editors) and webhooks.events (checkbox-per-event map). Deliberately NARROW: config_write.*
# and login_shepherd.* stay EXCLUDED forever (their reasons say "never web-editable" — RCE /
# account-auth-state surface), and the SECRET url lists (notifications.urls, webhooks.urls)
# plus the auth trust lists (allowed_origins, trusted_ips) stay EXCLUDED (unsafe mask
# round-trip / trust surface). When unsure → EXCLUDED.
TIER_B_FIELDS: tuple[str, ...] = (
    "clone.enabled",
    "clone.allow_private_hosts",
    "clone.allowed_schemes",
    "clone.allowed_private_cidrs",
    "clone.timeout_seconds",
    "clone.max_mb",
    "webhooks.enabled",
    "webhooks.timeout_seconds",
    "webhooks.block_private_targets",
    "webhooks.events",
)
_TIER_B = frozenset(TIER_B_FIELDS)

# Intentionally-excluded registry (#660). Every config leaf in neither allowlist is named here
# with a one-line reason, so {EDITABLE_FIELDS} ∪ {TIER_B_FIELDS} ∪ {EXCLUDED_FIELDS} covers
# EVERY leaf in ClausterConfig — a newly-added config.py field with no editor decision then
# trips the coverage guard test (it is in none of the three) rather than silently appearing
# or not appearing.
# Reason tags: secret (credential material — never round-trips to the browser), bind (network
# bind — open-dashboard / restart-only), auth (lockout / open-dashboard / bypass / CSRF
# surface), binary-path (what executes — RCE surface), structural (boot / identity /
# persistence — a wrong value breaks startup or locks out), list-or-dict (not expressible as a
# single scalar editor field), clone (user-supplied-URL / SSRF surface), webhook (outbound HTTP
# egress / SSRF surface). The clone.* and webhooks.* scalar toggles are GAP-SENSITIVE: real
# "could-be-editable" fields deferred behind the #347 `config_write` trust tier, NOT Tier-A.
# CRITICAL SECURITY INVARIANT: when unsure, a field is EXCLUDED here, never added to Tier-A.
EXCLUDED_FIELDS: dict[str, str] = {
    # structural — boot / identity / persistence; a wrong value breaks load/startup.
    "schema_version": "structural: schema version; a wrong value breaks load/migration",
    "projects_root": "structural: core path; existence-validated, a wrong value breaks boot",
    "state_dir": "structural: DB/state path; a wrong value orphans state",
    "root_path": "structural: ASGI sub-path; a wrong value breaks routing/login",
    "instance_name": "structural: cosmetic process label, but structural/identity; left out v1",
    "instance_defaults.bridge_task_limit": "host containment: moves bridges out of the service "
    "cgroup and away from its resource limits, so a browser session must not change it",
    "log_level": "diagnostic: `debug` makes the host's server log record far more about what "
    "Clauster is doing, so a browser toggle changes what is retained at rest outside the "
    "dashboard — file/CLI/env-managed only (#993); its sibling log_format is Tier-A because it "
    "changes the shape of a line, not how much is written",
    "db.backup_before_migrate": "structural: pre-migration snapshot safety net; file/CLI-managed "
    "only so it can't be silently disabled from the browser right before an upgrade",
    "ui.enabled": "structural: restart-required web-UI kill switch; a browser toggle that can "
    "404 the browser surface it's served from is a footgun with no way back in from the "
    "browser — file/CLI-managed only",
    # bind — network bind; open-dashboard / restart-only.
    "host": "bind: bind address; 0.0.0.0 without auth = open dashboard",
    "port": "bind: bind port; restart-only, can collide / lock out",
    # binary-path — what executes; a browser-set binary is an RCE surface.
    "claude.binary": "binary-path: what executes; a browser-set binary = RCE",
    "claustrum.binary": "binary-path: what executes (daemon binary); RCE surface",
    # restart-only — changes what runs hosted agents; a live session of the old transport
    # then shows as an error row, so it is a deliberate file edit plus a restart.
    "hosted.transport": "restart-only: switches the hosted transport; live sessions of the "
    "other one are not reattached",
    # list-or-dict — not addressable as a single scalar editor field (some also security).
    "claude.path_append": "list-or-dict: list; also influences tool resolution (supply-chain)",
    # security — moves the bridge terminal into Rex, which keeps its scrollback unredacted
    # and lets every process of the same user drive it; a deliberate file edit.
    "claude.pty_launcher": "security: hands the bridge terminal to Rex (unredacted "
    "scrollback, same-user socket control); a deliberate file edit",
    "claude.node_from_nvm": "supply-chain: toggles whether an nvm-resolved node/npx bin dir "
    "joins the bridge PATH; same tool-resolution concern as path_append",
    "claude.env": "list-or-dict: dict; injects subprocess env (can leak/alter behavior)",
    "projects": "list-or-dict: per-project map; not addressable as a single editor field",
    "auth.reverse_proxy.trusted_ips": "list-or-dict + auth: IP/CIDR allowlist (list); trust",
    "auth.trusted_proxies": "list-or-dict + auth: X-Forwarded-For peer list (list); a wrong "
    "entry lets a client pick its own login-throttle key",
    "auth.allowed_origins": "list-or-dict + auth: CSRF/WS origin allowlist (list); security",
    "webhooks.urls": "list-or-dict + secret: egress targets (list); may embed secrets",
    "notifications.urls": "list-or-dict + secret: Apprise URLs embed tokens (list+secret)",
    # secret — credential material; never round-trips to the browser.
    "auth.password_hash": "secret: credential; never round-trips to the browser",
    "auth.api_token_hash": "secret: credential hash; write-only / CLI",
    "auth.reverse_proxy.shared_secret": "secret: HMAC key; never round-trips",
    "observability.metrics_token_hash": "secret: bearer-token hash; write-only / CLI",
    # auth — lockout / open-dashboard / auth-bypass / CSRF surface.
    "auth.enabled": "auth: master auth switch; lockout / open-dashboard surface",
    "auth.password_required": "auth: auth gate; lockout surface",
    "auth.allow_unauthenticated_network": "auth: opt-out that opens the dashboard off-loopback",
    "auth.cookie_secure": "auth: session-cookie security flag; auth/cookie surface",
    "auth.session_max_age_seconds": "auth: session lifetime; auth-policy surface",
    "auth.reverse_proxy.enabled": "auth: auth-mode switch; bypass surface",
    "auth.reverse_proxy.user_header": "auth: trusted-identity header; auth-bypass surface",
    "auth.reverse_proxy.shared_secret_header": "auth: HMAC header name; auth surface",
    "auth.reverse_proxy.hmac_window_seconds": "auth: replay window; loosening it weakens auth",
    "auth.reverse_proxy.require_hmac": "auth: turning off drops HMAC → header-only trust",
    # NOTE: clone.* and webhooks.* scalars moved to TIER_B_FIELDS (#978) — editable behind
    # the config_write capability + step-up re-auth. The NON-SECRET clone/webhooks list/map
    # fields (clone.allowed_schemes, clone.allowed_private_cidrs, webhooks.events) also moved
    # to TIER_B (Slice 4, rows/checkbox editors). The SECRET URL lists (webhooks.urls,
    # notifications.urls) and the auth trust lists (allowed_origins, trusted_ips) STAY excluded:
    # the mask-sentinel round-trip is index-anchored (safe for the key-stable env map, unsafe for
    # a reorderable secret list) and token-in-path URLs aren't fully masked. See the list-or-dict
    # entries above.
    # structural + binary-path — TLS material paths; load-validated, mis-set aborts HTTPS boot.
    "tls.cert_file": "structural + binary-path: TLS material path; mis-set aborts HTTPS boot",
    "tls.key_file": "structural + binary-path: TLS key path; security-material path",
    "tls.provision": "structural: TLS provisioning mode; changes cert generation strategy; "
    "file/CLI-managed only (mis-set could switch provisioning mode silently)",
    "tls.hostnames": "structural: SAN list for self-signed cert; triggers cert regen on change; "
    "file/CLI-managed only (changing SANs via the browser would regen the served cert)",
    # config-write — code-executing config-write capability (#347/#687); the single most
    # important invariant is that these NEVER become web-editable. Turning them on from the
    # browser would let a browser session grant itself RCE — file/CLI-managed only.
    "config_write.enabled": "config-write: code-executing capability; file/CLI-managed only, "
    "never web-editable (RCE surface)",
    "config_write.allow_user_scope": "config-write: user-scope second opt-in; file/CLI-managed "
    "only, never web-editable (RCE surface)",
    # login shepherd (#839) — drives a live OAuth login that writes the runtime `claude`
    # account's own credentials. Same invariant as config_write: never web-editable, or a
    # browser session could turn on its own path to rewriting the account's auth state.
    "login_shepherd.enabled": "login-shepherd: drives a live claude-account OAuth login; "
    "file/CLI-managed only, never web-editable (writes the runtime account's credentials)",
    "login_shepherd.allow_setup_token": "login-shepherd: setup-token second opt-in; mints a "
    "long-lived credential the operator copies out, file/CLI-managed only, never "
    "web-editable (same rationale as login_shepherd.enabled)",
    # mcp (#1010) — opt-in that exposes the local-privileged, unauthenticated MCP write tools
    # (spawn/stop/resume bridges). A browser toggle would let a dashboard session widen a
    # separate privileged surface it doesn't otherwise control — file/CLI-managed only.
    "mcp.allow_writes": "mcp-writes: exposes the local-privileged MCP write tools "
    "(spawn/stop/resume); file/CLI-managed only, never web-editable (privileged capability)",
}
_EXCLUDED = frozenset(EXCLUDED_FIELDS)


class ConfigEditError(Exception):
    """Base for config-edit failures (mapped to a 4xx at the route layer)."""


class DisallowedFieldError(ConfigEditError):
    """A requested key is outside the active allowlist (fail-closed: reject, never drop).

    "Active" is Tier-A on the ordinary editor surface and Tier-B on the Advanced one.
    """


class StaleConfigError(ConfigEditError):
    """The on-disk file changed since the editor loaded it (external-edit guard)."""


class ConfigValidationError(ConfigEditError):
    """The merged config failed re-validation (e.g. it would open the dashboard)."""


def file_hash(path: str | Path) -> str:
    """Return a hex SHA-256 of the config file's bytes (the external-edit token)."""
    return hash_bytes(Path(path).read_bytes())


def _get_by_path(obj: Any, dotted: str) -> Any:
    """Resolve a dotted attribute path against a (pydantic) object."""
    cur = obj
    for part in dotted.split("."):
        cur = getattr(cur, part)
    return cur


def _dotted_present(mapping: dict[str, Any], dotted: str) -> bool:
    """Return whether a dotted key is literally present in a nested mapping."""
    cur: Any = mapping
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def _set_by_path(mapping: dict[str, Any], dotted: str, value: Any) -> None:
    """Set a dotted key into a nested mapping, creating intermediate mappings."""
    parts = dotted.split(".")
    cur = mapping
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def editable_values(
    config: ClausterConfig, *, fields: tuple[str, ...] = EDITABLE_FIELDS
) -> dict[str, Any]:
    """Extract the current values for ``fields``, keyed by dotted path.

    Defaults to the Tier-A allowlist; the Tier-B "Advanced" surface passes
    :data:`TIER_B_FIELDS`. Nothing here re-checks ``fields``, so callers must pass an
    allowlist constant — an arbitrary dotted path would be resolved and returned verbatim.

    An unset ``hosted.enabled`` reads as the state it resolves to (TASK-611.5): the
    deprecated ``claustrum.enabled`` decides then, and a switch shown off while Direct
    Sessions run would write ``false`` on the next unrelated save.
    """
    values = {path: _get_by_path(config, path) for path in fields}
    if "hosted.enabled" in values and values["hosted.enabled"] is None:
        values["hosted.enabled"] = config.hosted_enabled
    return values


def editable_values_on_disk(
    path: str | Path, *, fields: tuple[str, ...] = EDITABLE_FIELDS
) -> dict[str, Any] | None:
    """Re-read the allowlisted field values from the on-disk config, or ``None`` if unreadable.

    ``fields`` is Tier-A by default; the Tier-B "Advanced" surface passes
    :data:`TIER_B_FIELDS`. The editor edits the FILE, but a save deliberately does not
    live-reload the running config (a hot-swap is unsafe — the runner and other readers
    hold the startup object). Serving the in-memory config would therefore show STALE values
    after any save until a restart, making a successful save look reverted. Reading
    the file keeps the returned fields consistent with the content ``hash`` (both
    from disk) and reflects what the next restart will load. Returns ``None`` on a
    missing / unparseable / schema-invalid file (e.g. a concurrent external edit) so
    the caller can fall back to the in-memory config instead of failing the request.
    """
    try:
        return editable_values(load_config(path), fields=fields)
    except (OSError, ValueError, ValidationError, YAMLError):
        return None


def disk_state(
    path: str | Path, *, fields: tuple[str, ...] = EDITABLE_FIELDS
) -> tuple[str | None, set[str] | None]:
    """Read the on-disk config file ONCE; return the content hash + the ``fields`` present.

    The editor GET needs both the file's SHA-256 — the optimistic-concurrency token that
    guards a save against a concurrent external edit — and the subset of ``fields``
    *literally* written on disk, used to drop a deprecated row once its key is gone (e.g.
    after ``config reconcile``). Both derive from the same bytes, so read them once.
    ``fields`` is Tier-A by default; the Tier-B "Advanced" surface passes
    :data:`TIER_B_FIELDS`.

    Returns ``(None, None)`` when the file can't be read (fail-open on display: the editor
    still opens on the in-memory fallback, and a save is safely rejected for the missing hash
    until the file returns). The key set alone is ``None`` when the YAML is not a mapping —
    never hide a field we cannot prove is absent. Unlike :func:`editable_values` (the
    schema-defaulted view, where every field always resolves), this inspects the raw mapping
    to learn what the user actually wrote.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None, None
    content_hash = hash_bytes(data)
    try:
        raw = yaml.safe_load(data)
    except YAMLError:
        return content_hash, None
    if not isinstance(raw, dict):
        return content_hash, None
    return content_hash, {field for field in fields if _dotted_present(raw, field)}


def validate_edits(
    raw: dict[str, Any], edits: dict[str, Any], *, allowed: frozenset[str] = _EDITABLE
) -> dict[str, Any]:
    """Merge allowlisted edits onto ``raw`` and re-validate; return the candidate mapping.

    Rejects any key outside ``allowed`` (:class:`DisallowedFieldError`) before merging,
    then constructs :class:`ClausterConfig` so every field + model validator runs (incl.
    the auth fail-closed check). Raises :class:`ConfigValidationError` on failure —
    nothing is written here. ``allowed`` defaults to the Tier-A set; the Tier-B
    "Advanced" write path passes :data:`_TIER_B` so the two allowlists never mix.
    """
    disallowed = [k for k in edits if k not in allowed]
    if disallowed:
        raise DisallowedFieldError(", ".join(sorted(disallowed)))
    candidate = copy.deepcopy(raw)
    for path, value in edits.items():
        _set_by_path(candidate, path, value)
    try:
        ClausterConfig.model_validate(candidate)
    except ValidationError as exc:
        raise ConfigValidationError(_friendly_validation_message(exc)) from exc
    return candidate


#: Shortest input :func:`_mask_echoed_input` will treat as a credential. Below it, the value
#: is not worth protecting and the cost is severe: the needle is a substring, so a rejected
#: ``a`` rewrote every ``a`` in ``api_token_hash must be a 64-character lowercase hex string``
#: — re-creating, for short values, the destroyed-diagnostic bug the identity mask replaced.
#: Chosen to clear the longest word in Clauster's own static validator messages
#: (``characters``), and to sit far below any credential the config accepts.
_MIN_MASKABLE_INPUT = 12


def _is_word_char(char: str) -> bool:
    r"""Whether ``char`` is what ``\\w`` matches, so a lookaround around it is meaningful."""
    return char.isalnum() or char == "_"


def _str_leaves(value: object) -> list[str]:
    r"""Return every non-empty string leaf in ``value``, walking lists/tuples/dicts.

    pydantic reports ``input`` as the WHOLE container for a list- or dict-valued field while
    the message quotes one element — ``trusted_ips: ['…']`` -> ``'…' does not appear to be an
    IPv4 or IPv6 network``. A bare ``isinstance(str)`` check therefore disarmed the mask on
    exactly the shape a future secret-bearing list would take.

    **Iterative, with a ``seen`` id-set, for the two reasons
    :func:`config_write._is_self_referential` already records** — this walks the raw output of
    ``yaml.safe_load`` on an operator's file, so it inherits both of that seam's hazards:

    * ``safe_load`` builds a genuinely self-referential structure for a recursive alias
      (``auth: &a\\n  self: *a``) without complaint. A recursive walk never terminated:
      ``clauster doctor`` tracebacked and `/api/doctor` answered 500 — turning the leak this
      module exists to close into a crash on the same input (#1395).
    * Without ``seen`` the walk is O(*paths*), not O(nodes), which an alias pyramid turns
      exponential. Measured on the recursive version: a 542-byte config took 16.9 s inside
      ``run_doctor``, and each added level doubled it.

    Dict keys are not walked, for the same reason as that function: ``safe_load`` builds keys
    only from hashable scalars, so a key cannot be a container.
    """
    out: list[str] = []
    stack: list[Any] = [value]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if node:
                out.append(node)
            continue
        if not isinstance(node, dict | list | tuple):
            continue
        if id(node) in seen:
            continue  # a cycle, or a diamond already collected: re-walking is the blow-up
        seen.add(id(node))
        stack.extend(node.values() if isinstance(node, dict) else node)
    return out


def _mask_echoed_input(loc: str, msg: str, raw_input: object) -> str:
    """Mask the rejected value inside ``msg``, but only under a secret-shaped field path.

    A validator's own message is free to quote what it rejected, and dropping pydantic's
    ``input_value=`` cannot reach that. So the value is masked here **by identity**: pydantic
    hands us the exact input, and each string leaf of it is replaced where it occurs in
    ``msg`` as a whole token. Nothing is guessed, and a message that does not quote its input
    comes back untouched.

    Three earlier shapes were tried and are recorded so they are not tried again:

    * :func:`redact_secret_lines` over the whole ``f"{loc}: {msg}"`` line. It is *key*
      anchored — it masks everything after a secret-shaped key — so a static message on a
      secret-shaped field was destroyed rather than trimmed. ``_SECRET_KEY_RE`` matches the
      bare word ``auth``, so ``auth.reverse_proxy: … Pin the proxy's IP/CIDR in trusted_ips``
      became eight asterisks, and ``doctor`` lost the whole auth block (#1395).
    * Gating that by pydantic error *type*. It restored pydantic-authored reasons but not
      Clauster's own, whose validators raise ``value_error`` with deliberately static text
      (``api_token_hash must be a 64-character lowercase hex string``) — the exact message an
      operator who pasted a truncated token needs.
    * An unbounded ``str.replace``. See :data:`_MIN_MASKABLE_INPUT`: a one-character input
      shredded that same message. The whole-token bound is the second half of that fix — it
      stops a value matching *inside* a longer word.

    Four limits, stated rather than implied:

    * ``loc`` gates the mask because over-masking has a cost: nearly every Clauster validator
      that quotes its input quotes a **path** (``projects_root does not exist: /srv/x``), and
      the path is the diagnosis. So a credential under a field whose path is not
      secret-shaped is not covered here.
    * The match is **verbatim**. A validator that normalizes before quoting (``v.strip()``,
      ``v.lower()``) defeats it. That is the price of not guessing; the standing rule for this
      seam is still "do not write a message that carries a value", and this is the net under
      it, not a licence.
    * Only ``str`` leaves are needles, so a credential YAML resolved to another type
      (``auth.token: 123456789012`` -> ``int``, or a ``!!set`` member) is invisible here.
    * :data:`_MIN_MASKABLE_INPUT` is a floor, so a credential shorter than it is not masked.
      ``auth.reverse_proxy.shared_secret`` is the one secret field with no length-forcing
      validator, so an 8-character shared secret would sit below it.
    * Only ``msg`` is masked. :func:`_friendly_validation_message` emits ``loc`` verbatim,
      and for the three dict-valued fields (``claude.env``, ``projects``,
      ``webhooks.events``) its last segment is an operator-supplied KEY, not a Clauster
      field name. Keys, never values — pydantic's message for those quotes nothing.

    :func:`_friendly_validation_message` additionally runs the value-shaped passes
    (``${…}`` interpolations, ``scheme://user@host`` credentials) on every part. Those are
    ``loc``-independent and cannot touch a static message, so they need no gate.
    """
    # The cheap gate FIRST: it decides the same answer without walking a structure that came
    # from an operator's file, so an ordinary field never pays for the walk at all.
    if not _SECRET_KEY_RE.search(loc):
        return msg
    # Longest first. A shorter needle that is a boundary-aligned suffix of a longer one would
    # otherwise consume its tail and leave the longer one's prefix standing in the message.
    needles = sorted(
        (n for n in _str_leaves(raw_input) if len(n) >= _MIN_MASKABLE_INPUT), key=len, reverse=True
    )
    for needle in needles:
        # `\b` semantics, applied per EDGE: a lookaround only makes sense where the needle's
        # own edge character is a word character. Emitting `(?<!\w)` unconditionally refused
        # to mask `/var/run/secret-token-x` whenever a word character preceded the slash —
        # the value then printed verbatim, which is the failure direction that matters.
        behind = r"(?<!\w)" if _is_word_char(needle[0]) else ""
        ahead = r"(?!\w)" if _is_word_char(needle[-1]) else ""
        msg = re.sub(rf"{behind}{re.escape(needle)}{ahead}", REDACTION_SENTINEL, msg)
    return msg


def _friendly_validation_message(exc: ValidationError) -> str:
    """Compress a pydantic ``ValidationError`` into operator-facing per-field lines.

    ``str(exc)`` leaks the internal model name, pydantic type internals, and a docs
    URL ("1 validation error for ClausterConfig … [type=value_error, input_value=…]
    … https://errors.pydantic.dev/…") — none of it actionable in the dashboard
    banner (#1034). Render one ``field.path: reason`` line per error instead; the
    full exception still reaches the log via the ``from exc`` chain.

    Dropping ``input_value=`` is the load-bearing part, not a tidy-up: it carries the
    rejected value, and for a *missing-field* error that value is the whole parsed mapping.
    ``ops.run_doctor`` renders a broken ``clauster.yml`` through here, and its result reaches
    `/api/doctor` (#1395). ``include_input`` stays **on** only so :func:`_mask_echoed_input`
    can use the value as a needle; it is never emitted.
    """
    parts: list[str] = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(piece) for piece in err.get("loc", ()))
        msg = err.get("msg") or "invalid value"
        # pydantic prefixes custom-validator failures with "Value error, " — noise here.
        msg = msg.removeprefix("Value error, ")
        msg = _mask_echoed_input(loc, msg, err.get("input"))
        part = f"{loc}: {msg}" if loc else msg
        # The two VALUE-shaped passes `redact_secret_lines` also ran. They were dropped
        # together with its key-anchored pass, which is what had to go; these two did not.
        # Both are loc-independent (a credentialed URL under `notifications.urls` has a loc
        # `_SECRET_KEY_RE` never matches) and neither can touch a static message, so they run
        # unconditionally rather than behind the `_mask_echoed_input` gate.
        part = _mask_interps(part, REDACTION_SENTINEL)
        parts.append(_mask_url_creds(part, f"{REDACTION_SENTINEL}@"))
    return "; ".join(parts) or "validation failed"


def _resolve_field_info(path: str) -> Any:
    """Resolve the pydantic ``FieldInfo`` for a dotted editable path."""
    model: Any = ClausterConfig
    parts = path.split(".")
    for part in parts[:-1]:
        model = model.model_fields[part].annotation
    return model.model_fields[parts[-1]]


def _classify(annotation: Any) -> tuple[str, list[str] | None]:
    """Map a field annotation to a UI control type + enum choices (if any)."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        non_none = [a for a in get_args(annotation) if a is not type(None)]
        if len(non_none) == 1:
            return _classify(non_none[0])
    if origin is Literal:
        return "enum", [str(a) for a in get_args(annotation)]
    if origin is list:  # list[str] -> a rows editor (Slice 4)
        return "list", None
    if origin is dict:  # dict[str, bool] -> a fixed-key checkbox map (Slice 4)
        return "map", None
    if annotation is bool:  # bool before int (bool is an int subclass)
        return "bool", None
    if annotation is int:
        return "int", None
    if annotation is float:
        return "float", None
    return "str", None


def _list_item_kind(annotation: Any) -> str:
    """Return the UI control type for a list field's ELEMENTS (e.g. ``list[str]`` -> "str").

    Unwraps a single-member ``Optional`` first (mirrors :func:`_classify`), so a future
    ``list[str] | None`` field reports "str" rather than the outer "list".
    """
    if get_origin(annotation) in (Union, types.UnionType):
        non_none = [a for a in get_args(annotation) if a is not type(None)]
        if len(non_none) == 1:
            annotation = non_none[0]
    item_args = get_args(annotation)
    kind, _ = _classify(item_args[0]) if item_args else ("str", None)
    return kind


# Human section names (raw key -> heading), in display order.
# The empty-string section is the home for top-level (un-prefixed) scalar fields such as
# `log_format`: `field_specs` yields section="" for a path with no dot, so without this entry
# the UI would group it under a blank heading (``_humanize("") == ""``). "General" gives those
# top-level operational scalars a real heading.
SECTION_LABELS: dict[str, str] = {
    "": "General",
    "claude": "Claude",
    "instance_defaults": "Instance defaults",
    "hosted": "Direct Sessions",
    "claustrum": "claustrum (deprecated)",
    "logs": "Logs",
    "reaper": "Reaper",
    "usage": "Usage",
    "metrics": "Metrics",
    "observability": "Observability",
    "notifications": "Notifications",
}

# Human field labels (the raw key is still shown as subtext for cross-reference).
FIELD_LABELS: dict[str, str] = {
    "log_format": "Application log format",
    "claude.min_version": "Minimum Claude version",
    "claude.agents_json_poll_interval_seconds": "Liveness poll interval",
    "claude.startup_grace_seconds": "Startup grace period",
    "claude.auto_enable_remote_control": "Auto-acknowledge remote control",
    "claude.resume_recap": "Recap prior transcript on restart",
    "claude.resume_recap_max_chars": "Recap size limit",
    "claude.launch_mode": "Launch mode for new bridges",
    "claude.pty_screen_enabled": "Live Interactive Session terminal view",
    "instance_defaults.spawn_mode": "Where new sessions run",
    "instance_defaults.permission_mode": "Default permission mode",
    "instance_defaults.verbose": "Verbose bridge logging",
    "instance_defaults.allow_force_restart": "Force restart button",
    "instance_defaults.session_name_prefix": "Session name prefix",
    "instance_defaults.capacity": "Sessions per Server Mode bridge",
    "instance_defaults.max_bridges": "Max concurrent bridges",
    "hosted.enabled": "Enable Direct Sessions",
    "claustrum.enabled": "Enable Direct Sessions (deprecated key)",
    "claustrum.socket_path": "Daemon socket path",
    "claustrum.spawn_timeout_seconds": "Daemon spawn timeout",
    "claustrum.keep_children": "Keep sessions on daemon restart",
    "claustrum.request_timeout_seconds": "Daemon request timeout",
    "logs.bridge_log_max_size_mb": "Per-bridge log rotation size",
    "logs.keep_rotated": "Rotated logs to keep",
    "logs.stderr_log_max_size_mb": "Bridge stdout/stderr log size cap",
    "logs.redact_session_url": "Redact session URL in logs",
    "logs.strip_ansi_in_stream": "Strip ANSI colours in stream",
    "logs.retention_max_age_days": "Bridge-log retention (max age)",
    "logs.retention_max_files": "Bridge-log retention (max sets)",
    "logs.retention_max_total_mb": "Bridge-log retention (max total size)",
    "reaper.ui_enabled": "Show ghost-environment reaper",
    "usage.mode": "Usage badge mode",
    "usage.currency": "Currency code",
    "usage.currency_symbol": "Currency symbol",
    "usage.fx_rate": "Currency conversion rate",
    "usage.token_total_includes_cache": "Count cache tokens in totals",
    "usage.show_cost": "Show cost (deprecated)",
    "metrics.enabled": "Enable metrics line",
    "metrics.normalize_cpu": "Normalize CPU to host cores",
    "metrics.show_disk": "Show disk read/write rate",
    "metrics.sample_interval_seconds": "Metrics sampling window",
    "metrics.poll_seconds": "Metrics refresh interval",
    "observability.prometheus_enabled": "Enable /metrics endpoint",
    "notifications.enabled": "Enable outbound notifications",
    "notifications.browser_enabled": "Enable browser notifications",
    "notifications.notify_on_crash": "Notify on unexpected crash",
    "notifications.notify_on_ready": "Notify when a bridge is ready",
    "notifications.notify_on_stop": "Notify when a bridge is stopped",
    "notifications.notify_on_permission": "Notify when permission is needed",
    "notifications.notify_on_session_end": "Notify when a session ends",
    "notifications.notify_on_reconnect_failed": "Notify when reconnect fails",
    "notifications.notify_on_task_limit": "Notify when a bridge hits its task limit",
    "clone.allowed_schemes": "Allowed clone URL schemes",
    "clone.allowed_private_cidrs": "Allowed private CIDRs",
    "webhooks.events": "Lifecycle events emitted",
}

# Unit affix shown beside numeric controls.
FIELD_UNITS: dict[str, str] = {
    "claude.agents_json_poll_interval_seconds": "seconds",
    "claude.startup_grace_seconds": "seconds",
    "claude.resume_recap_max_chars": "characters",
    "claustrum.spawn_timeout_seconds": "seconds",
    "claustrum.request_timeout_seconds": "seconds",
    "logs.bridge_log_max_size_mb": "MB",
    "logs.stderr_log_max_size_mb": "MB",
    "logs.retention_max_age_days": "days",
    "logs.retention_max_total_mb": "MB",
    "metrics.sample_interval_seconds": "seconds",
    "metrics.poll_seconds": "seconds",
}

# Placeholder copy for optional fields that read as blank when unset.
FIELD_PLACEHOLDERS: dict[str, str] = {
    "instance_defaults.session_name_prefix": "Unset — uses a generated name",
    "instance_defaults.max_bridges": "Unset — no limit",
    "claustrum.socket_path": "Unset — defaults to <state_dir>/claustrum/daemon.sock",
    "usage.currency_symbol": "Unset — defaults to $",
    "clone.allowed_schemes": "e.g. https",
    "clone.allowed_private_cidrs": "e.g. 192.168.1.0/24",
}

# Fixed-key boolean maps rendered as a checkbox-per-key editor (Slice 4). Maps a dotted path
# to the ordered event keys the editor offers; a key ABSENT from the stored map takes its
# per-key default (mirrors WebhooksConfig.event_enabled's absent-key policy — the original
# bridge four default ON, the #432 three and `task-limit` default OFF). Order is the documented
# taxonomy, not the (unordered) frozenset; the default is DERIVED from the config on-set so
# this stays single-source with config.py. Only paths listed here render as a checkbox map.
_WEBHOOK_EVENT_ORDER: tuple[str, ...] = (
    "spawn",
    "ready",
    "stop",
    "crash",
    "bg-settled",
    "permission-needed",
    "clone-done",
    "task-limit",
)
FIELD_MAP_KEYS: dict[str, tuple[tuple[str, bool], ...]] = {
    "webhooks.events": tuple(
        (event, event in _WEBHOOK_DEFAULT_ON_EVENTS) for event in _WEBHOOK_EVENT_ORDER
    ),
}

# Child field -> master switch: the child is disabled in the UI when the master is off.
FIELD_DEPENDS: dict[str, str] = {
    "claude.resume_recap_max_chars": "claude.resume_recap",
    "claustrum.socket_path": "hosted.enabled",
    "claustrum.spawn_timeout_seconds": "hosted.enabled",
    "claustrum.keep_children": "hosted.enabled",
    "claustrum.request_timeout_seconds": "hosted.enabled",
    "metrics.normalize_cpu": "metrics.enabled",
    "metrics.show_disk": "metrics.enabled",
    "metrics.sample_interval_seconds": "metrics.enabled",
    "metrics.poll_seconds": "metrics.enabled",
}

# Child field -> masters where the child is editable if ANY master is on. The per-event
# notify_on_* toggles drive BOTH the outbound (Apprise) and browser channels, so they must
# stay editable when EITHER channel is on — gating them on the outbound switch alone greyed
# them out for a browser-only user (browser_enabled=true, enabled=false) even though the
# browser channel reads them.
_NOTIFY_CHANNELS = ("notifications.enabled", "notifications.browser_enabled")
FIELD_DEPENDS_ANY: dict[str, tuple[str, ...]] = {
    "notifications.notify_on_crash": _NOTIFY_CHANNELS,
    "notifications.notify_on_ready": _NOTIFY_CHANNELS,
    "notifications.notify_on_stop": _NOTIFY_CHANNELS,
    "notifications.notify_on_permission": _NOTIFY_CHANNELS,
    "notifications.notify_on_session_end": _NOTIFY_CHANNELS,
    "notifications.notify_on_reconnect_failed": _NOTIFY_CHANNELS,
    "notifications.notify_on_task_limit": _NOTIFY_CHANNELS,
}

# Child -> (master field, the master VALUE that enables the child). Unlike FIELD_DEPENDS
# (boolean master: the child is disabled when the master is falsy), the child here is disabled
# unless the master EQUALS this value — for genuinely enum-gated fields.
#
# Currently EMPTY. The only entry (recap value-gated on launch_mode == "standard", added in
# #548) was removed in #586: launch mode is chosen PER-SPAWN, so locking the recap toggle to
# the config *default* launch mode was wrong (and rendered stale-disabled on first load). Recap
# is now always editable with an informational note instead (see FIELD_DESCRIPTIONS). The
# mechanism is kept for any future field that is genuinely gated on a specific master value.
FIELD_DEPENDS_VALUE: dict[str, tuple[str, str]] = {}

# Fields kept only for back-compat — the API marks them deprecated (and the UI points at the
# replacement) instead of surfacing the raw Pydantic deprecation docstring.
DEPRECATED_FIELDS: frozenset[str] = frozenset({"usage.show_cost", "claustrum.enabled"})

# Plain-text UI description overrides, keyed by dotted path. Used where the model's own
# description is raw markdown unsuitable for the panel (e.g. a deprecation note).
FIELD_DESCRIPTIONS: dict[str, str] = {
    "log_format": (
        "Application log format. `text` (default) is the human single-line format; `json` "
        "emits one structured JSON object per record. Both modes redact session URLs / bearer "
        "ids before the line is written. Logging is configured once at startup — restart "
        "clauster for a change to take effect."
    ),
    "claude.resume_recap": (
        "Applies to Server Mode (standard) bridges only — Interactive Session (pty) bridges "
        "resume natively (via --continue), so recap does nothing for a pty launch. Opt-in: "
        "installs a SessionStart hook in the runtime user's ~/.claude/settings.json that recaps "
        "the most recent prior transcript for the cwd into a restarted Server Mode bridge (edits "
        "the user's Claude settings and injects prior turns)."
    ),
    "hosted.enabled": (
        "Turns Direct Sessions on or off. When this is not set, the deprecated "
        "claustrum.enabled switch decides. The transport is hosted.transport in clauster.yml: "
        "the stream keeper on Linux and macOS unless you set it. Takes effect after a Clauster "
        "restart."
    ),
    "claustrum.enabled": (
        "Deprecated. Use “Enable Direct Sessions” (hosted.enabled). This switch applies only "
        "when hosted.enabled is not set."
    ),
    "usage.show_cost": (
        "Deprecated. Use “Usage badge mode” → Off to hide the badge; usage.mode now takes "
        "precedence and show_cost only applies when mode is unset."
    ),
    "instance_defaults.allow_force_restart": (
        "Applies to Server Mode (standard) bridges only. Shows a Force restart button that "
        "archives the bridge's cloud environment, deletes its bridge pointer and starts it "
        "again with --no-create-session-in-dir. Every session in the old environment ends. "
        "Plain Restart is unchanged. Takes effect after a Clauster restart."
    ),
    "instance_defaults.verbose": (
        "Applies to Server Mode (standard) `claude remote-control` bridges only (every spawn "
        "mode — same-dir/worktree/session); the Interactive Session (pty) bridge runs under a "
        "PTY keeper and is never passed --verbose. Adds --verbose to the spawned "
        "`claude remote-control` process so "
        "it logs detailed connection/session events (useful for diagnosing intermittent "
        "bridge disconnects). Takes effect on the next bridge start."
    ),
    "claude.pty_screen_enabled": (
        "Applies to Interactive Session (pty / true-resume) bridges only — Server Mode "
        "(standard) bridges have no PTY to render. "
        "Publishes a redacted, read-only render of the bridge's live terminal for the dashboard's "
        "live-terminal view. Needs the optional pyte dependency (pip install 'clauster[pty]'); "
        "without it the feature stays dormant. Not available on the standalone binary — pyte is "
        "LGPL and not bundled, and can't be side-loaded into it; run clauster from a pip/uv "
        "install with the [pty] extra to use the live view. The render is best-effort "
        "secret-redacted, so treat the live view as auth-gated, not secret-proof. It also "
        "masks a real identifier welded onto the word before it. An ordinary name stays "
        "readable, and a welded secret stays visible on this view. Takes effect on the next "
        "start."
    ),
}

# Human labels for enum option VALUES (the saved value is unchanged). Lets the editor show the
# same friendly wording as the "Run Claude here" launch dropdown instead of bare enum tokens.
# Keyed by field path -> {value: label}.
FIELD_CHOICE_LABELS: dict[str, dict[str, str]] = {
    "log_format": {
        "text": "Human text (single line)",
        "json": "Structured JSON",
    },
    # Derived from the canonical permission-label map (#685) — the launch <select>,
    # the JS permLabel()/permissionEffect() helpers, and this editor all read the same
    # source. The picker uses the "long" form; never a hand-maintained copy.
    "instance_defaults.permission_mode": {
        mode: labels["long"] for mode, labels in PERMISSION_LABELS.items()
    },
    "claude.launch_mode": {
        "standard": "Server Mode (multi-session bridge)",
        "pty": "Interactive Session (single-session, true-resume)",
    },
    "instance_defaults.spawn_mode": {
        "same-dir": "Same directory",
        "worktree": "Git worktree",
        "session": "Fresh session",
    },
    "usage.mode": {
        "cost": "Cost ($)",
        "tokens": "Tokens",
        "off": "Off",
    },
}


def _humanize(key: str) -> str:
    """Fallback label for a raw field key (``foo_bar`` -> ``Foo bar``)."""
    return key.replace("_", " ").capitalize()


def _constraints(info: Any) -> dict[str, Any]:
    """Extract numeric bounds from a field's annotated-type metadata.

    An inclusive ``ge``/``le`` sets ``min``/``max``. An EXCLUSIVE ``gt``/``lt`` sets those
    too **and** ``exclusive_min``/``exclusive_max``, because the two answer different
    questions. ``min``/``max`` are what an ``<input type="number">`` can express, and HTML
    defines them as inclusive; ``exclusive_*`` is the real contract, which the dashboard
    checks before it sends a save. Emitting only the first is what made
    ``claude.startup_grace_seconds`` (``gt=0``) advertise ``min: 0``, accept ``0``, and then
    422 on re-validation — the control calling valid exactly the value the server rejects.

    ⚠️ Neither key is ENFORCED by the browser. The dashboard saves with ``fetch``, not a
    form submit, and never calls ``checkValidity()``, so ``min``/``max`` only bound the
    spinner arrows and advertise the range — a typed out-of-range value is sent regardless.
    The client-side gate (``_numericBoundError``) is what actually refuses one, and it reads
    BOTH pairs: ``exclusive_*`` where the bound excludes its endpoint, ``min``/``max``
    everywhere else. So do not "simplify" by dropping either — ``min``/``max`` is the only
    bound most fields have, and ``exclusive_*`` is the only thing distinguishing "at least
    0" from "more than 0".

    Today every exclusive bound in the model is ``gt=0`` on a **float** (``step="any"``),
    so there is no next-representable value to pre-adjust ``min`` to — pre-adjusting is
    only exact for integers, which is why the distinct key is the general answer.
    """
    out: dict[str, Any] = {}
    for meta in info.metadata:
        if isinstance(meta, at.Ge):
            out["min"] = meta.ge
        elif isinstance(meta, at.Gt):
            out["min"] = meta.gt
            out["exclusive_min"] = meta.gt
        elif isinstance(meta, at.Le):
            out["max"] = meta.le
        elif isinstance(meta, at.Lt):
            out["max"] = meta.lt
            out["exclusive_max"] = meta.lt
    return out


def field_dep_status(config: ClausterConfig) -> dict[str, dict[str, Any]]:
    """Runtime-consistent availability of the optional dependency behind each dep-gated switch.

    A feature switch whose dependency isn't installed can't do anything if flipped on, so the
    editor annotates (and prevents enabling) it — "Requires <dep>" (#1016). Resolution uses the
    SAME machinery the runtime/doctor use — :func:`deps.resolve_effective_binary` for the
    claustrum binary (honoring ``config.claustrum.binary``, #1013) and :func:`deps.probe` for the
    pip extras — so a switch is never greyed out for a dependency that is present. Returns only the
    switches that have an optional dep, each as ``{available, hint}``.
    """
    from . import deps

    # Reflect what the (frozen) binary will actually import: a side-installed extra only counts
    # once its deps dir is on sys.path, exactly as `doctor` primes it before probing (#933).
    deps.add_deps_dir_to_sys_path(config.state_dir)
    default_binary = type(config.claustrum).model_fields["binary"].default
    claustrum_ok = (
        deps.resolve_effective_binary(
            "claustrum", config.claustrum.binary, default_binary, config.state_dir
        )
        is not None
    )
    return {
        "claustrum.enabled": {
            "available": claustrum_ok,
            "hint": "Needs the claustrum binary — run `clauster deps install claustrum` first.",
        },
        "notifications.enabled": {
            "available": deps.probe(deps.by_key("apprise")),
            "hint": f"Needs the apprise dependency — {deps.install_hint(deps.by_key('apprise'))}.",
        },
        "claude.pty_screen_enabled": {
            "available": deps.probe(deps.by_key("pyte")),
            "hint": f"Needs the pyte dependency — {deps.install_hint(deps.by_key('pyte'))}.",
        },
    }


def field_specs(
    present: set[str] | None = None,
    *,
    fields: tuple[str, ...] = EDITABLE_FIELDS,
    config: ClausterConfig | None = None,
) -> dict[str, dict[str, Any]]:
    """Return rich per-field UI metadata for the editor (label, help, control, bounds).

    Defaults to the Tier-A allowlist; the Tier-B "Advanced" surface passes
    :data:`TIER_B_FIELDS`. ``present`` is the set of dotted keys literally on disk (from
    :func:`disk_state`). A deprecated field whose key is ABSENT from ``present`` is flagged
    ``hidden`` so the editor can drop its row — a key the user already removed (e.g. via
    ``config reconcile``) no longer renders as a flagged-deprecated field. When ``present``
    is ``None`` (the file could not be read) nothing is hidden: fail-open on display, never
    drop a field we cannot prove is absent.

    When ``config`` is given, a dep-gated switch (:func:`field_dep_status`) also carries a
    ``dep_status`` (``{available, hint}``) so the editor can annotate + prevent enabling a
    feature whose optional dependency is missing (#1016).
    """
    dep_status = field_dep_status(config) if config is not None else {}
    hidden = _hidden_for(config)
    old_switch_on_disk = present is not None and "claustrum.enabled" in present
    specs: dict[str, dict[str, Any]] = {}
    for path in fields:
        section, key = path.split(".", 1) if "." in path else ("", path)
        info = _resolve_field_info(path)
        kind, choices = _classify(info.annotation)
        default = info.default
        dep_value = FIELD_DEPENDS_VALUE.get(path)
        spec: dict[str, Any] = {
            "key": key,
            "section": section,
            "section_label": SECTION_LABELS.get(section, _humanize(section)),
            "label": FIELD_LABELS.get(path, _humanize(key)),
            "type": kind,
            "choices": choices,
            "choice_labels": FIELD_CHOICE_LABELS.get(path),
            "description": FIELD_DESCRIPTIONS.get(path, info.description or ""),
            "unit": FIELD_UNITS.get(path),
            "placeholder": FIELD_PLACEHOLDERS.get(path),
            "depends_on": FIELD_DEPENDS.get(path) or (dep_value[0] if dep_value else None),
            "depends_on_value": dep_value[1] if dep_value else None,
            "depends_on_any": list(FIELD_DEPENDS_ANY.get(path, ())) or None,
            "deprecated": path in DEPRECATED_FIELDS,
            "hidden": path in hidden
            or (path in DEPRECATED_FIELDS and present is not None and path not in present),
            "default": default if isinstance(default, (str, int, float, bool)) else None,
            # A list/map renders a multi-control GROUP with no single `for=` target, so the UI
            # captions it with a plain element (not an orphan <label for>). Scalars stay labelled.
            "is_group": kind in ("list", "map"),
        }
        if kind in ("int", "float"):
            spec.update(_constraints(info))
            spec["step"] = 1 if kind == "int" else "any"
        elif kind == "list":
            # The element control type (str today) so the rows editor knows what to render.
            spec["item_type"] = _list_item_kind(info.annotation)
        elif kind == "map":
            # Fixed-key boolean maps expose their ordered keys + per-key defaults; a map with
            # no registered key set has no safe checkbox rendering, so leave map_keys absent.
            registered = FIELD_MAP_KEYS.get(path)
            if registered is not None:
                spec["map_keys"] = [{"key": k, "default": d} for k, d in registered]
        if path in dep_status:
            spec["dep_status"] = dep_status[path]
        if path == "hosted.enabled" and old_switch_on_disk and config is not None:
            spec["description"] += _OLD_SWITCH_NOTE
        specs[path] = spec
    return specs


# The claustrum daemon fields matter only while claustrum runs Direct Sessions (TASK-628).
_CLAUSTRUM_DAEMON_FIELDS: frozenset[str] = frozenset(
    {
        "claustrum.socket_path",
        "claustrum.spawn_timeout_seconds",
        "claustrum.keep_children",
        "claustrum.request_timeout_seconds",
    }
)

_OLD_SWITCH_NOTE = (
    " Your configuration file still has the old claustrum.enabled switch. The next save in "
    "this editor writes its value here and deletes the old switch, so Direct Sessions stay "
    "on or off as they are now."
)


def _hidden_for(config: ClausterConfig | None) -> frozenset[str]:
    """Return the claustrum fields the editor hides for ``config`` (TASK-628).

    With a config, the editor shows one Direct Sessions switch (``hosted.enabled``) and
    never the deprecated ``claustrum.enabled`` beside it: a save moves the old key's value
    to the new switch (:func:`migrate_claustrum_enabled`). The daemon fields are hidden
    too unless claustrum is the selected transport. Without a config nothing is hidden.
    """
    if config is None:
        return frozenset()
    if config.hosted_transport == "claustrum":
        return frozenset({"claustrum.enabled"})
    return _CLAUSTRUM_DAEMON_FIELDS | {"claustrum.enabled"}


def migrate_claustrum_enabled(raw: Any, edits: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Move the deprecated ``claustrum.enabled`` switch to ``hosted.enabled`` on a save.

    Returns the edits to write and the keys to remove. When the file or ``edits`` holds
    ``claustrum.enabled``, it is removed, and its value goes to ``hosted.enabled`` unless
    that switch is already set on disk or in ``edits``. An unset ``hosted.enabled`` defers
    to the old switch, so the move keeps Direct Sessions on or off as they were. A file
    without the old switch is returned unchanged (TASK-628).
    """
    raw = raw if isinstance(raw, dict) else {}
    claustrum = raw.get("claustrum")
    on_disk = isinstance(claustrum, dict) and "enabled" in claustrum
    if not on_disk and "claustrum.enabled" not in edits:
        return edits, []
    edits = dict(edits)
    value = edits.pop("claustrum.enabled", claustrum["enabled"] if on_disk else None)
    hosted = raw.get("hosted")
    hosted_set = isinstance(hosted, dict) and hosted.get("enabled") is not None
    if "hosted.enabled" not in edits and not hosted_set:
        edits["hosted.enabled"] = value
    return edits, ["claustrum.enabled"]
