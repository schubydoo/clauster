"""Trusted-proxy client IP: X-Forwarded-For read only from `auth.trusted_proxies` (TASK-594).

The derived client IP keys the login throttle and labels uvicorn's request log lines. It
never replaces the socket peer: `request.client`, `auth.peer_ip` and every
`peer_trusted(..., reverse_proxy.trusted_ips)` gate keep using the TCP peer, and a forged
header from any peer outside the list changes nothing.
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import logging
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from clauster import auth
from clauster.app import _ForwardedClientLogMiddleware, create_app
from clauster.config import AuthConfig, load_config
from clauster.logging_config import ForwardedClientFilter, forwarded_client, setup_logging
from clauster.routes.login import _throttle_key
from clauster.runner import SessionRunner

PASSWORD = "hunter2"
_PW_HASH = auth.hash_password(auth.make_hasher(), PASSWORD)
ORIGIN = "http://testserver"
PROXY = "10.0.0.2"  # the trusted proxy's socket IP
OUTSIDER = "198.51.100.7"  # a peer that is in no allowlist


# ----- auth.forwarded_client_ip ---------------------------------------------------------------


@pytest.mark.parametrize(
    "peer,xff,trusted,expected",
    [
        # Only a trusted socket peer is read at all.
        (PROXY, ["203.0.113.5"], [PROXY], "203.0.113.5"),
        (OUTSIDER, ["203.0.113.5"], [PROXY], None),  # forged header from an untrusted peer
        (None, ["203.0.113.5"], [PROXY], None),
        ("testclient", ["203.0.113.5"], [PROXY], None),  # a non-IP peer is never trusted
        (PROXY, ["203.0.113.5"], [], None),  # feature off
        # Right-most entry that is not itself a trusted proxy.
        (PROXY, ["203.0.113.66, 203.0.113.5"], [PROXY], "203.0.113.5"),
        (PROXY, ["203.0.113.5, 10.0.0.9"], [PROXY, "10.0.0.0/24"], "203.0.113.5"),
        # Multiple headers join in arrival order: the client's own header comes first, the
        # proxy's appended one last, so the forged left-hand value is never chosen.
        (PROXY, ["1.1.1.1", "203.0.113.5"], [PROXY], "203.0.113.5"),
        (PROXY, ["1.1.1.1, 2.2.2.2", "203.0.113.5, 10.0.0.9"], ["10.0.0.0/24"], "203.0.113.5"),
        # Empty / absent header.
        (PROXY, [], [PROXY], None),
        (PROXY, [""], [PROXY], None),
        (PROXY, ["   "], [PROXY], None),
        # A malformed or empty entry ends the walk: nothing to its left is attributable.
        (PROXY, ["203.0.113.5, garbage"], [PROXY], None),
        (PROXY, ["203.0.113.5,"], [PROXY], None),
        (PROXY, ["203.0.113.5, 10.0.0.9:443"], [PROXY, "10.0.0.9"], None),  # port = malformed
        (PROXY, ["203.0.113.5:4711"], [PROXY], None),
        (PROXY, ["unknown"], [PROXY], None),
        # ...but garbage LEFT of the client is never reached.
        (PROXY, ["garbage, 203.0.113.5"], [PROXY], "203.0.113.5"),
        # Whitespace around entries is tolerated.
        (PROXY, ["  203.0.113.5  "], [PROXY], "203.0.113.5"),
        # Every hop is a trusted proxy: no client to report.
        (PROXY, ["10.0.0.9, 10.0.0.8"], ["10.0.0.0/24"], None),
        (PROXY, [PROXY], [PROXY], None),
        # IPv6: peer, entries, CIDRs, and canonical form (one key per client).
        ("fd00::2", ["2001:db8::5"], ["fd00::/64"], "2001:db8::5"),
        ("fd00::2", ["2001:0db8:0000::0005"], ["fd00::2"], "2001:db8::5"),
        ("fd00::2", ["2001:db8::5, fd00::9"], ["fd00::/64"], "2001:db8::5"),
        ("fd00::2", ["[2001:db8::5]"], ["fd00::2"], None),  # bracketed form is malformed
        # A scoped entry is malformed: its zone ID is free text bound for the log.
        ("fd00::2", ['2001:db8::5%evil"x'], ["fd00::2"], None),
        ("fd00::2", ["fe80::1%eth0"], ["fd00::2"], None),
        # IPv4-mapped IPv6 normalizes on both the peer and the entry.
        ("::ffff:10.0.0.2", ["::ffff:203.0.113.5"], [PROXY], "203.0.113.5"),
        (PROXY, ["203.0.113.5, ::ffff:10.0.0.2"], [PROXY], "203.0.113.5"),
    ],
)
def test_forwarded_client_ip(peer, xff, trusted, expected):
    assert auth.forwarded_client_ip(peer, xff, trusted) == expected


def test_peer_ip_never_reads_x_forwarded_for():
    # AC3: the socket-peer seam is untouched by the new key.
    request = _request(OUTSIDER, xff="203.0.113.5")
    assert auth.peer_ip(request) == OUTSIDER
    assert request.client.host == OUTSIDER


# ----- config ---------------------------------------------------------------------------------


def test_trusted_proxies_defaults_empty():
    assert AuthConfig().trusted_proxies == []


def test_trusted_proxies_accepts_ips_and_cidrs():
    entries = ["10.0.0.2", "10.0.0.0/24", "fd00::/64", "::1"]
    assert AuthConfig(trusted_proxies=entries).trusted_proxies == entries


@pytest.mark.parametrize("bad", ["not-an-ip", "10.0.0.0/33", "10.0.0.2:443", ""])
def test_trusted_proxies_rejects_malformed_entry_at_load(bad):
    with pytest.raises(ValidationError):
        AuthConfig(trusted_proxies=["10.0.0.2", bad])


def test_trusted_proxies_loads_from_yaml_without_reverse_proxy(write_config):
    # The key stands alone: no reverse_proxy section, no auth.enabled.
    cfg = load_config(str(write_config("auth:\n  trusted_proxies: ['10.0.0.2']\n")))
    assert cfg.auth.trusted_proxies == ["10.0.0.2"]
    assert cfg.auth.reverse_proxy.enabled is False


def test_malformed_trusted_proxies_fails_the_load(write_config):
    with pytest.raises(ValueError, match="trusted_proxies"):
        load_config(str(write_config("auth:\n  trusted_proxies: ['10.0.0.300']\n")))


# ----- login throttle key ---------------------------------------------------------------------


def _request(peer: str, *, xff: str | list[str] | None = None, headers=None) -> Request:
    raw = []
    for value in [xff] if isinstance(xff, str) else xff or []:
        raw.append((b"x-forwarded-for", value.encode()))
    for k, v in (headers or {}).items():
        raw.append((k.lower().encode(), v.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/login",
            "headers": raw,
            "client": (peer, 40000),
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
        }
    )


def test_throttle_key_untrusted_peer_ignores_forged_header(runner_config):
    config, _ = runner_config
    config.auth.trusted_proxies = [PROXY]
    assert _throttle_key(config, _request(OUTSIDER, xff="203.0.113.5")) == (OUTSIDER, False, False)


def test_throttle_key_trusted_proxy_keys_per_client(runner_config):
    config, _ = runner_config
    config.auth.trusted_proxies = [PROXY]
    assert _throttle_key(config, _request(PROXY, xff="203.0.113.5")) == (
        "203.0.113.5",
        False,
        True,
    )


def test_throttle_key_trusted_proxy_without_usable_header_is_shared(runner_config):
    # Every client behind the proxy would share its IP, so no per-key lock on it.
    config, _ = runner_config
    config.auth.trusted_proxies = [PROXY]
    assert _throttle_key(config, _request(PROXY)) == (PROXY, True, True)
    assert _throttle_key(config, _request(PROXY, xff="garbage")) == (PROXY, True, True)
    assert _throttle_key(config, _request(PROXY, xff=PROXY)) == (PROXY, True, True)


def test_throttle_key_unchanged_without_trusted_proxies(runner_config):
    config, _ = runner_config
    assert _throttle_key(config, _request(PROXY, xff="203.0.113.5")) == (PROXY, False, False)
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    # TASK-42 behaviour stays: a reverse_proxy peer with no verified user is shared.
    assert _throttle_key(config, _request(PROXY, xff="203.0.113.5")) == (PROXY, True, True)


def test_throttle_key_reverse_proxy_peer_uses_forwarded_client(runner_config):
    # AC4: with reverse_proxy on (HMAC mode, no user asserted), a trusted_proxies peer now
    # keys per client instead of the shared global-only fallback.
    config, _ = runner_config
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    config.auth.trusted_proxies = [PROXY]
    assert _throttle_key(config, _request(PROXY, xff="203.0.113.5")) == (
        "203.0.113.5",
        False,
        True,
    )


def test_throttle_key_forwarded_ipv6_client_keys_on_its_64(runner_config):
    # One IPv6 host holds a whole /64: a per-address key would let it rotate addresses for
    # a fresh budget each time, where before TASK-594 proxied failures all hit the global
    # backoff. Both the plain and the reverse_proxy paths key on the /64.
    config, _ = runner_config
    config.auth.trusted_proxies = [PROXY]
    for xff in ("2001:db8:1:2::5", "2001:db8:1:2:ffff::9"):
        assert _throttle_key(config, _request(PROXY, xff=xff)) == (
            "2001:db8:1:2::/64",
            False,
            True,
        )
    assert _throttle_key(config, _request(PROXY, xff="2001:db8:1:3::5"))[0] == "2001:db8:1:3::/64"
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    key = _throttle_key(config, _request(PROXY, xff="2001:db8:1:2::77"))
    assert key == ("2001:db8:1:2::/64", False, True)


def test_ipv6_client_cannot_rotate_past_its_lock(runner_config):
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    codes = [_fail_login(client, xff=f"2001:db8:1:2::{i:x}") for i in range(1, 7)]
    assert codes == [401] * 5 + [429]


def test_throttle_key_hmac_user_still_wins(runner_config):
    from test_auth import _proxy_header

    config, _ = runner_config
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    config.auth.trusted_proxies = [PROXY]
    sig = _proxy_header("proxy-secret", "alice", "POST", "/login", int(time.time()))
    req = _request(PROXY, xff="203.0.113.5", headers={"Remote-User": "alice", "X-Proxy-Auth": sig})
    assert _throttle_key(config, req) == ("proxy-user:alice", False, False)


def _client(runner_config, peer: str, *, trusted_proxies: list[str]) -> TestClient:
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.trusted_proxies = trusted_proxies
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    return TestClient(app, client=(peer, 40000))


def _fail_login(client: TestClient, xff: str | None = None) -> int:
    headers = {"origin": ORIGIN}
    if xff is not None:
        headers["X-Forwarded-For"] = xff
    resp = client.post(
        "/login", data={"password": "wrong"}, headers=headers, follow_redirects=False
    )
    return resp.status_code


def test_forged_xff_from_untrusted_peer_keyed_by_socket_ip(runner_config):
    # AC5. An outsider rotates a fresh forged X-Forwarded-For per attempt. If the header were
    # read from an untrusted peer, each forged value would mint a fresh per-key budget and
    # the flood would never lock; keyed by the socket IP it locks after max_failures.
    client = _client(runner_config, OUTSIDER, trusted_proxies=[PROXY])
    codes = [_fail_login(client, xff=f"203.0.113.{i}") for i in range(6)]
    assert codes == [401] * 5 + [429]


def test_trusted_proxy_throttles_each_client_separately(runner_config):
    # AC4. Two clients behind one trusted proxy: one locks itself out, the other does not.
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    assert [_fail_login(client, xff="203.0.113.5") for _ in range(6)] == [401] * 5 + [429]
    assert _fail_login(client, xff="203.0.113.6") == 401  # its own fresh budget
    ok = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN, "X-Forwarded-For": "203.0.113.6"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    # A client cannot escape its lock by prepending a forged entry: the proxy appends the
    # real address on the right, and that is the one keyed.
    assert _fail_login(client, xff="198.51.100.99, 203.0.113.5") == 429


def test_rotating_forwarded_ips_still_hit_the_global_backoff(runner_config):
    # Each attempt arrives from a NEW forwarded IPv4 address, so no per-client key ever
    # reaches its own lock. The failures must still feed the global ceiling that all proxied
    # traffic hit before TASK-594 (default ceiling 20), or address rotation is unlimited.
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    codes = [_fail_login(client, xff=f"203.0.{i // 250}.{i % 250 + 1}") for i in range(60)]
    assert 429 in codes, "rotating forwarded IPs evaded the global backoff"
    assert codes.index(429) > 20  # not a per-key lock: each key failed at most once


def test_reauth_rotating_forwarded_ips_still_hit_the_global_backoff(runner_config):
    # The Tier-B step-up check shares the throttle: a stolen session behind the proxy must
    # not get an unlimited password budget by rotating X-Forwarded-For either.
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    ok = client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"origin": ORIGIN, "X-Forwarded-For": "203.0.113.1"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    codes = [
        client.post(
            "/api/reauth",
            json={"password": "wrong"},
            headers={"origin": ORIGIN, "X-Forwarded-For": f"198.18.{i // 250}.{i % 250 + 1}"},
        ).status_code
        for i in range(60)
    ]
    assert 429 in codes, "rotating forwarded IPs evaded the global backoff on reauth"
    assert codes.index(429) > 20


def test_rotating_ipv6_64s_still_hit_the_global_backoff(runner_config):
    # The /64 key stops rotation inside one /64; this covers an attacker with many /64s.
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    codes = [_fail_login(client, xff=f"2001:db8:{i:x}::1") for i in range(60)]
    assert 429 in codes


def test_forwarded_flood_does_not_429_a_direct_client(runner_config):
    # The TASK-42 independence still holds: the global ceiling applies to proxied traffic,
    # never to a distinguishable direct client.
    client = _client(runner_config, PROXY, trusted_proxies=[PROXY])
    for i in range(40):
        _fail_login(client, xff=f"203.0.113.{i + 1}")
    assert _fail_login(client, xff="203.0.113.250") == 429  # the proxied flood is throttled
    direct = TestClient(client.app, client=(OUTSIDER, 40000))
    assert _fail_login(direct) == 401  # a direct peer still gets its own budget


def test_throttle_global_backoff_applies_with_the_per_key_lock():
    t = auth.LoginThrottle(max_failures=3, window_seconds=300, global_ceiling=4)
    for _ in range(3):
        t.record_failure("203.0.113.5", global_backoff=True)
    # Its own per-key lock applies...
    assert t.allowed("203.0.113.5", global_backoff=True) == (False, 300.0)
    # ...and every failure also counted toward the global ceiling.
    assert len(t._global) == 3
    for i in range(2):
        t.record_failure(f"203.0.113.{10 + i}", global_backoff=True)
    allowed, wait = t.allowed("203.0.113.99", global_backoff=True)  # a fresh key
    assert allowed is False and 0.0 < wait <= 60.0
    # A direct client (no global_backoff) is still not affected by that ceiling.
    assert t.allowed("198.51.100.1", global_backoff=False) == (True, 0.0)


def test_shared_key_never_hits_a_per_key_lock_on_the_same_string():
    # With trusted_proxies=[A] and reverse_proxy.trusted_ips=[B], a client behind A can send
    # X-Forwarded-For: B and fail under the per-key "B". Logins from proxy B itself are
    # shared on key "B": they must see only the global backoff, never that per-key lock,
    # or one client locks out everyone behind B (the TASK-42 case).
    t = auth.LoginThrottle(max_failures=3, window_seconds=300, global_ceiling=100)
    for _ in range(3):
        t.record_failure("10.0.0.2", global_backoff=True)
    assert t.allowed("10.0.0.2", global_backoff=True)[0] is False  # the per-key lock is set
    assert t.allowed("10.0.0.2", shared=True, global_backoff=True) == (True, 0.0)


# ----- every peer_trusted gate stays on the socket peer (AC3) ---------------------------------


def _forward_auth_client(runner_config, peer: str) -> TestClient:
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.require_hmac = False
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.allowed_origins = [ORIGIN]
    # The outsider IS a trusted X-Forwarded-For source, but not a reverse_proxy peer.
    config.auth.trusted_proxies = [PROXY, OUTSIDER]
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    return TestClient(app, client=(peer, 40000))


def test_xff_naming_the_reverse_proxy_does_not_authenticate(runner_config):
    client = _forward_auth_client(runner_config, OUTSIDER)
    resp = client.get("/api/instances", headers={"Remote-User": "alice", "X-Forwarded-For": PROXY})
    assert resp.status_code == 401
    # Positive control: the same request from the real proxy socket authenticates.
    proxy = _forward_auth_client(runner_config, PROXY)
    assert proxy.get("/api/instances", headers={"Remote-User": "alice"}).status_code == 200


def test_xff_naming_the_reverse_proxy_does_not_make_the_cookie_secure(runner_config):
    config, claude_json = runner_config
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = _PW_HASH
    config.auth.allowed_origins = [ORIGIN]
    config.auth.reverse_proxy.enabled = True
    config.auth.reverse_proxy.trusted_ips = [PROXY]
    config.auth.reverse_proxy.shared_secret = "proxy-secret"
    config.auth.trusted_proxies = [PROXY, OUTSIDER]
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    headers = {"origin": ORIGIN, "X-Forwarded-For": PROXY, "X-Forwarded-Proto": "https"}
    resp = TestClient(app, client=(OUTSIDER, 40000)).post(
        "/login", data={"password": PASSWORD}, headers=headers, follow_redirects=False
    )
    assert resp.status_code == 303
    assert "secure" not in resp.headers["set-cookie"].lower()
    # Positive control: from the reverse_proxy peer itself the same headers do set Secure.
    resp = TestClient(app, client=(PROXY, 40000)).post(
        "/login", data={"password": PASSWORD}, headers=headers, follow_redirects=False
    )
    assert "secure" in resp.headers["set-cookie"].lower()


def test_reverse_proxy_gates_only_ever_see_the_socket_peer(runner_config, monkeypatch):
    # Spy on every peer_trusted call made against reverse_proxy.trusted_ips during
    # authenticated and login requests that carry an X-Forwarded-For: each must be the
    # socket peer, never the forwarded client.
    config, _ = runner_config
    client = _forward_auth_client(runner_config, PROXY)
    trusted_ips = config.auth.reverse_proxy.trusted_ips
    seen: list[str | None] = []
    real = auth.peer_trusted

    def spy(ip, nets):
        if nets is trusted_ips:
            seen.append(ip)
        return real(ip, nets)

    monkeypatch.setattr(auth, "peer_trusted", spy)
    xff = {"X-Forwarded-For": "203.0.113.5"}
    client.get("/api/instances", headers={"Remote-User": "alice", **xff})
    client.post("/login", data={"password": "x"}, headers={"origin": ORIGIN, **xff})
    assert seen and set(seen) == {PROXY}


# ----- log labelling --------------------------------------------------------------------------


def _access_record(client_addr: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (client_addr, "GET", "/", "1.1", 200),
        None,
    )


def test_filter_rewrites_only_the_matching_socket_peer():
    token = forwarded_client.set((f"{PROXY}:40000", "203.0.113.5"))
    try:
        rec = _access_record(f"{PROXY}:40000")
        assert ForwardedClientFilter().filter(rec) is True
        assert rec.getMessage() == f'203.0.113.5 via {PROXY}:40000 - "GET / HTTP/1.1" 200'
        other = _access_record(f"{OUTSIDER}:1")
        assert ForwardedClientFilter().filter(other) is True
        assert other.getMessage().startswith(f"{OUTSIDER}:1 - ")
        mapping = logging.LogRecord(
            "uvicorn.error", logging.INFO, __file__, 1, "%(a)s", None, None
        )
        mapping.args = {"a": f"{PROXY}:40000"}
        assert ForwardedClientFilter().filter(mapping) is True
        assert mapping.args == {"a": f"{PROXY}:40000"}
        bare = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "x", None, None)
        assert ForwardedClientFilter().filter(bare) is True
    finally:
        forwarded_client.reset(token)


def test_filter_is_a_no_op_without_a_forwarded_client():
    rec = _access_record(f"{PROXY}:40000")
    assert ForwardedClientFilter().filter(rec) is True
    assert rec.getMessage().startswith(f"{PROXY}:40000 - ")


@pytest.fixture
def logging_state():
    """Restore the global logging state that setup_logging and uvicorn change."""
    root = logging.getLogger()
    named = [logging.getLogger(n) for n in ("uvicorn.access", "uvicorn.error", "uvicorn.asgi")]
    saved = (root.level, list(root.handlers), [lg.level for lg in named])
    try:
        yield
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        for lg, level in zip(named, saved[2], strict=True):
            lg.setLevel(level)
            for f in [f for f in lg.filters if isinstance(f, ForwardedClientFilter)]:
                lg.removeFilter(f)


def test_setup_logging_installs_the_filter_once(logging_state):
    setup_logging("text")
    setup_logging("json")
    for name in ("uvicorn.access", "uvicorn.error"):
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, ForwardedClientFilter) for f in filters) == 1


def _run_middleware(scope: dict, trusted: list[str]) -> tuple[object, object]:
    seen: dict[str, object] = {}

    async def inner(scope, receive, send):
        seen["ctx"] = forwarded_client.get()
        seen["client"] = scope.get("client")

    async def outer():
        # Same task and context as the middleware, so a missing reset would show here.
        await _ForwardedClientLogMiddleware(inner, trusted_proxies=trusted)(scope, None, None)
        seen["after"] = forwarded_client.get()

    asyncio.run(outer())
    assert seen["after"] is None  # restored after the request
    return seen.get("ctx"), seen.get("client")


def _scope(kind: str, peer: str | None, xff: str | None) -> dict:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return {
        "type": kind,
        "headers": headers,
        "client": (peer, 40000) if peer else None,
    }


@pytest.mark.parametrize("kind", ["http", "websocket"])
def test_middleware_labels_a_trusted_proxy_request(kind):
    ctx, client = _run_middleware(_scope(kind, PROXY, "203.0.113.5"), [PROXY])
    assert ctx == (f"{PROXY}:40000", "203.0.113.5")
    assert client == (PROXY, 40000)  # scope["client"] is never rewritten


@pytest.mark.parametrize(
    "scope",
    [
        _scope("http", OUTSIDER, "203.0.113.5"),  # forged header, untrusted peer
        _scope("http", PROXY, None),  # trusted peer, no header
        _scope("http", None, "203.0.113.5"),  # no socket peer at all
        {"type": "lifespan"},
    ],
)
def test_middleware_leaves_everything_else_unlabelled(scope):
    ctx, _ = _run_middleware(scope, [PROXY])
    assert ctx is None


def test_middleware_is_not_installed_without_trusted_proxies(runner_config):
    config, claude_json = runner_config
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    assert not any(m.cls is _ForwardedClientLogMiddleware for m in app.user_middleware)
    config.auth.trusted_proxies = [PROXY]
    app = create_app(config, runner=SessionRunner(config, claude_json=claude_json))
    assert app.user_middleware[0].cls is _ForwardedClientLogMiddleware  # outermost


# ----- end to end: a real uvicorn server writes the request lines-------------------------------


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def _ws_handshake(port: int, xff: str) -> None:
    """Send a raw WebSocket upgrade to an unrouted path; uvicorn logs its 403."""
    # RFC 6455's sample nonce, built at runtime so the secret scan does not read a literal key.
    ws_key = base64.b64encode(b"the sample nonce").decode()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(
            (
                f"GET /ws/does-not-exist HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
                f"X-Forwarded-For: {xff}\r\n\r\n"
            ).encode()
        )
        s.recv(4096)


def _server_lines(write_config, tmp_path, trusted: str, xff: str) -> tuple[str, str]:
    """Return the HTTP access line and the WebSocket handshake line a real server wrote."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    cfg = write_config(
        f"port: {port}\nstate_dir: {tmp_path / '.s'}\nauth:\n  trusted_proxies: ['{trusted}']\n"
    )
    # The caller holds the logging_state fixture, which restores levels and filters.
    loggers = [logging.getLogger("uvicorn.access"), logging.getLogger("uvicorn.error")]
    capture = _Capture()
    setup_logging("text")
    for lg in loggers:
        lg.addHandler(capture)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(load_config(str(cfg))),
            log_level="info",
            log_config=None,
            # As __main__ pins it. uvicorn's own default (True, trusting 127.0.0.1) would
            # rewrite scope["client"] from the header before Clauster ever saw the request.
            proxy_headers=False,
        )
    )
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert time.monotonic() < deadline, "the test server did not start"
            time.sleep(0.05)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/static/does-not-exist", headers={"X-Forwarded-For": xff})
        conn.getresponse().read()
        conn.close()
        _ws_handshake(port, xff)

        def _find(marker: str) -> str | None:
            return next((ln for ln in capture.lines if marker in ln), None)

        deadline = time.monotonic() + 10
        while _find('"GET /static/') is None or _find('"WebSocket /ws/') is None:
            assert time.monotonic() < deadline, f"missing request lines: {capture.lines}"
            time.sleep(0.02)
        return _find('"GET /static/'), _find('"WebSocket /ws/')
    finally:
        server.should_exit = True
        t.join(20)
        sock.close()
        for lg in loggers:
            lg.removeHandler(capture)


def test_server_log_names_the_forwarded_client(write_config, tmp_path, logging_state):
    http_line, ws_line = _server_lines(write_config, tmp_path, "127.0.0.1", "203.0.113.5")
    assert http_line.startswith("203.0.113.5 via 127.0.0.1:"), http_line
    assert ws_line.startswith("203.0.113.5 via 127.0.0.1:"), ws_line


def test_server_log_keeps_the_socket_peer_for_an_untrusted_peer(
    write_config, tmp_path, logging_state
):
    # AC5: the same forged header from a peer outside trusted_proxies is not logged.
    for line in _server_lines(write_config, tmp_path, "10.9.9.9", "203.0.113.5"):
        assert line.startswith("127.0.0.1:"), line
        assert "203.0.113.5" not in line
