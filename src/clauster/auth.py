"""Authentication primitives for the v0.2 auth foundation (spec §4, D12/D13).

Mostly pure functions and small helpers, plus the stateful in-process
:class:`LoginThrottle` brute-force limiter — deliberately free of any
FastAPI/Starlette import so the security-sensitive logic is unit-testable in
isolation. The web wiring (middleware, routes, cookie handling) lives in
``app.py`` and the ``routes/*.py`` modules; the cookie names and the elevation
window are defined here (below) as the single source both of them read.

Four trust paths:
  - password login  -> signed-cookie session  (``issue_session`` / ``read_session``)
  - API token        -> hashed bearer credential (also the ``/metrics`` scrape token)
                        (``mint_token`` / ``mint_metrics_token`` / ``hash_token`` /
                         ``verify_token`` / ``parse_bearer``)
  - reverse proxy    -> peer-IP allowlist + HMAC-signed header
                        (``peer_trusted`` / ``verify_proxy_hmac``)
                        (``forwarded_client_ip`` only labels the client for the login
                        throttle and the logs; it is not a trust path)
  - cross-site guard -> strict Origin allowlist
                        (``build_allowed_origins`` / ``normalize_origin``)
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import secrets
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .atomicio import atomic_write_text, ensure_private_dir, fsync_dir
from .config import _LOOPBACK_HOSTS, ClausterConfig, _read_secret_file

_SESSION_SALT = "clauster-session"
# Distinct salt for step-up elevation tokens (#978): the same signing secret with
# a different salt makes an elevation token and a session cookie cryptographically
# non-interchangeable — neither verifies in the other's slot.
_ELEVATION_SALT = "clauster-elevation"
# A real argon2id hash used to keep verify timing constant when no password is
# configured — defends against a "no password set" oracle.
_DUMMY_HASH = PasswordHasher().hash("clauster-dummy-do-not-use")

# The elevation unlock window and the single-user actor. These are the single source
# (#1523): the config-write routes stamp the audit actor from here, so it cannot drift
# across modules. The cookie NAMES are per-instance -- see :func:`cookie_names`.
ELEVATION_MAX_AGE_SECONDS = 600  # 10-minute unlock window; re-prove the password after
SESSION_USER = "admin"  # single-user in v0.2; multi-user is v0.3


# ----- cookie names ---------------------------------------------------------


class CookieNames(NamedTuple):
    """The per-instance session and step-up elevation cookie names."""

    session: str
    # Step-up re-auth cookie for the privileged Tier-B "Advanced" config surface (#978):
    # short-lived, distinct from the session cookie, and only ever consulted by the
    # Tier-B config-write routes — never a general access credential.
    elevation: str


def cookie_names(state_dir: Path) -> CookieNames:
    """Return this instance's cookie names, suffixed with a short hash of ``state_dir``.

    Browsers scope cookies by domain and path, never by port (#1121). Two instances on
    one host at different ports would otherwise share one ``clauster_session`` cookie,
    and a login on one evicted the other's session. ``state_dir`` is already the
    per-instance axis (database, ``session.secret``, epoch), so its resolved path names
    the cookies. The name is stable across restarts of the same deployment.

    This is the single source for both names (#1523): ``create_app`` calls it once and
    publishes the result, ``_authenticate`` and ``require_elevated`` read the cookies by
    it, and ``routes/login.py`` sets and clears them by it. A cookie under any other
    name, including the pre-#1121 unsuffixed ``clauster_session``, is never read, so it
    authenticates nothing.
    """
    resolved = Path(state_dir).expanduser().resolve()
    tag = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:12]
    return CookieNames(session=f"clauster_session_{tag}", elevation=f"clauster_elevation_{tag}")


# The pre-#1121 unsuffixed names. Never READ (a cookie under them authenticates nothing);
# ``/logout`` only deletes them. One-release transition: remove after the next release.
LEGACY_COOKIE_NAMES = ("clauster_session", "clauster_elevation")


# ----- session secret -----------------------------------------------------


def _session_secret_from_env() -> tuple[str, str] | None:
    """Return ``(secret, source_var)`` from the environment, or None if unset.

    ``CLAUSTER_SESSION_SECRET_FILE`` (file contents win, trailing whitespace stripped,
    fail-closed on a missing/empty/non-UTF-8 file via the shared
    :func:`clauster.config._read_secret_file`) keeps the secret out of the process
    environment for Docker/K8s/Vault ``/run/secrets`` deploys; otherwise the plain
    ``CLAUSTER_SESSION_SECRET`` is used unchanged. The returned source-var name lets
    the caller name the *actual* variable in a downstream error.
    """
    file_path = os.environ.get("CLAUSTER_SESSION_SECRET_FILE", "").strip()
    if file_path:
        return _read_secret_file("CLAUSTER_SESSION_SECRET_FILE", file_path), (
            "CLAUSTER_SESSION_SECRET_FILE"
        )
    plain = os.environ.get("CLAUSTER_SESSION_SECRET")
    if plain:
        return plain, "CLAUSTER_SESSION_SECRET"
    return None


def load_or_create_secret(state_dir: Path) -> bytes:
    """Return the session-signing secret.

    ``CLAUSTER_SESSION_SECRET`` (or its ``CLAUSTER_SESSION_SECRET_FILE`` indirection)
    wins (lets ephemeral-FS deploys keep sessions across restarts). Otherwise
    read/create ``state_dir/session.secret`` with ``O_CREAT|O_EXCL`` at mode 0600 so
    it's never briefly world-readable.

    Concurrent starts converge on the single ``O_EXCL`` winner's 32-byte secret and
    both the write and its parent-directory entry are ``fsync``-durable; a loser waits
    out the winner's write (and refuses a truncated key) rather than reading a
    half-written file and booting with a different/short signing key.

    Never boots on a short signing key: raises ``ValueError`` when an env-supplied
    secret is under 32 bytes, and ``RuntimeError`` (from :func:`_read_existing_secret`)
    when an existing ``session.secret`` stays truncated or unreadable.
    """
    from_env = _session_secret_from_env()
    if from_env is not None:
        value, source_var = from_env
        raw = value.encode("utf-8")
        if len(raw) < 32:
            raise ValueError(
                f"{source_var} must be at least 32 bytes; "
                'generate one with `python -c "import secrets; print(secrets.token_hex(32))"`.'
            )
        return raw
    state_dir = state_dir.expanduser()
    ensure_private_dir(state_dir)  # holds the secret — tighten even a pre-existing dir to 0700
    path = state_dir / "session.secret"
    # O_BINARY (Windows-only; 0 on POSIX) keeps os.write from translating any
    # 0x0A byte in the random secret into 0x0D 0x0A — which would corrupt ~12% of
    # secrets and break session persistence across restarts on Windows.
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_existing_secret(path)
    try:
        secret = secrets.token_bytes(32)
        if os.write(fd, secret) != len(secret):
            raise OSError(f"short write creating {path}")
        os.fsync(
            fd
        )  # durable across a crash (a racing loser already sees the write via the page cache)
        # fsync the file alone persists its data but not the directory entry that names it;
        # without this a crash could drop the new secret and rotate every session's key.
        fsync_dir(state_dir)
        return secret
    finally:
        os.close(fd)


# How long a loser of the session.secret O_EXCL race waits for the winner to finish
# writing the 32 bytes before giving up (100 * 10ms = 1s) — never boot on a partial key.
_SECRET_READ_ATTEMPTS = 100
_SECRET_READ_DELAY = 0.01


def _read_existing_secret(path: Path) -> bytes:
    """Read a ``session.secret`` another process created, waiting out a half-written file.

    The ``O_EXCL`` winner creates the file empty, then writes the 32 bytes — a loser
    that raced in can momentarily read 0 or partial bytes. Retry until the full secret
    lands, and refuse a persistently-truncated one rather than boot with a short key.
    """
    last_err: OSError | None = None
    for _ in range(_SECRET_READ_ATTEMPTS):
        try:
            data = path.read_bytes()
        except OSError as exc:
            last_err = exc  # distinguish "unreadable" from "truncated" in the message
            data = b""
        if len(data) >= 32:
            return data
        time.sleep(_SECRET_READ_DELAY)
    detail = f" (last read error: {last_err})" if last_err is not None else ""
    raise RuntimeError(
        f"session secret at {path} is truncated or unreadable{detail}; refusing a short "
        "signing key — delete it to regenerate."
    )


# ----- passwords -----------------------------------------------------------


def make_hasher() -> PasswordHasher:
    """Build an argon2id password hasher with the library's default cost params."""
    return PasswordHasher()  # library defaults: argon2id, sane time/memory cost


def hash_password(hasher: PasswordHasher, plaintext: str) -> str:
    """Hash ``plaintext`` into an argon2id encoded string for ``auth.password_hash``."""
    return hasher.hash(plaintext)


def verify_password(hasher: PasswordHasher, stored_hash: str | None, attempt: str) -> bool:
    """Constant-time-ish password check.

    Always runs a real argon2 verify (against a dummy hash when none is
    configured) so the absence of a password isn't observable via timing, and
    never authenticates against the dummy.
    """
    target = stored_hash or _DUMMY_HASH
    try:
        hasher.verify(target, attempt)
    except (VerificationError, InvalidHashError):
        return False
    # Only a REAL configured hash may authenticate. A falsy stored_hash — None OR the
    # empty string — means no password is set: the verify above still ran against the
    # dummy to keep timing constant, but a match against that source-visible dummy must
    # never grant access (else its literal plaintext would be a working credential).
    return bool(stored_hash)


# ----- API tokens (inbound Bearer credential, #360) ------------------------

# A self-identifying prefix on the raw token: greppable for log redaction
# (see redact._SECRET_RES) and unmistakable in an operator's clipboard. The
# secret part is 32 bytes of urlsafe base64 (~43 chars, 256 bits of entropy).
_TOKEN_PREFIX = "clauster_pat_"  # noqa: S105 — a label, not a secret


def mint_token() -> tuple[str, str]:
    """Return ``(raw_token, hash)`` for a fresh API token.

    The raw token is shown to the operator exactly once (it is never stored);
    only the hash is persisted in ``auth.api_token_hash``. SHA-256 is the right
    primitive here — a 256-bit random needs no slow KDF (unlike a low-entropy
    password), and a per-request argon2 verify would tax every API call.
    """
    raw = _TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def mint_metrics_token() -> tuple[str, str]:
    """Return ``(raw_token, hash)`` for a fresh ``/metrics`` scrape token (#473).

    Like ``mint_token``, the raw token is shown to the operator exactly once and
    only the hash is persisted (in ``observability.metrics_token_hash``). It shares
    the ``clauster_pat_`` prefix so log redaction (``redact._SECRET_RES``) and the
    same SHA-256 at-rest form apply uniformly to every clauster bearer credential.
    Delegates to ``mint_token`` so the two stay in sync automatically.
    """
    return mint_token()


def hash_token(raw: str) -> str:
    """SHA-256 hex digest of a raw API token (the at-rest form)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_token(presented: str | None, stored_hash: str | None) -> bool:
    """Constant-time check that ``presented`` matches the configured token hash.

    Fail-closed: returns False when no token is configured (``stored_hash`` is
    None/empty) or none is presented. When both are present the digests are
    compared with ``hmac.compare_digest``, so a mismatch leaks nothing about the
    stored value.
    """
    if not presented or not stored_hash:
        return False
    return hmac.compare_digest(hash_token(presented), stored_hash)


def parse_bearer(header_value: str | None) -> str | None:
    """Extract the credential from an ``Authorization: Bearer <token>`` header.

    Returns None on absence/malformation (wrong scheme, missing/empty credential,
    or a credential containing an embedded space) rather than raising. The scheme
    match is case-insensitive per RFC 7235; the credential is rejected on an
    embedded space since RFC 6750 §2.1 restricts ``b64token`` to a space-free set.
    """
    if not header_value:
        return None
    scheme, _, credential = header_value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    credential = credential.strip()
    if not credential or " " in credential:
        return None
    return credential


# ----- sessions ------------------------------------------------------------


def make_serializer(secret: bytes) -> URLSafeTimedSerializer:
    """Build the timed serializer used to sign/verify session cookies."""
    return URLSafeTimedSerializer(secret, salt=_SESSION_SALT)


def make_elevation_serializer(secret: bytes) -> URLSafeTimedSerializer:
    """Build the timed serializer for step-up elevation tokens (#978).

    Uses the same signing ``secret`` as the session serializer but a **distinct
    salt** (:data:`_ELEVATION_SALT`), so a session cookie and an elevation token
    are cryptographically non-interchangeable: one presented in the other's slot
    fails signature verification and reads as absent. Elevation gates only the
    privileged Tier-B config-write surface, never general access.
    """
    return URLSafeTimedSerializer(secret, salt=_ELEVATION_SALT)


def issue_session(serializer: URLSafeTimedSerializer, user: str, epoch: int = 0) -> str:
    """Sign a session cookie carrying the user and the issuing ``epoch``.

    The epoch lets ``read_session`` reject cookies issued before the last
    server-side revocation (see ``bump_epoch``) — turning logout into actual
    revocation rather than a client-side cookie delete.
    """
    return serializer.dumps({"u": user, "e": epoch})


def issue_elevation(serializer: URLSafeTimedSerializer, user: str, epoch: int = 0) -> str:
    """Sign a short-lived step-up elevation token (#978).

    Same payload shape and epoch-revocation semantics as :func:`issue_session`,
    but signed with the elevation serializer's distinct salt so it can never be
    read as a session cookie (and vice versa). A logout bump invalidates
    outstanding elevation tokens too, since they embed the same epoch.
    """
    return serializer.dumps({"u": user, "e": epoch})


def _load_signed_user(
    serializer: URLSafeTimedSerializer,
    token: str | None,
    max_age: int,
    current_epoch: int,
) -> str | None:
    """Verify a timed, epoch-stamped user token; return the user or None.

    Shared core of :func:`read_session` / :func:`read_elevation`: rejects an
    absent / expired / tampered / wrong-key / pre-revocation token. The caller's
    serializer salt selects which token family is accepted — the two salts make
    session cookies and elevation tokens non-interchangeable. A token whose
    embedded epoch is below ``current_epoch`` was issued before a revocation bump
    and is rejected; a token predating the epoch field reads as epoch 0.
    """
    if not token:
        return None
    try:
        data = serializer.loads(token, max_age=max_age)
    except BadSignature:  # covers SignatureExpired (subclass) too
        return None
    if not isinstance(data, dict):
        return None
    try:
        token_epoch = int(data.get("e", 0))
    except (TypeError, ValueError):
        token_epoch = 0
    if token_epoch < current_epoch:
        return None  # issued before the last revocation
    return data.get("u")


def read_session(
    serializer: URLSafeTimedSerializer,
    token: str | None,
    max_age: int,
    *,
    current_epoch: int = 0,
) -> str | None:
    """Return the session user, or None if absent/expired/tampered/wrong-key/revoked.

    A cookie whose embedded epoch is below ``current_epoch`` was issued before a
    revocation bump and is rejected. Cookies predating the epoch feature (no
    ``e`` field) read as epoch 0, so they stay valid until the first bump.
    """
    return _load_signed_user(serializer, token, max_age, current_epoch)


def read_elevation(
    serializer: URLSafeTimedSerializer,
    token: str | None,
    max_age: int,
    *,
    current_epoch: int = 0,
) -> str | None:
    """Return the elevated user, or None if absent/expired/tampered/revoked (#978).

    Same shape and epoch-revocation semantics as :func:`read_session`, but the
    serializer carries the distinct :data:`_ELEVATION_SALT`, so a session cookie
    presented here (or an elevation token presented as a session) fails signature
    verification and reads as ``None``.
    """
    return _load_signed_user(serializer, token, max_age, current_epoch)


# ----- session epoch (logout revocation) -----------------------------------


def read_epoch(state_dir: Path) -> int:
    """Return the current session epoch; a missing/corrupt file means 0 (no revocation yet).

    Never raises — a fresh deploy simply starts at epoch 0.
    """
    path = state_dir.expanduser() / "session.epoch"
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, OSError, ValueError):
        return 0


def bump_epoch(state_dir: Path, floor: int = 0) -> int:
    """Atomically increment + persist the session epoch; return the new value.

    Bumping invalidates every previously-issued cookie (their embedded epoch is
    now stale), so logout becomes a genuine "log out everywhere" revocation that
    a captured cookie can't survive. Atomic write mirrors ``state.StateStore``.

    The new value is ``max(on-disk epoch, floor) + 1``. ``floor`` is the caller's
    last-known epoch — the in-memory ``app.state.session_epoch``, authoritative
    for the running process. Flooring against it means a transient read error or
    a corrupt on-disk value can never *lower* the epoch (which would un-revoke
    previously-revoked cookies), so the read can stay lenient and logout never
    has to fail to preserve the revocation guarantee. A missing/empty file reads
    as 0; the floor carries the real value.
    """
    state_dir = state_dir.expanduser()
    path = state_dir / "session.epoch"
    try:
        text = path.read_text(encoding="utf-8").strip()
        disk = int(text) if text else 0
    except (FileNotFoundError, OSError, ValueError):
        disk = 0  # unreadable/corrupt: rely on the floor, never regress
    new_value = max(disk, floor) + 1
    atomic_write_text(path, str(new_value))  # ensures the dir is 0700, fsync-before-replace
    return new_value


# ----- reverse-proxy HMAC (D13) -------------------------------------------


def verify_proxy_hmac(
    secret: str | None,
    header_value: str | None,
    remote_user: str | None,
    method: str,
    path: str,
    window: int,
    *,
    now: int | None = None,
) -> bool:
    """Verify ``X-Proxy-Auth: t=<unix>,v1=<hex>``.

    The signature commits to ``user:t:method:path`` so a captured token can't be
    replayed against a different endpoint, and is only valid within ``window``
    seconds. Returns False on any malformation rather than raising.
    """
    if not secret or not header_value or not remote_user:
        return False
    parts = dict(p.split("=", 1) for p in header_value.split(",") if "=" in p)
    t_raw, sig = parts.get("t"), parts.get("v1")
    if t_raw is None or sig is None:
        return False
    try:
        t = int(t_raw)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if abs(current - t) > window:
        return False
    # `sig` comes straight off the X-Proxy-Auth header, and Starlette decodes header bytes as
    # latin-1 — so a non-ASCII byte reaches this as a non-ASCII str, and compare_digest raises
    # TypeError on one. That contradicted this function's own "returns False on any
    # malformation rather than raising" and 500'd instead. `expected` is a hexdigest, so it is
    # ASCII by construction and a non-ASCII candidate can never be correct; rejecting it here
    # leaks only ASCII-ness, never any part of the signature. Same defect class as the setup
    # wizard's token gate, which this PR closes.
    if not sig.isascii():
        return False
    msg = f"{remote_user}:{t}:{method}:{path}".encode()
    expected = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


# ----- origins (CSRF + WS, D12) -------------------------------------------


def normalize_origin(origin: str) -> str:
    """scheme://host[:port] lowercased, default port elided, no trailing slash.

    IPv6 hosts are re-bracketed: ``urlsplit`` strips the brackets from
    ``http://[::1]`` (``.hostname`` -> ``::1``), so without this an IPv6 loopback
    origin would normalize to the malformed ``http://::1`` and never match the
    allowlist.
    """
    cleaned = origin.strip().rstrip("/")
    try:
        parts = urlsplit(cleaned)
        scheme, host, port = parts.scheme, parts.hostname, parts.port
    except ValueError:
        # A malformed Origin — e.g. an out-of-range or non-numeric port, which
        # urlsplit.port raises ValueError on — can't match a real allowlist entry.
        # Return the cleaned form so the caller rejects it (403) instead of 500ing
        # on an attacker-supplied header (the validate_clone_url .port class, #122).
        return cleaned.lower()
    if not scheme or not host:
        return cleaned.lower()
    scheme, host = scheme.lower(), host.lower()
    if ":" in host:  # IPv6 literal — urlsplit dropped the surrounding brackets
        host = f"[{host}]"
    default = {"http": 80, "https": 443}.get(scheme)
    if port is None or port == default:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def build_allowed_origins(config: ClausterConfig) -> set[str]:
    """Origins permitted for unsafe-method CSRF checks and WS handshakes.

    Loopback binds auto-allow 127.0.0.1/localhost; a non-loopback bind (incl.
    0.0.0.0) auto-allows nothing — the operator must list the real public
    origin(s) in ``auth.allowed_origins`` (a bind host of 0.0.0.0 tells us
    nothing about the browser-facing origin).
    """
    origins: set[str] = set()
    if config.host in _LOOPBACK_HOSTS:
        # Include the IPv6 loopback literal — a browser hitting http://[::1]:port
        # sends that as its Origin, and without it the CSRF/WS check would reject a
        # legitimate loopback request.
        for h in ("127.0.0.1", "localhost", "[::1]"):
            origins.add(normalize_origin(f"http://{h}:{config.port}"))
            origins.add(normalize_origin(f"https://{h}:{config.port}"))
    for extra in config.auth.allowed_origins:
        origins.add(normalize_origin(extra))
    return origins


# ----- peer IP (reverse-proxy allowlist) ----------------------------------


def peer_ip(request) -> str | None:
    """Return the socket peer IP (duck-typed Starlette Request; no import needed).

    A seam so tests can monkeypatch the trusted-peer decision. Never derived
    from X-Forwarded-For — uvicorn is pinned with proxy_headers=False so
    ``request.client.host`` is always the real peer.
    """
    client = getattr(request, "client", None)
    return client.host if client else None


def peer_trusted(ip: str | None, trusted_ips: list[str]) -> bool:
    """Whether ``ip`` falls within any ``trusted_ips`` entry (IP or CIDR)."""
    if not ip or not trusted_ips:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped  # normalize ::ffff:127.0.0.1 -> 127.0.0.1
    for entry in trusted_ips:
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if addr.version == net.version and addr in net:
            return True
    return False


def forwarded_client_ip(
    peer: str | None, forwarded_for: list[str], trusted_proxies: list[str]
) -> str | None:
    """Return the client IP a trusted proxy reports in ``X-Forwarded-For``, else ``None``.

    Used only to key the login throttle and to label log lines (TASK-594): never an auth
    input, and it never replaces :func:`peer_ip` -- every :func:`peer_trusted` gate keeps
    checking the real socket peer. ``forwarded_for`` is every ``X-Forwarded-For`` header
    value in arrival order.

    Fails toward the socket peer: ``None`` unless ``peer`` is itself in ``trusted_proxies``,
    so a forged header from any other peer changes nothing. The walk goes right to left,
    because each proxy appends the address it saw and only the right-hand entries were
    written by a proxy we trust. It skips entries that are trusted proxies and returns the
    first one that is not. A malformed or empty entry ends the walk with ``None``: nothing
    to its left can be attributed to a trusted hop. A scoped IPv6 entry (``fe80::1%eth0``)
    counts as malformed: no proxy appends a zone ID, and its free text would reach the log.
    A chain of only trusted proxies also gives ``None`` (no client to report).
    """
    if not peer_trusted(peer, trusted_proxies):
        return None
    for raw in reversed(",".join(forwarded_for).split(",")):
        try:
            addr = ipaddress.ip_address(raw.strip())
        except ValueError:
            return None
        if isinstance(addr, ipaddress.IPv6Address) and addr.scope_id is not None:
            return None
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped  # one key per client, however the proxy spells it
        client = str(addr)
        if not peer_trusted(client, trusted_proxies):
            return client
    return None


class LoginThrottle:
    """In-process failed-login limiter: a per-key hard lock + a global backoff fallback.

    The per-key window (``max_failures`` within ``window_seconds``) precisely limits a
    *distinguishable* client — a direct peer IP, or a reverse-proxy-asserted user. But
    behind a trusted reverse proxy that asserts no user, every login shares the proxy's
    socket IP, so a per-IP lock would lock **everyone** out (one attacker DoSing all
    users). For that shared-IP case the caller passes ``shared=True``: the per-key lock
    is skipped and only the **global backoff** applies — once shared-path failures exceed
    ``global_ceiling`` in the window, attempts must wait an exponentially-growing interval
    (surfaced as ``429`` + ``Retry-After``), degrading a flood to a delay rather than a
    blanket lockout a legitimate user can never get past. A direct client and the shared
    path are independent: a shared-proxy flood never 429s a distinguishable direct client,
    and vice versa.

    A client IP that a listed ``auth.trusted_proxies`` peer reports (TASK-594) gets BOTH:
    the caller passes ``global_backoff=True``, so it is held to its own per-key lock and
    also counts toward, and is checked against, the same global ceiling. Without that, an
    attacker who rotates source addresses behind the proxy would get a fresh per-key budget
    each time and never meet the global ceiling that all proxied traffic hit before.

    In-process only: the counters reset on restart and are **not** shared across workers
    or replicas. For an internet-exposed deployment a fronting IdP/IAP (or the
    reverse-proxy auth) is the real control; this is brute-force friction, not an
    account-security boundary.
    """

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: int = 300,
        *,
        global_ceiling: int = 20,
        backoff_cap_seconds: float = 60.0,
    ) -> None:
        """Set the per-key threshold/window and the global-backoff ceiling/cap."""
        self._max = max_failures
        self._window = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._global: list[float] = []
        self._global_ceiling = global_ceiling
        self._backoff_cap = backoff_cap_seconds

    def allowed(
        self, key: str | None, *, shared: bool = False, global_backoff: bool
    ) -> tuple[bool, float]:
        """Return ``(allowed, retry_after_seconds)`` for a login attempt from ``key``.

        A ``shared`` proxy IP is governed only by the global backoff, a direct client only
        by its per-key window — so a shared-proxy flood never spills over to 429 a direct
        client (or vice versa). ``global_backoff`` adds the global check to a per-key
        client (a forwarded client behind a trusted proxy); ``shared`` always implies it.
        """
        now = time.monotonic()
        if shared or global_backoff:
            # Global backoff: past the ceiling, require an exponentially-growing gap since
            # the last failure (capped), so a proxied flood can't lock everyone out but is
            # still throttled to a crawl.
            self._global = [t for t in self._global if now - t < self._window]
            over = len(self._global) - self._global_ceiling
            if over > 0 and self._global:
                backoff = min(self._backoff_cap, 2.0 ** min(over, 30))
                wait = backoff - (now - self._global[-1])
                if wait > 0:
                    return False, wait
        if shared:
            return True, 0.0
        # Per-key hard lock for a distinguishable client.
        if key:
            recent = [t for t in self._failures.get(key, []) if now - t < self._window]
            if recent:
                self._failures[key] = recent
            else:
                # Evict instead of leaving a permanent ``key: []`` — otherwise a
                # failed-login flood from many distinct IPs leaks one empty entry per IP.
                self._failures.pop(key, None)
            if len(recent) >= self._max:
                return False, float(self._window)
        return True, 0.0

    def record_failure(
        self, key: str | None, *, shared: bool = False, global_backoff: bool
    ) -> None:
        """Record one failed attempt: globally and/or per-key, as ``allowed`` checks them.

        Globally when ``shared`` or ``global_backoff``; per-key unless ``shared``. A
        forwarded client behind a trusted proxy is recorded in both.
        """
        now = time.monotonic()
        if shared or global_backoff:
            self._global = [t for t in self._global if now - t < self._window]
            self._global.append(now)
        if not shared and key:
            self._failures.setdefault(key, []).append(now)

    def reset(self, key: str | None) -> None:
        """Clear ``key``'s per-key failures (called on a successful login)."""
        if key is not None:
            self._failures.pop(key, None)
