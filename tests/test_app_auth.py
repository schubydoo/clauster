from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from clauster import auth
from clauster.app import create_app
from clauster.auth import LoginThrottle
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.runner import SessionRunner
from test_auth import _proxy_header  # reuse the HMAC header builder

PASSWORD = "hunter2"
_PW_HASH = auth.hash_password(auth.make_hasher(), PASSWORD)
ORIGIN = "http://testserver"  # TestClient's default origin


def _password_client(runner_config) -> TestClient:
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    return TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))


def _session_name(client: TestClient) -> str:
    """Return the per-instance session cookie name (#1121) of the client's app."""
    return client.app.state.cookie_names.session


def _login(client: TestClient) -> None:
    resp = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def test_login_form_stays_autofillable(runner_config):
    # #1036: credential fields must NOT carry the no-autofill opt-outs, so a password manager still
    # offers to fill the login form (bug-bash item 38 must keep passing).
    html = _password_client(runner_config).get("/login").text
    assert 'type="password"' in html  # it IS the login form
    assert "data-lpignore" not in html and "data-1p-ignore" not in html


def _healthz_after_probe(client: TestClient) -> dict:
    """Return /healthz once the #838 login-status cache has run its first probe.

    /healthz is stale-while-revalidate: the first read returns the neutral cold-start
    value and kicks a single background probe. Wait for that probe to land (no fixed
    sleep — join the refresh thread), then re-read so the assertion sees a real result.
    """
    client.get("/healthz")  # kick the cold-start refresh
    client.app.state.login_status_cache.wait_for_pending_refresh()
    return client.get("/healthz").json()


# ----- guard ---------------------------------------------------------------


def test_unauth_api_returns_401(runner_config):
    client = _password_client(runner_config)
    assert client.get("/api/instances").status_code == 401


def test_restart_requires_auth(runner_config):
    # #483: the in-app restart endpoint is auth-gated like every mutating /api/* route.
    # Unauthenticated -> 401, and the process is never flagged for restart.
    client = _password_client(runner_config)
    res = client.post("/api/restart", headers={"origin": ORIGIN})
    assert res.status_code == 401
    assert client.app.state.restart_requested is False


def test_restart_authed_returns_202(runner_config):
    # Authenticated (session cookie + trusted Origin) -> 202, flags the restart and
    # signals the wired server to shut down (which `_run` turns into a re-exec).
    client = _password_client(runner_config)
    _login(client)

    class _FakeServer:
        should_exit = False

    client.app.state.uvicorn_server = _FakeServer()
    res = client.post("/api/restart", headers={"origin": ORIGIN})
    assert res.status_code == 202
    assert client.app.state.restart_requested is True
    assert client.app.state.uvicorn_server.should_exit is True


def test_unauth_html_redirects_to_login(runner_config):
    client = _password_client(runner_config)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login")


def test_public_paths_reachable_unauthenticated(runner_config):
    client = _password_client(runner_config)
    assert client.get("/login").status_code == 200
    assert client.get("/static/favicon.svg").status_code == 200  # static mount is public
    health = client.get("/healthz")
    assert health.status_code == 200
    body = health.json()
    assert body == {"status": "ok"}  # trimmed when unauthenticated
    # #838: the login-status fields must NEVER leak to an unauthenticated caller.
    assert "claude_login_ok" not in body
    assert "claude_login_method" not in body
    assert "claude_login_expires_at" not in body


# ----- login / logout ------------------------------------------------------


def test_login_correct_then_authed(runner_config):
    client = _password_client(runner_config)
    _login(client)
    assert client.cookies.get(_session_name(client))
    assert client.get("/api/instances").status_code == 200
    # healthz now returns full detail to the authed session
    body = _healthz_after_probe(client)
    assert "claude_version" in body
    # #838: login-status fields present once authed. The fake `claude auth status`
    # stub reports logged-in via claude.ai by default (mechanism-agnostic signal).
    assert body["claude_login_ok"] is True
    assert body["claude_login_method"] == "claude.ai"
    assert "claude_login_expires_at" in body


def test_login_wrong_password_rejected(runner_config):
    client = _password_client(runner_config)
    resp = client.post(
        "/login",
        data={"password": "nope"},
        headers={"origin": ORIGIN},
        follow_redirects=False,
    )
    assert resp.status_code == 401
    assert not client.cookies.get(_session_name(client))


def test_logout_clears_session(runner_config):
    client = _password_client(runner_config)
    _login(client)
    client.post("/logout", headers={"origin": ORIGIN}, follow_redirects=False)
    assert client.get("/api/instances").status_code == 401


def test_logout_revokes_captured_cookie(runner_config):
    # The real revocation property: a cookie copied off the wire BEFORE logout is
    # dead AFTER logout — not merely cleared from this client's jar. Replay the
    # captured value explicitly and expect 401.
    client = _password_client(runner_config)
    _login(client)
    captured = client.cookies.get(_session_name(client))
    assert captured  # a real value, so the replay below is not vacuous
    assert client.get("/api/instances").status_code == 200  # valid before logout
    client.post("/logout", headers={"origin": ORIGIN}, follow_redirects=False)
    replay = client.get(
        "/api/instances", headers={"cookie": f"{_session_name(client)}={captured}"}
    )
    assert replay.status_code == 401  # epoch bumped -> captured cookie revoked


def test_logout_revokes_all_sessions(runner_config):
    # Single-user logout is "log out everywhere": a second session's cookie dies
    # when the first logs out (shared server-side epoch).
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    phone, laptop = TestClient(app), TestClient(app)
    _login(phone)
    _login(laptop)
    assert laptop.get("/api/instances").status_code == 200
    phone.post("/logout", headers={"origin": ORIGIN}, follow_redirects=False)
    assert laptop.get("/api/instances").status_code == 401  # revoked everywhere


