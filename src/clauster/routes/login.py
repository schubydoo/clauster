"""Session auth and dashboard-driven login-shepherd routes (#1156).

These routes back the browser's authentication surface: the login page and its
password submit, logout (which revokes every outstanding cookie by bumping the
session epoch), the Tier-B step-up re-auth, the lightweight login-status badge, and
the ``/api/login-shepherd/*`` flow that drives a ``claude auth login`` /
``setup-token`` from the dashboard.

The auth posture is unchanged by the move. The signing serializers, the password
hasher, the failed-login throttle, and the ``_cookie_secure`` decision all stay
built in ``create_app`` (the ``security_headers`` middleware and ``_authenticate`` /
``require_elevated`` closures still read them), and are published on ``app.state`` and
injected here through :mod:`clauster.dependencies` so no auth logic changes. ``/login``
stays public (``_is_public``) and ``/login`` + ``/logout`` stay in ``_UI_ONLY_ROUTES``
-- a byte-identical move keeps both. ``/logout`` mutates ``app.state.session_epoch``
directly through its ``Request`` because that scalar is written, not read. The
login-shepherd routes are opt-in (``login_shepherd.enabled``, plus the independent
``allow_setup_token`` for the higher-risk mode) and fail closed with an
invisible-surface 404 when disabled.
"""

from __future__ import annotations

import asyncio
import ipaddress
from typing import TYPE_CHECKING, NamedTuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import auth, login_shepherd
from ..dependencies import (
    AuthenticateDep,
    ConfigDep,
    CookieNamesDep,
    CookieSecureDep,
    ElevationSerializerDep,
    LoginSerializerDep,
    LoginShepherdDep,
    LoginStatusCacheDep,
    LoginThrottleDep,
    PasswordHasherDep,
    RenderDep,
)

if TYPE_CHECKING:
    from ..config import ClausterConfig

router = APIRouter()


def _forwarded_throttle_key(client: str) -> str:
    """Return the throttle key for a forwarded client: an IPv4 address, or an IPv6 /64.

    One IPv6 host usually holds a whole /64, so a per-address key would give it a fresh
    login budget per address. Before ``auth.trusted_proxies`` (TASK-594), proxied failures
    all fed the shared global backoff; keying on the /64 keeps that client from rotating
    past its own lock. ``client`` is already a canonical address from
    :func:`auth.forwarded_client_ip`.
    """
    addr = ipaddress.ip_address(client)
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return client


class _ThrottleKey(NamedTuple):
    """The login-throttle key and how :class:`auth.LoginThrottle` applies it."""

    key: str | None
    shared: bool  # per-key lock skipped: only the global backoff applies
    global_backoff: bool  # also counted toward and checked against the global ceiling


def _throttle_key(config: ClausterConfig, request: Request) -> _ThrottleKey:
    """Return the login-throttle key, whether it is shared, and whether it is global too."""
    # Behind a trusted reverse proxy every login shares the
    # proxy's socket IP, so a per-IP limiter becomes global (one attacker locks
    # everyone out). Key on the proxy-asserted user instead — but ONLY when the
    # X-Proxy-Auth HMAC validates that user (the same gate _authenticate uses).
    # The user_header alone is forgeable by any client that can reach a trusted
    # IP, so trusting it bare would let an attacker mint a fresh per-key login
    # budget per fabricated username and evade the limiter entirely. When no
    # HMAC-verified user is present, fall back to the shared proxy IP: mark it
    # shared=True so the per-key hard lock is skipped and only the global backoff
    # applies. In header-only forward-auth mode (#367, require_hmac=False) the
    # user_header is unsigned and therefore forgeable, so we NEVER key on it — the
    # `require_hmac` gate below makes a per-user key structurally unreachable in that
    # mode (verify_proxy_hmac would already fail with no secret, but the explicit gate
    # is defense-in-depth so a future change to the HMAC helper can't reopen the hole).
    #
    # Between the two (TASK-594): when the socket peer is in `auth.trusted_proxies`, key on
    # the client IP that proxy reports in X-Forwarded-For, per client (shared=False). It
    # ALSO keeps global_backoff=True: a forwarded failure still counts toward the global
    # ceiling every proxied attempt hit before, so rotating source addresses behind the
    # proxy cannot escape it. The header is read ONLY from such a peer, so a forged one from
    # any other peer is ignored and the key stays the socket IP. A trusted-proxy peer with
    # no usable header keeps the shared path: every client behind it would otherwise share
    # one per-key lock.
    rp = config.auth.reverse_proxy
    ip = auth.peer_ip(request)
    forwarded = auth.forwarded_client_ip(
        ip, request.headers.getlist("x-forwarded-for"), config.auth.trusted_proxies
    )
    if forwarded is not None:
        forwarded = _forwarded_throttle_key(forwarded)
    if rp.enabled and auth.peer_trusted(ip, rp.trusted_ips):
        remote_user = request.headers.get(rp.user_header)
        if (
            remote_user
            and rp.require_hmac
            and auth.verify_proxy_hmac(
                rp.shared_secret,
                request.headers.get(rp.shared_secret_header),
                remote_user,
                request.method,
                request.url.path,
                rp.hmac_window_seconds,
            )
        ):
            # Namespaced so a proxy user can't collide with a raw IP key. This
            # value only ever keys the rate limiter, never an HTTP response, so
            # semgrep's flask format-string-response rule is a false positive
            # on this non-route helper (bare nosemgrep: the line trips nothing
            # else, and the precise rule id overflows the line-length limit).
            return _ThrottleKey(f"proxy-user:{remote_user}", False, False)  # nosemgrep
        if forwarded is not None:
            return _ThrottleKey(forwarded, False, True)
        # Shared proxy IP — global backoff only, no per-key lockout.
        return _ThrottleKey(ip, True, True)
    if forwarded is not None:
        return _ThrottleKey(forwarded, False, True)
    shared = auth.peer_trusted(ip, config.auth.trusted_proxies)
    return _ThrottleKey(ip, shared, shared)