def test_epoch_persists_across_restart(runner_config):
    # A bump survives an app restart (re-create_app reads session.epoch): a
    # cookie revoked before restart stays revoked after.
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    app1 = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    c1 = TestClient(app1)
    _login(c1)
    captured = c1.cookies.get(_session_name(c1))
    assert captured  # a real value, so the replay below is not vacuous
    c1.post("/logout", headers={"origin": ORIGIN}, follow_redirects=False)
    # "restart": a fresh app over the same state_dir
    app2 = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    c2 = TestClient(app2)
    replay = c2.get("/api/instances", headers={"cookie": f"{_session_name(c2)}={captured}"})
    assert replay.status_code == 401


# ----- per-instance cookie names (#1121) -----------------------------------


def test_cookie_names_are_hashed_from_state_dir(tmp_path):
    names = auth.cookie_names(tmp_path / "a")
    assert re.fullmatch(r"clauster_session_[0-9a-f]{12}", names.session)
    assert re.fullmatch(r"clauster_elevation_[0-9a-f]{12}", names.elevation)
    # One tag per instance, shared by both cookies.
    assert names.session.rsplit("_", 1)[1] == names.elevation.rsplit("_", 1)[1]


def test_cookie_names_differ_per_state_dir(tmp_path):
    a = auth.cookie_names(tmp_path / "a")
    b = auth.cookie_names(tmp_path / "b")
    assert a.session != b.session
    assert a.elevation != b.elevation


def test_cookie_names_use_the_resolved_state_dir(tmp_path):
    # Two spellings of one directory are one instance, so they name the same cookie.
    (tmp_path / "a").mkdir()
    (tmp_path / "x").mkdir()
    assert auth.cookie_names(tmp_path / "x" / ".." / "a") == auth.cookie_names(tmp_path / "a")


def test_cookie_names_stable_across_restart(runner_config):
    # A restart over the same state_dir keeps the name, so a live session survives it.
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    app1 = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    c1 = TestClient(app1)
    _login(c1)
    token = c1.cookies.get(_session_name(c1))
    assert token
    app2 = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    assert app2.state.cookie_names == app1.state.cookie_names
    # Pinned to the helper, not only to app.state, so both apps cannot agree on a wrong name.
    assert app2.state.cookie_names == auth.cookie_names(config.state_dir)
    c2 = TestClient(app2)
    resp = c2.get("/api/instances", headers={"cookie": f"{_session_name(c2)}={token}"})
    assert resp.status_code == 200


def test_login_sets_per_instance_cookie_not_legacy_name(runner_config):
    client = _password_client(runner_config)
    config, _ = runner_config
    resp = client.post(
        "/login", data={"password": PASSWORD}, headers={"origin": ORIGIN}, follow_redirects=False
    )
    assert resp.status_code == 303
    set_cookie = resp.headers.get_list("set-cookie")
    assert len(set_cookie) == 1
    assert set_cookie[0].startswith(auth.cookie_names(config.state_dir).session + "=")
    assert client.cookies.get("clauster_session") is None


def test_legacy_session_cookie_name_is_rejected(runner_config):
    # A cookie under the pre-#1121 name authenticates nothing, even with a valid token.
    client = _password_client(runner_config)
    _login(client)
    token = client.cookies.get(_session_name(client))
    assert token
    client.cookies.clear()
    legacy = client.get("/api/instances", headers={"cookie": f"clauster_session={token}"})
    assert legacy.status_code == 401
    # Positive control: the same token under this instance's name is accepted.
    current = client.get("/api/instances", headers={"cookie": f"{_session_name(client)}={token}"})
    assert current.status_code == 200


def test_legacy_session_cookie_name_rejected_on_websocket(runner_config):
    with _password_client(runner_config) as client:
        _login(client)
        token = client.cookies.get(_session_name(client))
        assert token
        client.cookies.clear()
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ws/bridge-log/ghost",
                headers={"origin": ORIGIN, "cookie": f"clauster_session={token}"},
            ):
                pass


def test_logout_clears_the_per_instance_cookies(runner_config):
    client = _password_client(runner_config)
    config, _ = runner_config
    _login(client)
    resp = client.post("/logout", headers={"origin": ORIGIN}, follow_redirects=False)
    names = auth.cookie_names(config.state_dir)
    cleared = {h.split("=", 1)[0] for h in resp.headers.get_list("set-cookie")}
    # The per-instance names, plus the pre-#1121 names (one-release transition).
    assert cleared == {names.session, names.elevation, "clauster_session", "clauster_elevation"}
    root = config.root_path or "/"
    assert all(f"Path={root}" in h for h in resp.headers.get_list("set-cookie"))


def test_login_leaves_legacy_cookie_alone(runner_config):
    # Deleting the legacy cookie on login would evict an un-upgraded instance on the same
    # host (the #1121 bug), so only logout clears it.
    client = _password_client(runner_config)
    client.cookies.set("clauster_session", "belongs-to-another-instance")
    resp = client.post(
        "/login", data={"password": PASSWORD}, headers={"origin": ORIGIN}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert all(not h.startswith("clauster_session=") for h in resp.headers.get_list("set-cookie"))
    assert client.cookies.get("clauster_session") == "belongs-to-another-instance"


def test_cookie_names_computed_on_existing_state_dir_with_env_secret(
    runner_config, tmp_path, monkeypatch
):
    # An env-provided secret makes load_or_create_secret skip creating state_dir; create_app
    # still has it on disk (configure_lock_dir) before naming the cookies, so resolve() sees
    # the real directory. The runner is built over its own state_dir first, so this pins
    # create_app's ordering rather than riding on the runner's DB engine creating the dir.
    monkeypatch.setenv("CLAUSTER_SESSION_SECRET", "x" * 32)
    runner_cfg, claude_json = runner_config
    runner = SessionRunner(runner_cfg, claude_json=claude_json)
    fresh = tmp_path / "fresh-state"
    config = runner_cfg.model_copy(update={"state_dir": fresh})
    assert not fresh.exists()
    seen: list[bool] = []
    real = auth.cookie_names

    def _spy(state_dir):
        seen.append(Path(state_dir).expanduser().is_dir())
        return real(state_dir)

    monkeypatch.setattr(auth, "cookie_names", _spy)
    app = create_app(config, runner=runner)
    assert seen == [True]
    assert app.state.cookie_names == real(fresh)


def test_two_instances_on_one_host_keep_separate_sessions(runner_config, tmp_path):
    # #1121 reproduction: two instances on one host share one browser cookie jar, because
    # cookies ignore the port. Logging into B must not evict A's session.
    client_a = _password_client(runner_config)
    config_a, claude_json = runner_config
    config_b = config_a.model_copy(update={"state_dir": tmp_path / "state-b"})
    client_b = TestClient(
        create_app(config_b, runner=SessionRunner(config_b, claude_json=claude_json))
    )
    assert _session_name(client_a) != _session_name(client_b)
    _login(client_a)
    client_b.cookies.update(client_a.cookies)  # one browser jar for both instances
    _login(client_b)
    client_a.cookies.update(client_b.cookies)
    assert client_a.get("/api/instances").status_code == 200
    assert client_b.get("/api/instances").status_code == 200


def test_login_throttled_after_repeated_failures(runner_config):
    client = _password_client(runner_config)
    for _ in range(5):
        client.post(
            "/login",
            data={"password": "x"},
            headers={"origin": ORIGIN},
            follow_redirects=False,
        )
    resp = client.post(
        "/login",
        data={"password": "x"},
        headers={"origin": ORIGIN},
        follow_redirects=False,
    )
    assert resp.status_code == 429
    assert int(resp.headers["retry-after"]) >= 1  # tells the client when to retry


# ----- cookie flags --------------------------------------------------------


def test_cookie_flags_auto_http_not_secure(runner_config):
    client = _password_client(runner_config)
    resp = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN},
        follow_redirects=False,
    )
    setc = resp.headers["set-cookie"].lower()
    assert "httponly" in setc and "samesite=lax" in setc and "secure" not in setc


def test_cookie_secure_always(runner_config):
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.cookie_secure = "always"
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    resp = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN},
        follow_redirects=False,
    )
    assert "secure" in resp.headers["set-cookie"].lower()


# ----- CSRF (Origin check on unsafe methods) -------------------------------


def test_csrf_evil_origin_blocked(runner_config):
    client = _password_client(runner_config)
    _login(client)
    resp = client.post("/api/instances", json={}, headers={"origin": "http://evil.test"})
    assert resp.status_code == 403


def test_csrf_good_origin_passes_to_route(runner_config):
    client = _password_client(runner_config)
    _login(client)
    # Empty body -> 422 from the route; proves CSRF + auth both passed (not 403/401).
    resp = client.post("/api/instances", json={}, headers={"origin": ORIGIN})
    assert resp.status_code == 422


def test_csrf_missing_origin_and_referer_blocked(runner_config):
    client = _password_client(runner_config)
    _login(client)
    resp = client.request("POST", "/api/instances", json={}, headers={"referer": ""})
    assert resp.status_code == 403


# ----- CSRF Origin gate holds even when auth is DISABLED (F2/F5) ------------
# Regression: `guard` used to early-return the instant `auth.enabled` was False,
# so the shipped loopback default (auth off) had NO CSRF protection — any web page
# the operator visited could drive every unsafe /api route (a confused-deputy
# attack on a loopback-only service). The Origin gate now runs on the auth-off path
# too, but because there are NO credentials there it must reject ONLY a *present*,
# non-allowlisted Origin: a tokenless non-browser client (CLI/curl, no Origin
# header) still has to work.


def _open_client(runner_config) -> TestClient:
    config, claude_json = runner_config
    config.auth.enabled = False  # the shipped default (loopback, no auth)
    config.auth.allowed_origins = [ORIGIN]  # same-origin entry for the allowed case
    return TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))


def test_authoff_bodyless_post_cross_site_origin_blocked(runner_config):
    # F2: a body-less state-changing POST (/api/restart) carrying a cross-site Origin
    # is rejected by the CSRF gate even with auth off — and no restart is flagged.
    client = _open_client(runner_config)
    resp = client.post("/api/restart", headers={"origin": "http://evil.test"})
    assert resp.status_code == 403
    assert resp.json() == {"detail": "origin check failed"}
    assert client.app.state.restart_requested is False


def test_authoff_json_body_post_cross_site_origin_blocked(runner_config):
    # F5: the JSON-body companion (/api/projects/clone) is blocked identically.
    client = _open_client(runner_config)
    resp = client.post(
        "/api/projects/clone",
        json={"url": "https://example.com/repo.git"},
        headers={"origin": "http://evil.test"},
    )
    assert resp.status_code == 403
    assert resp.json() == {"detail": "origin check failed"}


def test_authoff_post_without_origin_reaches_handler(runner_config):
    # A legitimate non-browser client (CLI/curl) sends no Origin and MUST still be
    # served: the request reaches /api/restart's handler (202), not the CSRF 403.
    client = _open_client(runner_config)

    class _FakeServer:
        should_exit = False

    client.app.state.uvicorn_server = _FakeServer()
    resp = client.post("/api/restart")
    assert resp.status_code == 202
    assert client.app.state.restart_requested is True