def _require_login_shepherd(config: ClausterConfig, mode: object = None) -> None:
    """Raise 404 unless the shepherd — and, for setup-token, its own opt-in — is enabled."""
    # Fail-closed invisible-surface gate, same shape as the reaper UI and
    # config-write: off by default, 404s (not 403) when disabled so a disabled
    # deployment exposes nothing about the feature's existence.
    #
    # `mode` is an optional second check (#846), mirroring config_write's
    # enabled/allow_user_scope pattern: `setup-token` mints a long-lived
    # CLAUDE_CODE_OAUTH_TOKEN the operator copies out of the browser, so it
    # requires BOTH the base `enabled` flag AND the independent
    # `allow_setup_token` opt-in. When `allow_setup_token` is off, a
    # `setup-token` request 404s with the SAME detail as the base gate —
    # invisible-surface, never a distinct 403 that would leak that the mode
    # exists but is disabled. Runs BEFORE the caller's own body/enum
    # validation (same ordering `config_write.require_capability` uses), so a
    # disabled mode 404s even alongside a malformed request. `login` and the
    # `code`/`status`/`cancel` routes (which call this with no `mode`) need
    # only the base gate.
    if not config.login_shepherd.enabled:
        raise HTTPException(status_code=404, detail="login shepherd is disabled")
    if mode == "setup-token" and not config.login_shepherd.allow_setup_token:
        raise HTTPException(status_code=404, detail="login shepherd is disabled")


# ----- session routes: login, logout, re-auth ------------------------------------------------
@router.get("/login", response_class=HTMLResponse)
async def login_form(
    request: Request,
    config: ConfigDep,
    render: RenderDep,
    authenticate: AuthenticateDep,
) -> Response:
    """Render the login page, redirecting an already-authenticated caller to the dashboard."""
    if (await authenticate(request))[0]:
        return RedirectResponse(f"{config.root_path}/", status_code=303)
    return render(request, "login.html", {"error": None})