def test_authoff_post_allowlisted_origin_reaches_handler(runner_config):
    # A same-origin / allowlisted Origin passes the gate and reaches the handler.
    client = _open_client(runner_config)

    class _FakeServer:
        should_exit = False

    client.app.state.uvicorn_server = _FakeServer()
    resp = client.post("/api/restart", headers={"origin": ORIGIN})
    assert resp.status_code == 202


def test_authoff_safe_get_not_gated_by_origin(runner_config):
    # Safe methods are never CSRF-gated: a cross-site Origin on a GET is irrelevant.
    client = _open_client(runner_config)
    resp = client.get("/api/instances", headers={"origin": "http://evil.test"})
    assert resp.status_code == 200


def test_authon_missing_origin_still_blocked_unchanged(runner_config):
    # The auth-ENABLED path is untouched: it still rejects an unsafe request with NO
    # Origin (the CSRF gate fires before the 401), unlike the auth-off path above.
    client = _password_client(runner_config)
    resp = client.post("/api/restart")
    assert resp.status_code == 403
    assert resp.json() == {"detail": "origin check failed"}
    assert client.app.state.restart_requested is False


# ----- reverse-proxy trust (peer_ip seam monkeypatched) --------------------


def _proxy_client(runner_config):
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = ["10.0.0.1"]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    config.auth.allowed_origins = [ORIGIN]
    return TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))


def test_proxy_trusted_peer_valid_hmac_allows(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    t = int(time.time())
    hdr = _proxy_header("proxy-secret", "alice", "GET", "/api/instances", t)
    resp = client.get("/api/instances", headers={"Remote-User": "alice", "X-Proxy-Auth": hdr})
    assert resp.status_code == 200


def test_proxy_bad_hmac_rejected(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    resp = client.get(
        "/api/instances", headers={"Remote-User": "alice", "X-Proxy-Auth": "t=1,v1=bad"}
    )
    assert resp.status_code == 401


def test_proxy_missing_remote_user_rejected(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    t = int(time.time())
    hdr = _proxy_header("proxy-secret", "alice", "GET", "/api/instances", t)
    assert client.get("/api/instances", headers={"X-Proxy-Auth": hdr}).status_code == 401


def test_proxy_trusted_peer_no_header_rejected(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    # Trusted peer IP but NO X-Proxy-Auth/Remote-User: must NOT trust on peer-IP
    # alone — falls through to (absent) session auth -> 401.
    assert client.get("/api/instances").status_code == 401


def test_proxy_untrusted_peer_rejected(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "9.9.9.9")
    t = int(time.time())
    hdr = _proxy_header("proxy-secret", "alice", "GET", "/api/instances", t)
    resp = client.get("/api/instances", headers={"Remote-User": "alice", "X-Proxy-Auth": hdr})
    assert resp.status_code == 401


def test_throttle_ignores_forged_user_header_without_hmac(runner_config, monkeypatch):
    # Item-2 (#408): on a trusted IP, a client can SET Remote-User but cannot forge a
    # valid X-Proxy-Auth HMAC. Without the HMAC the throttle key must NOT trust the
    # header — otherwise a fresh fabricated username per attempt mints a fresh per-key
    # login budget and evades the limiter. So a flood of forged usernames from one
    # trusted IP collapses to the shared-IP path and trips the global backoff (429).
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = ["10.0.0.1"]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")

    saw_429 = False
    for i in range(60):  # each attempt forges a DIFFERENT Remote-User (no valid HMAC)
        resp = client.post(
            "/login",
            data={"password": "wrong"},
            headers={"origin": ORIGIN, "Remote-User": f"forged-{i}"},
            follow_redirects=False,
        )
        if resp.status_code == 429:
            saw_429 = True
            break
        assert resp.status_code == 401  # bad password until the global backoff bites
    assert saw_429, "forged-username flood evaded the throttle (per-key budget minted)"


# ----- forward-auth (header-only) mode (#367) ------------------------------


def _forward_auth_client(runner_config):
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.require_hmac = False  # forward-auth: trust user_header alone
    config.auth.reverse_proxy.trusted_ips = ["10.0.0.1"]
    config.auth.allowed_origins = [ORIGIN]
    return TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))


def test_forward_auth_trusted_peer_bare_header_allows(runner_config, monkeypatch):
    # Header-only mode: a trusted peer carrying user_header (no HMAC) authenticates.
    client = _forward_auth_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    resp = client.get("/api/instances", headers={"Remote-User": "alice"})
    assert resp.status_code == 200


def test_forward_auth_untrusted_peer_bare_header_rejected(runner_config, monkeypatch):
    # Same header, but from a NON-trusted peer IP: must still be rejected (401).
    client = _forward_auth_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "9.9.9.9")
    resp = client.get("/api/instances", headers={"Remote-User": "alice"})
    assert resp.status_code == 401


def test_forward_auth_trusted_peer_no_header_rejected(runner_config, monkeypatch):
    # Trusted peer but no user_header present: nothing to authenticate as -> 401.
    client = _forward_auth_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    assert client.get("/api/instances").status_code == 401


def test_forward_auth_exempts_csrf_origin_for_unsafe_method(runner_config, monkeypatch):
    # via_proxy stays True in header-only mode, so a state-changing POST from a trusted
    # peer is exempt from the Origin/CSRF gate (no ambient cookie to ride) — parity with
    # the HMAC path. A cross-site Origin would otherwise 403 a cookie/session request.
    client = _forward_auth_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    resp = client.request(
        "POST",
        "/api/instances",
        json={},
        headers={"Remote-User": "alice", "origin": "https://evil.example"},
    )
    assert resp.status_code != 403  # CSRF Origin gate exempted; not an origin failure


def test_hmac_mode_unchanged_when_require_hmac_default(runner_config, monkeypatch):
    # Regression: the default (require_hmac=True) still demands a valid HMAC — a bare
    # user_header from a trusted peer is NOT accepted in HMAC mode.
    client = _proxy_client(runner_config)  # default require_hmac=True
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    bare = client.get("/api/instances", headers={"Remote-User": "alice"})
    assert bare.status_code == 401  # no HMAC -> rejected, exactly as before #367
    # ...and a valid HMAC still authenticates (path byte-for-byte unchanged).
    t = int(time.time())
    hdr = _proxy_header("proxy-secret", "alice", "GET", "/api/instances", t)
    ok = client.get("/api/instances", headers={"Remote-User": "alice", "X-Proxy-Auth": hdr})
    assert ok.status_code == 200


def test_forward_auth_throttle_ignores_forged_user_header(runner_config, monkeypatch):
    # SECURITY-CRITICAL (#367): in header-only mode the user_header is unsigned and
    # forgeable. The throttle MUST NOT mint a per-key login budget per fabricated
    # username — a forged-username flood from one trusted IP must collapse to the shared
    # IP path and trip the global backoff (429).
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.require_hmac = False
    config.auth.reverse_proxy.trusted_ips = ["10.0.0.1"]
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")

    saw_429 = False
    for i in range(60):  # each attempt forges a DIFFERENT Remote-User (no HMAC at all)
        resp = client.post(
            "/login",
            data={"password": "wrong"},
            headers={"origin": ORIGIN, "Remote-User": f"forged-{i}"},
            follow_redirects=False,
        )
        if resp.status_code == 429:
            saw_429 = True
            break
        assert resp.status_code == 401
    assert saw_429, "forged-username flood evaded the throttle in header-only mode"


def test_throttle_trusts_user_only_with_valid_hmac(runner_config, monkeypatch):
    # The flip side: a genuinely proxy-authenticated user (valid HMAC) DOES get a
    # per-key budget — so one such user's failures don't lock out everyone behind the
    # proxy. Two valid users on the same trusted IP throttle independently.
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = ["10.0.0.1"]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")

    # alice fails enough to lock her own per-key budget (default max_failures small).
    for _ in range(40):
        t = int(time.time())
        hdr = _proxy_header("proxy-secret", "alice", "POST", "/login", t)
        client.post(
            "/login",
            data={"password": "wrong"},
            headers={"origin": ORIGIN, "Remote-User": "alice", "X-Proxy-Auth": hdr},
            follow_redirects=False,
        )
    # bob (a DIFFERENT valid proxy user, same IP) still has his own fresh budget.
    t = int(time.time())
    hdr = _proxy_header("proxy-secret", "bob", "POST", "/login", t)
    bob = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN, "Remote-User": "bob", "X-Proxy-Auth": hdr},
        follow_redirects=False,
    )
    assert bob.status_code == 303, "a distinct HMAC-verified user was wrongly throttled"


def test_proxy_hmac_replay_on_other_endpoint_rejected(runner_config, monkeypatch):
    client = _proxy_client(runner_config)
    monkeypatch.setattr("clauster.auth.peer_ip", lambda scope: "10.0.0.1")
    t = int(time.time())
    # token signed for GET /api/instances, replayed against DELETE /api/instances/x
    hdr = _proxy_header("proxy-secret", "alice", "GET", "/api/instances", t)
    resp = client.delete(
        "/api/instances/x",
        headers={"Remote-User": "alice", "X-Proxy-Auth": hdr, "origin": ORIGIN},
    )
    assert resp.status_code == 401  # HMAC method+path binding defeats the replay


# ----- WebSocket auth (D12) ------------------------------------------------


def test_ws_rejected_without_auth(runner_config):
    # `with` enters the TestClient so the app lifespan (startup) runs — required for WS tests
    # so the gate is exercised against startup-seeded state, not a half-initialized app.
    with _password_client(runner_config) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/bridge-log/alpha", headers={"origin": ORIGIN}):
                pass


@pytest.mark.parametrize(
    "path",
    [
        "/ws/bridge-log/alpha",
        "/ws/hosted/alpha",
        "/ws/clone-progress/alpha",
        "/ws/pty-screen/alpha",
    ],
)
def test_all_ws_endpoints_reject_unauthenticated(runner_config, path):
    # #549 parity pin: EVERY WebSocket endpoint must gate on the same `auth.enabled` +
    # `_ws_authorized` check before accept — a new handler (or a dropped gate on one of them)
    # can't silently expose a live stream. Pinned so the hand-rolled per-handler gate can't drift.
    # `with` enters the TestClient so the app lifespan runs (tests-testclient-lifespan rule).
    with _password_client(runner_config) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(path, headers={"origin": ORIGIN}):
                pass


def test_ws_rejected_bad_origin(runner_config):
    with _password_client(runner_config) as client:
        _login(client)
        tok = client.cookies.get(_session_name(client))
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ws/bridge-log/alpha",
                headers={"origin": "http://evil.test", "cookie": f"{_session_name(client)}={tok}"},
            ):
                pass


def test_ws_authorized_passes_auth_gate(runner_config):
    with _password_client(runner_config) as client:
        _login(client)
        tok = client.cookies.get(_session_name(client))
        # Good origin + valid cookie => auth passes (accept), then closes 1008 for the
        # nonexistent instance. Reaching accept proves the gate opened.
        with client.websocket_connect(
            "/ws/bridge-log/ghost",
            headers={"origin": ORIGIN, "cookie": f"{_session_name(client)}={tok}"},
        ) as ws:
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()