@router.post("/login")
async def login_submit(
    request: Request,
    config: ConfigDep,
    render: RenderDep,
    throttle: LoginThrottleDep,
    hasher: PasswordHasherDep,
    serializer: LoginSerializerDep,
    cookie_names: CookieNamesDep,
    cookie_secure: CookieSecureDep,
) -> Response:
    """Verify the submitted password under the login throttle and open a session."""
    tk = _throttle_key(config, request)
    allowed, retry_after = throttle.allowed(
        tk.key, shared=tk.shared, global_backoff=tk.global_backoff
    )
    if not allowed:
        resp = render(
            request,
            "login.html",
            {"error": "Too many attempts — please try again later."},
            status_code=429,
        )
        resp.headers["Retry-After"] = str(max(1, int(retry_after) + 1))
        return resp
    form = await request.form()
    if auth.verify_password(hasher, config.auth.password_hash, str(form.get("password", ""))):
        throttle.reset(tk.key)
        resp = RedirectResponse(f"{config.root_path}/", status_code=303)
        resp.set_cookie(
            cookie_names.session,
            auth.issue_session(serializer, auth.SESSION_USER, request.app.state.session_epoch),
            max_age=config.auth.session_max_age_seconds,
            httponly=True,
            # SameSite=Lax (deliberate UX trade-off): a top-level cross-site GET carries
            # the session so a bookmark / inbound link to the dashboard stays logged in.
            # NOT a CSRF hole — every state-changing request is an unsafe method and is
            # independently gated by the strict Origin allowlist (`_origin_allowed`); going
            # Strict would log the user out on every inbound navigation for no real gain.
            samesite="lax",
            secure=cookie_secure(request),
            path=config.root_path or "/",
        )
        return resp
    throttle.record_failure(tk.key, shared=tk.shared, global_backoff=tk.global_backoff)
    return render(request, "login.html", {"error": "Incorrect password."}, status_code=401)


@router.post("/logout")
async def logout(request: Request, config: ConfigDep, cookie_names: CookieNamesDep) -> Response:
    """Bump the session epoch so every issued cookie is revoked, then send back to login."""
    # Bump the server-side epoch so the cookie we just dropped — and any
    # copy of it elsewhere — is actually revoked, not merely cleared client
    # side. Single-user today, so this is "log out everywhere".
    # Floor the bump against the in-memory epoch so a transient read error
    # or corrupt session.epoch can never lower it (which would un-revoke).
    request.app.state.session_epoch = await asyncio.to_thread(
        auth.bump_epoch, config.state_dir, request.app.state.session_epoch
    )
    resp = RedirectResponse(f"{config.root_path}/login", status_code=303)
    resp.delete_cookie(cookie_names.session, path=config.root_path or "/")
    # The epoch bump above already revokes any outstanding elevation token (#978);
    # clear its cookie too so a stale value doesn't linger in the browser.
    resp.delete_cookie(cookie_names.elevation, path=config.root_path or "/")
    # One-release transition (#1121): also clear the pre-#1121 unsuffixed cookies, so an
    # upgraded browser does not keep a legacy token that a rolled-back build would accept.
    # Logout only, not login: on login it would evict an un-upgraded instance on the same
    # host, the very bug #1121 fixes. Logout is an explicit "sign me out" and has already
    # bumped the epoch, which revokes a legacy token issued by this instance anyway.
    for legacy in auth.LEGACY_COOKIE_NAMES:
        resp.delete_cookie(legacy, path=config.root_path or "/")
    return resp


@router.post("/api/reauth")
async def reauth(
    request: Request,
    config: ConfigDep,
    throttle: LoginThrottleDep,
    hasher: PasswordHasherDep,
    elevation_serializer: ElevationSerializerDep,
    cookie_names: CookieNamesDep,
    cookie_secure: CookieSecureDep,
) -> Response:
    """Re-prove the operator password to unlock the Tier-B "Advanced" surface (#978).

    Step-up authentication: the caller is already logged in, but privileged
    config writes require a fresh password proof. On success, set a short-lived
    elevation cookie (``auth.ELEVATION_MAX_AGE_SECONDS``). Shares the login throttle
    so it can't be brute-forced, and — like login — verifies against a dummy
    hash when no password is set, so "no password configured" isn't a timing
    oracle and reauth simply never succeeds (Tier-B stays locked).
    """
    tk = _throttle_key(config, request)
    allowed, retry_after = throttle.allowed(
        tk.key, shared=tk.shared, global_backoff=tk.global_backoff
    )
    if not allowed:
        resp = JSONResponse({"detail": "too many attempts"}, status_code=429)
        resp.headers["Retry-After"] = str(max(1, int(retry_after) + 1))
        return resp
    try:
        body = await request.json()
    except (ValueError, TypeError):
        body = {}
    password = str(body.get("password", "")) if isinstance(body, dict) else ""
    if auth.verify_password(hasher, config.auth.password_hash, password):
        throttle.reset(tk.key)
        resp = JSONResponse({"elevated": True, "expires_in": auth.ELEVATION_MAX_AGE_SECONDS})
        resp.set_cookie(
            cookie_names.elevation,
            auth.issue_elevation(
                elevation_serializer, auth.SESSION_USER, request.app.state.session_epoch
            ),
            max_age=auth.ELEVATION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=cookie_secure(request),
            path=config.root_path or "/",
        )
        return resp
    throttle.record_failure(tk.key, shared=tk.shared, global_backoff=tk.global_backoff)
    return JSONResponse({"detail": "incorrect password"}, status_code=401)