def test_ws_streams_sanitized_lines(runner_config, tmp_path):
    # Happy path: a managed instance with a log file -> the loop reads, strips ANSI,
    # redacts ids, and sends whole lines (covers the streaming body + disconnect).
    config, claude_json = runner_config  # auth off
    runner = SessionRunner(config, claude_json=claude_json)
    logf = tmp_path / "bridge.log"
    logf.write_text("ready \x1b[31mRED\x1b[0m env_01TESTENVAAAAAAAAAAAAAAAA go\n")
    runner._instances["demo"] = RemoteControlInstance(
        project="demo",
        label="demo",
        status=InstanceStatus.RUNNING,
        bridge_debug_log_path=logf,
    )
    with TestClient(create_app(config, runner=runner)) as client:
        with client.websocket_connect("/ws/bridge-log/demo") as ws:
            line = ws.receive_text()
    assert "RED" in line and "\x1b[" not in line  # ANSI stripped
    assert "env_01TESTENVAAAAAAAAAAAAAAAA" not in line  # id redacted (D11)


# ----- WebSocket cross-site Origin gate with auth OFF (CWE-1385) ------------
# The Origin allowlist is a cross-site WS-hijack defence, not an authentication
# method, so it must run on the handshake even when auth.enabled is false (the
# shipped default). Before the fix the `config.auth.enabled and ...` guard
# short-circuited with auth off, so any web page the operator visited could open
# ws://127.0.0.1/ws/... and read-stream live output.

_EVIL_ORIGIN = "http://evil.test"  # a cross-site page, not in the allowlist
_GOOD_ORIGIN = "http://good.test"  # stands in for the operator's real origin


def _authoff_bridge_log_instance(runner_config, tmp_path, allowed):
    """A runner with one running instance + log file, and an explicit Origin allowlist.

    Auth stays OFF (the shipped default this regression pins); ``allowed`` is the
    Origin allowlist the WS gate checks against regardless of ``auth.enabled``.
    """
    config, claude_json = runner_config
    assert config.auth.enabled is False  # pin the default this test depends on
    config.auth.allowed_origins = allowed
    runner = SessionRunner(config, claude_json=claude_json)
    logf = tmp_path / "bridge.log"
    logf.write_text("ready line\n")
    runner._instances["demo"] = RemoteControlInstance(
        project="demo",
        label="demo",
        status=InstanceStatus.RUNNING,
        bridge_debug_log_path=logf,
    )
    return config, runner


@pytest.mark.parametrize(
    "path",
    # ALL FOUR ws routes — the gate lives in the shared _ws_gate, so line coverage alone
    # would stay green if one route were reverted to `config.auth.enabled and ...`.
    # Pinning each path is what actually catches that.
    [
        "/ws/bridge-log/demo",
        "/ws/clone-progress/demo",
        "/ws/hosted/demo",
        "/ws/pty-screen/demo",
    ],
)
def test_ws_cross_site_origin_rejected_when_auth_off(runner_config, tmp_path, path):
    # With auth off, a cross-site (non-allowlisted) Origin must be rejected BEFORE
    # accept — the socket closes 1008 and never streams. `with` runs the lifespan.
    config, runner = _authoff_bridge_log_instance(runner_config, tmp_path, [_GOOD_ORIGIN])
    with TestClient(create_app(config, runner=runner)) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(path, headers={"origin": _EVIL_ORIGIN}):
                pass


def test_ws_allowlisted_origin_streams_when_auth_off(runner_config, tmp_path):
    # The allow side of the same gate: an allowlisted Origin (auth still off) is
    # accepted and streams — the fix must not break the legitimate browser client.
    config, runner = _authoff_bridge_log_instance(runner_config, tmp_path, [_GOOD_ORIGIN])
    with TestClient(create_app(config, runner=runner)) as client:
        with client.websocket_connect(
            "/ws/bridge-log/demo", headers={"origin": _GOOD_ORIGIN}
        ) as ws:
            assert "ready line" in ws.receive_text()
    # (An ABSENT Origin — a non-browser client — is covered by
    # test_ws_streams_sanitized_lines, which connects with no Origin and streams.)


# ----- API token (Bearer) auth (#360) --------------------------------------

_TOKEN, _TOKEN_HASH = auth.mint_token()


def _token_client(runner_config) -> TestClient:
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.api_token_hash = _TOKEN_HASH
    config.auth.allowed_origins = [ORIGIN]
    return TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))


def _bearer(token: str = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_token_authenticates_api_get(runner_config):
    client = _token_client(runner_config)
    assert client.get("/api/instances", headers=_bearer()).status_code == 200


def test_no_token_is_401(runner_config):
    client = _token_client(runner_config)
    assert client.get("/api/instances").status_code == 401


def test_wrong_token_is_401(runner_config):
    client = _token_client(runner_config)
    assert client.get("/api/instances", headers=_bearer("clauster_pat_wrong")).status_code == 401


def test_malformed_authorization_header_is_401(runner_config):
    client = _token_client(runner_config)
    resp = client.get("/api/instances", headers={"Authorization": "Basic abc"})
    assert resp.status_code == 401


def test_token_disabled_when_auth_off(runner_config):
    # Master switch: with auth.enabled False, a configured token never gates (and
    # never opens a NEW path) — the request passes through like any other.
    config, claude_json = runner_config
    config.auth.api_token_hash = _TOKEN_HASH  # configured but auth.enabled stays False
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    assert client.get("/api/instances").status_code == 200


def test_token_exempts_csrf_origin_check(runner_config):
    # A Bearer request carries no ambient cookie, so the CSRF Origin gate is
    # exempt (mirrors the reverse-proxy exemption). No Origin header at all here:
    # an empty body reaches the route -> 422 (proves auth+CSRF both passed).
    client = _token_client(runner_config)
    resp = client.post("/api/instances", json={}, headers=_bearer())
    assert resp.status_code == 422


def test_unsafe_method_without_token_or_origin_blocked(runner_config):
    # Belt-and-suspenders: a NON-token unsafe request with no Origin is still
    # CSRF-blocked (the token exemption must not have widened the gate).
    client = _token_client(runner_config)
    resp = client.request("POST", "/api/instances", json={}, headers={"referer": ""})
    assert resp.status_code == 403


def test_token_authorizes_websocket_without_origin(runner_config):
    # A headless token client sends no Origin; the WS Origin requirement is
    # exempt for the token path. Reaching accept (then the 1008 close for the
    # nonexistent instance) proves the gate opened.
    client = _token_client(runner_config)
    with client.websocket_connect("/ws/bridge-log/ghost", headers=_bearer()) as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()


def test_bad_token_websocket_rejected(runner_config):
    client = _token_client(runner_config)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws/bridge-log/ghost", headers=_bearer("clauster_pat_wrong")
        ):
            pass


# ----- misc app behaviours --------------------------------------------------


def test_throttle_allows_when_ip_unknown():
    assert LoginThrottle().allowed(None, global_backoff=False) == (True, 0.0)


def test_throttle_per_key_lock_after_max_failures():
    t = LoginThrottle(max_failures=3, window_seconds=300)
    for _ in range(3):
        assert t.allowed("1.2.3.4", global_backoff=False)[0] is True
        t.record_failure("1.2.3.4", global_backoff=False)
    allowed, retry_after = t.allowed("1.2.3.4", global_backoff=False)
    assert allowed is False and retry_after == 300.0
    assert t.allowed("9.9.9.9", global_backoff=False)[0] is True  # a different key is unaffected
    t.reset("1.2.3.4")
    assert t.allowed("1.2.3.4", global_backoff=False)[0] is True  # success clears the lock


def test_throttle_evicts_empty_key_after_window_expiry():
    # A pruned-to-empty key must be dropped, not left as a permanent ``key: []`` —
    # otherwise a failed-login flood from many distinct IPs leaks one entry per IP (#402).
    t = LoginThrottle(max_failures=3, window_seconds=300)
    now = time.monotonic()
    t._failures["1.2.3.4"] = [now - (t._window + 100)]  # one expired timestamp
    # The gate check prunes the expired entry.
    assert t.allowed("1.2.3.4", global_backoff=False) == (True, 0.0)
    assert "1.2.3.4" not in t._failures  # evicted, not leaked as key: []

    # Eviction only drops empties — a key with a still-live timestamp is retained.
    t._failures["5.6.7.8"] = [now - (t._window + 100), now]  # one expired, one live
    assert t.allowed("5.6.7.8", global_backoff=False)[0] is True
    assert t._failures.get("5.6.7.8") == [now]  # pruned to the live entry, key kept


def test_throttle_shared_proxy_ip_skips_per_key_lock_uses_global_backoff():
    # A shared proxy IP: per-key lock would lock everyone out, so it's skipped — only the
    # global backoff applies once failures cross the ceiling.
    t = LoginThrottle(
        max_failures=3, window_seconds=300, global_ceiling=5, backoff_cap_seconds=60.0
    )
    for _ in range(5):  # at the ceiling, still allowed (shared → no per-key lock)
        assert t.allowed("proxy-ip", shared=True, global_backoff=True)[0] is True
        t.record_failure("proxy-ip", shared=True, global_backoff=True)
    # The 6th failure pushes the global count over the ceiling → backoff (429 + wait).
    t.record_failure("proxy-ip", shared=True, global_backoff=True)
    allowed, retry_after = t.allowed("proxy-ip", shared=True, global_backoff=True)
    assert allowed is False and 0.0 < retry_after <= 60.0
    assert "proxy-ip" not in t._failures  # per-key lock truly skipped for a shared key


def test_throttle_paths_are_independent():
    # A shared-proxy flood must NOT 429 a distinguishable direct client (no cross-spill),
    # and a direct client's per-key lock must NOT touch the global counter.
    t = LoginThrottle(max_failures=3, window_seconds=300, global_ceiling=2)
    for _ in range(10):
        t.record_failure("proxy-ip", shared=True, global_backoff=True)
    # A direct client is unaffected by the shared flood.
    assert t.allowed("1.2.3.4", global_backoff=False)[0] is True
    t2 = LoginThrottle(max_failures=2, window_seconds=300, global_ceiling=2)
    for _ in range(2):
        t2.record_failure("1.2.3.4", global_backoff=False)
    assert t2._global == []  # a per-key failure never feeds the global ceiling


def test_throttle_backoff_is_capped():
    t = LoginThrottle(global_ceiling=1, backoff_cap_seconds=5.0)
    for _ in range(40):  # drive the exponent way past the cap
        t.record_failure("x", shared=True, global_backoff=True)
    _, retry_after = t.allowed("x", shared=True, global_backoff=True)
    assert retry_after <= 5.0