# ----- login status (the ops/environments/app-config routes are in routes/ops.py, #1156) -----
@router.get("/api/login-status")
async def api_login_status(login_status_cache: LoginStatusCacheDep) -> dict:
    """Return the cached claude-login state for the dashboard badge (#838).

    A deliberately lightweight companion to ``/healthz``: it returns ONLY the
    three login fields, read straight from the stale-while-revalidate cache
    (``read()`` returns immediately; the background thread does the actual
    ``claude auth status`` probe ≤ once per TTL). Unlike ``/healthz`` it never
    runs ``claude --version`` — so the badge's own poll can hit this every few
    seconds across many tabs without ever spawning a subprocess on the request
    path. ``/healthz`` keeps its login fields for external health consumers; this
    is an additional path for the badge, not a replacement. Auth-gated by the
    guard middleware like every other ``/api/*`` route.
    """
    login = login_status_cache.read()
    return {
        "claude_login_ok": login.logged_in,
        "claude_login_method": login.method,
        "claude_login_expires_at": login.expires_at_ms,
    }


# ----- login shepherd (#839): dashboard-driven `claude auth login` --------------
@router.post("/api/login-shepherd/start")
async def api_login_shepherd_start(
    body: dict, config: ConfigDep, shepherd: LoginShepherdDep
) -> dict:
    """Start a `claude` login or setup-token flow; 409 when one is already active."""
    mode = body.get("mode")
    _require_login_shepherd(config, mode)
    if mode not in ("login", "setup-token"):
        raise HTTPException(status_code=422, detail="mode must be 'login' or 'setup-token'")
    try:
        return await asyncio.to_thread(shepherd.start, mode)
    except login_shepherd.AlreadyActiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except login_shepherd.LoginShepherdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/login-shepherd/code")
async def api_login_shepherd_code(
    body: dict, config: ConfigDep, shepherd: LoginShepherdDep
) -> dict:
    """Submit the operator's pasted OAuth code to the active login flow."""
    _require_login_shepherd(config)
    code = body.get("code")
    if not isinstance(code, str) or not code.strip():
        raise HTTPException(status_code=422, detail="code must be a non-empty string")
    try:
        return await asyncio.to_thread(shepherd.submit_code, code.strip())
    except login_shepherd.NotActiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/login-shepherd/status")
async def api_login_shepherd_status(config: ConfigDep, shepherd: LoginShepherdDep) -> dict:
    """Poll the active flow's outcome, reaping it once it reaches a terminal result."""
    # Poll the eventual outcome after a `pending: true` submit (a slow verification):
    # same shape — `pending: true` while still running, else the terminal result. 409
    # once the flow is gone — the client's cue to stop polling.
    _require_login_shepherd(config)
    try:
        return await asyncio.to_thread(shepherd.poll)
    except login_shepherd.NotActiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/login-shepherd/state")
async def api_login_shepherd_state(config: ConfigDep, shepherd: LoginShepherdDep) -> dict:
    """Report whether a flow is open, so the UI can rehydrate after a page reload."""
    # Rehydration read (#1078): the dashboard's login state is per-page-load, so after a
    # reload the client no longer knows a flow is open and never renders Cancel — while
    # the server still refuses /start with 409. This lets the component recover that view
    # on init. Unlike /status it is a GET and never reaps: it cannot race the polling
    # client for a one-time setup-token result. `{"active": false}` when idle — a 200,
    # not a 409, because "no flow" is the expected answer here rather than an error.
    # Behind the same fail-closed gate as every other route in this group.
    #
    # Off-loaded like its siblings even though it only reads a dict: `state()` takes
    # `_flow_lock`, which `start()` holds across a subprocess spawn, so an inline call
    # could park the event loop behind that spawn.
    _require_login_shepherd(config)
    return await asyncio.to_thread(shepherd.state)


@router.post("/api/login-shepherd/cancel")
async def api_login_shepherd_cancel(config: ConfigDep, shepherd: LoginShepherdDep) -> dict:
    """Cancel the active login flow, if one is running."""
    _require_login_shepherd(config)
    await asyncio.to_thread(shepherd.cancel)
    return {"ok": True}