def test_login_form_redirects_when_already_authed(runner_config):
    client = _password_client(runner_config)
    _login(client)
    resp = client.get("/login", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"].endswith("/")


def test_healthz_claude_probe_failure(runner_config):
    # auth off + bogus binary -> the except branch (claude_ok False, version None).
    config, claude_json = runner_config
    config.claude.binary = "definitely-not-claude-xyz"
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    body = client.get("/healthz").json()
    assert body["claude_ok"] is False and body["claude_version"] is None


def test_healthz_reports_logged_out(runner_config, monkeypatch):
    # #838: `claude auth status` reports not-logged-in -> claude_login_ok False.
    config, claude_json = runner_config
    monkeypatch.setenv("FAKE_CLAUDE_AUTH_STDOUT", '{"loggedIn": false}')
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    body = _healthz_after_probe(client)
    assert body["claude_login_ok"] is False
    assert body["claude_login_expires_at"] is None


def test_healthz_cold_start_is_quiet_before_probe(runner_config, monkeypatch):
    # #838: the FIRST /healthz read (before the background probe lands) must be a
    # neutral "unknown" — claude_login_ok True — even when the account is logged out,
    # so the dashboard never cries wolf on a cold start. Only after the probe lands
    # does a real loggedIn:false trip the field.
    config, claude_json = runner_config
    monkeypatch.setenv("FAKE_CLAUDE_AUTH_STDOUT", '{"loggedIn": false}')
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    cold = client.get("/healthz").json()  # kicks the refresh but returns immediately
    assert cold["claude_login_ok"] is True  # quiet — not yet probed
    assert cold["claude_login_method"] is None
    client.app.state.login_status_cache.wait_for_pending_refresh()
    warm = client.get("/healthz").json()
    assert warm["claude_login_ok"] is False  # real result once the probe lands


def test_healthz_logged_in_via_api_key_helper_without_creds_file(runner_config, monkeypatch):
    # #838 regression: an apiKeyHelper/API-key deployment has NO .credentials.json yet
    # is fully logged in. The CLI signal must report logged-in (a creds-file check
    # would false-alarm "not logged in" here — the exact bug this approach avoids).
    config, claude_json = runner_config
    monkeypatch.setenv(
        "FAKE_CLAUDE_AUTH_STDOUT", '{"loggedIn": true, "authMethod": "apiKeyHelper"}'
    )
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    body = _healthz_after_probe(client)
    assert body["claude_login_ok"] is True
    assert body["claude_login_method"] == "apiKeyHelper"
    assert body["claude_login_expires_at"] is None  # non-OAuth -> no creds file read


def test_healthz_oauth_login_surfaces_expiry_but_never_token(runner_config, monkeypatch):
    # #838: claude.ai OAuth + a readable .credentials.json -> proactively surface the
    # expiry, but the token value must never appear in the response.
    config, claude_json = runner_config
    creds = claude_json.parent / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    expires_at = int(time.time() * 1000) + 3_600_000
    creds.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-secret", "expiresAt": expires_at}})
    )
    monkeypatch.setenv("FAKE_CLAUDE_AUTH_STDOUT", '{"loggedIn": true, "authMethod": "claude.ai"}')
    client = TestClient(create_app(config, runner=SessionRunner(config, claude_json=claude_json)))
    body = _healthz_after_probe(client)
    assert body["claude_login_ok"] is True
    assert body["claude_login_expires_at"] == expires_at
    # Re-read to assert the token never appears in the response text either.
    assert "tok-secret" not in client.get("/healthz").text


def test_api_login_status_requires_auth(runner_config):
    # #838: the badge's dedicated endpoint is an /api/* route, so the guard middleware
    # gates it like every other one — unauthenticated gets 401 (never leaks login state).
    client = _password_client(runner_config)
    assert client.get("/api/login-status").status_code == 401


def test_api_login_status_reads_cache_without_probing(runner_config):
    # #838: the endpoint returns ONLY the cached login fields and must NOT run a probe
    # (no `claude --version`, no `claude auth status`) on the request path. Inject a
    # cache stub whose read() returns a known status and counts calls; assert the
    # endpoint echoes exactly those three fields and only ever reads the cache.
    from clauster import login_status

    config, claude_json = runner_config

    class _StubCache:
        def __init__(self):
            self.reads = 0

        def read(self):
            self.reads += 1
            return login_status.LoginStatus(False, "apiKeyHelper", None, "logged out")

    fake = _StubCache()
    # auth is off in runner_config, so the endpoint is reachable without logging in.
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    with TestClient(app) as c:
        c.app.state.login_status_cache = fake
        resp = c.get("/api/login-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "claude_login_ok": False,
        "claude_login_method": "apiKeyHelper",
        "claude_login_expires_at": None,
    }
    assert fake.reads == 1  # the endpoint read the cache exactly once, ran no probe


# ----- audited coverage gaps (2026-07 audit) --------------------------------


def test_cookie_secure_auto_over_https(runner_config):
    # app.py 551-552: under cookie_secure "auto", a request that arrives over https
    # (Clauster terminating TLS itself) ships the session cookie with Secure —
    # the auto mode must never downgrade an https deployment to a sniffable cookie.
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = ["https://testserver"]
    client = TestClient(
        create_app(config, runner=SessionRunner(config, claude_json=claude_json)),
        base_url="https://testserver",
    )
    resp = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": "https://testserver"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert "secure" in resp.headers["set-cookie"].lower()


def test_throttle_shared_backoff_elapsed_allows():
    # app.py 230->232: past the global ceiling but with the backoff interval already
    # elapsed since the last shared failure, the attempt is allowed with no wait —
    # the shared path throttles to a crawl, it never becomes a permanent lockout.
    throttle = LoginThrottle(global_ceiling=1, backoff_cap_seconds=60.0)
    now = time.monotonic()
    throttle._global = [now - 50.0, now - 49.0, now - 48.0]  # over ceiling, long quiet
    allowed, wait = throttle.allowed(None, shared=True, global_backoff=True)
    assert allowed is True and wait == 0.0


def test_throttle_record_failure_without_key_is_noop():
    # app.py 252->exit: a non-shared failure with no distinguishable key records
    # nothing — neither the per-key map nor the global window may grow.
    throttle = LoginThrottle()
    throttle.record_failure(None, global_backoff=False)
    assert throttle._failures == {} and throttle._global == []


def test_throttle_reset_none_is_noop():
    # app.py 257->exit: reset(None) must not clear anyone else's failure window.
    throttle = LoginThrottle()
    throttle._failures["10.0.0.9"] = [1.0]
    throttle.reset(None)
    assert throttle._failures == {"10.0.0.9": [1.0]}
