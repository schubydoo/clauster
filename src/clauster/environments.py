"""v0.3 ghost-environment reaper (spec §11 environments-management API).

Lists / archives the server-side bridge environments (``env_<ULID>``) that no
longer back a live bridge — the ghosts that clutter the claude.ai/code "New
session" selector after a bridge dies or a host restarts.

Safety, by construction:
  - credentials come from ONE documented file each (never a multi-location scan)
    and the token is masked in any log/repr;
  - a *cloud* environment (``config.type == "cloud"``, the "Default") is NEVER a
    reap candidate;
  - an env is a ghost only when it is a *bridge* whose ``config.directory`` has no
    live bridge on this host — an unknown/absent directory is left alone;
  - all HTTP goes through an injectable transport, so the logic is fully testable
    offline; archive (reversible) is preferred and force-delete is a separate gate.
"""

from __future__ import annotations

import http.client
import json
import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

_log = logging.getLogger("clauster.environments")

# Hard ceiling on pagination so a misbehaving endpoint can't spin forever; at the
# default page size this is ~1M environments, far beyond any real account.
_MAX_LIST_PAGES = 10_000

API_BASE = "https://api.anthropic.com"
# Date-stamped and the CLI moves fast — re-verify against the installed `claude`
# binary (grep it for `managed-agents-`/`environments-`) before trusting blindly.
BETA_HEADER = "managed-agents-2026-04-01"

CREDENTIALS_PATH = Path("~/.claude/.credentials.json")
CLAUDE_JSON_PATH = Path("~/.claude.json")

# A transport maps (method, url, headers, body) -> (status, raw_bytes). The default
# (``_https_transport``) uses http.client.HTTPSConnection; tests inject a fake so
# nothing hits the network.
Transport = Callable[[str, str, dict, bytes | None], "tuple[int, bytes]"]


class CredentialsError(RuntimeError):
    """A required credential file/field is missing, malformed, or expired."""


class EnvironmentsAPIError(RuntimeError):
    """The environments API returned a 4xx/5xx status or an undecodable body.

    Also raised locally with ``status=0`` when the transport refuses a non-https URL,
    i.e. before any request is sent.
    """

    def __init__(self, status: int, detail: str) -> None:
        """Build the error from the API HTTP status and detail text."""
        super().__init__(f"environments API returned {status}: {detail}")
        self.status = status
        self.detail = detail


@dataclass
class Credentials:
    """OAuth access token + org UUID used to call the environments API."""

    access_token: str
    organization_uuid: str
    expires_at: int | None = None  # ms epoch, if present

    def masked_token(self) -> str:
        """Return the token's first 6 chars plus an ellipsis (safe for logs)."""
        return (self.access_token[:6] + "…") if self.access_token else "(none)"


def load_credentials(
    credentials_path: Path = CREDENTIALS_PATH,
    claude_json_path: Path = CLAUDE_JSON_PATH,
    *,
    now_ms: int | None = None,
) -> Credentials:
    """Read the OAuth access token + org UUID from their single documented files.

    Parsed with the stdlib (do NOT assume ``jq`` is installed). Raises ``CredentialsError``
    — and **only** ``CredentialsError`` — for every malformed-input shape: a missing file,
    unreadable bytes, invalid JSON, a valid-JSON root that is not an object, and a missing
    field. Callers guard on that one type, so a shape that escaped it (a credentials file
    holding a bare string, list or ``null``) surfaced as an ``AttributeError`` from ``.get``
    and escaped every caller's guard. Expiry is checked **only when the caller supplies
    ``now_ms``** (ms epoch); with the default ``None`` an expired token is returned unchecked.
    """
    cred_file = Path(credentials_path).expanduser()
    try:
        parsed = json.loads(cred_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError) as exc:
        raise CredentialsError(f"could not read {cred_file}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        # Not just JSONDecodeError: a >4300-digit int literal raises a bare ValueError and
        # deeply-nested JSON raises RecursionError (not a ValueError). Either escaped the
        # one type every caller guards on.
        raise CredentialsError(f"{cred_file} is not valid JSON: {exc}") from exc
    # Type-check the ROOT before `.get`. Valid JSON is not necessarily an object — a file
    # holding `"str"`, `[]` or `null` parses fine and then raises AttributeError from
    # `.get`, which is not a CredentialsError, so it escaped every caller's guard.
    if not isinstance(parsed, dict):
        raise CredentialsError(f"{cred_file} is not a JSON object")
    oauth = parsed.get("claudeAiOauth") or {}
    if not isinstance(oauth, dict):
        raise CredentialsError(f"claudeAiOauth in {cred_file} is not a JSON object")

    token = oauth.get("accessToken")
    if not token:
        raise CredentialsError(f"no claudeAiOauth.accessToken in {cred_file}")
    expires_at = oauth.get("expiresAt")
    if expires_at is not None and now_ms is not None and now_ms >= expires_at:
        raise CredentialsError("access token has expired; re-authenticate with `claude`")

    json_file = Path(claude_json_path).expanduser()
    try:
        parsed_json = json.loads(json_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError) as exc:
        raise CredentialsError(f"could not read {json_file}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        # The same int-digit ValueError / RecursionError pair as the credentials file above.
        raise CredentialsError(f"{json_file} is not valid JSON: {exc}") from exc
    # Same root type-check as the credentials file above — this second read had the identical
    # unguarded `.get` chain, so the AttributeError simply moved one file over.
    if not isinstance(parsed_json, dict):
        raise CredentialsError(f"{json_file} is not a JSON object")
    account = parsed_json.get("oauthAccount") or {}
    if not isinstance(account, dict):
        raise CredentialsError(f"oauthAccount in {json_file} is not a JSON object")
    org = account.get("organizationUuid")
    if not org:
        raise CredentialsError(f"no oauthAccount.organizationUuid in {json_file}")

    return Credentials(access_token=token, organization_uuid=org, expires_at=expires_at)


class EnvironmentConfig(BaseModel):
    """The ``config`` block of an environment (type + directory; extras allowed)."""

    type: str = ""
    directory: str | None = None
    model_config = {"extra": "allow"}


class Environment(BaseModel):
    """One item from ``GET /v1/environments`` (Anthropic-controlled shape)."""

    id: str
    name: str = ""
    config: EnvironmentConfig = Field(default_factory=EnvironmentConfig)
    model_config = {"extra": "allow"}

    @property
    def is_cloud(self) -> bool:
        """Whether this is a cloud environment (never reaped)."""
        return self.config.type == "cloud"

    @property
    def is_bridge(self) -> bool:
        """Whether this is a bridge environment (the reaper's candidate type)."""
        return self.config.type == "bridge"


def https_transport(*, timeout: float = 30) -> Transport:
    """Build a stdlib-HTTPS ``Transport`` with the given socket timeout.

    The returned closure refuses non-https URLs — ``http.client.HTTPSConnection`` is
    https-only by construction (no ``file://``/other schemes, unlike ``urllib.urlopen``),
    so a malformed base/path can't be coerced into reading a local file; the scheme guard
    is unit-tested. The round-trip itself is the live I/O boundary.
    """

    def _transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
        """Refuse any non-https URL, then run the round-trip against its host."""
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc:
            raise EnvironmentsAPIError(0, f"refusing non-https URL: {url!r}")
        return _https_roundtrip(method, parts, headers, body, timeout)

    return _transport


def _https_roundtrip(method, parts, headers, body, timeout):  # pragma: no cover - live network I/O
    """Run one certificate-verified HTTPS request, returning the status and raw body."""
    # Explicit verifying context checks cert chain + hostname (rule is a cross-version
    # audit nag; on py3.11+ with create_default_context() certs ARE verified) — never disable.
    # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
    conn = http.client.HTTPSConnection(
        parts.netloc, timeout=timeout, context=ssl.create_default_context()
    )
    try:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


# The default 30s transport.
_https_transport = https_transport()


class _AnthropicHTTPClient:
    """Shared credential + transport binding for the stdlib Anthropic API clients."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Transport | None = None,
        base: str = API_BASE,
    ) -> None:
        """Bind the client to credentials, with an optional (test) transport and API base."""
        self._cred = credentials
        self._transport = transport or _https_transport
        self._base = base.rstrip("/")

    def _headers(self) -> dict:
        """Return the auth, organization, beta, and content-type headers every call carries."""
        return {
            "Authorization": f"Bearer {self._cred.access_token}",
            "x-organization-uuid": self._cred.organization_uuid,
            "anthropic-beta": BETA_HEADER,
            "content-type": "application/json",
        }


class EnvironmentsClient(_AnthropicHTTPClient):
    """Minimal client for the Anthropic environments API (list/archive/delete)."""

    def _request(self, method: str, path: str) -> dict:
        """Send one API call and decode its JSON body, raising on 4xx/5xx or bad JSON."""
        status, raw = self._transport(method, self._base + path, self._headers(), None)
        if status >= 400:
            raise EnvironmentsAPIError(status, raw.decode("utf-8", "replace")[:500])
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as exc:
            # A 2xx with a non-JSON body (proxy error page, truncated response) must
            # not crash the reaper with a bare decode error — surface it as an API error.
            # ValueError covers JSONDecodeError, non-UTF-8 bytes and the int-digit limit;
            # RecursionError is a deeply-nested body, which is not a ValueError.
            raise EnvironmentsAPIError(status, f"non-JSON response body: {exc}") from exc

    def list_environments(self, *, limit: int = 100) -> list[Environment]:
        """All environments, following ``next_page`` (after_id) pagination.

        Bounded against a misbehaving endpoint: stops if a cursor repeats (a cycle)
        or the page count exceeds ``_MAX_LIST_PAGES``, returning what was collected.
        """
        out: list[Environment] = []
        after: str | None = None
        seen: set[str] = set()
        for _ in range(_MAX_LIST_PAGES):
            path = f"/v1/environments?limit={limit}"
            if after:
                path += f"&after_id={after}"
            data = self._request("GET", path)
            out.extend(Environment.model_validate(e) for e in data.get("data", []))
            after = data.get("next_page")
            if not after or after in seen:
                return out
            seen.add(after)
        _log.warning(
            "environments pagination hit the %d-page ceiling; returning a partial list",
            _MAX_LIST_PAGES,
        )
        return out

    def archive_environment(self, env_id: str) -> None:
        """Reversible: makes the env read-only and drains its queue (preferred over delete)."""
        self._request("POST", f"/v1/environments/{env_id}/archive")

    def delete_environment(self, env_id: str, *, force: bool = False) -> None:
        """Hard delete. 409 if work is queued unless ``force`` (which discards it)."""
        path = f"/v1/environments/{env_id}"
        if force:
            path += "?force=true"
        self._request("DELETE", path)


def find_ghosts(
    environments: list[Environment],
    live_directories: set[str],
    *,
    projects_root: Path | None,
) -> list[Environment]:
    """Bridge environments under ``projects_root`` whose directory has no live bridge.

    NEVER includes a cloud environment. A bridge env is conservatively skipped — we
    don't reap what we can't attribute — when its ``directory`` is absent, and also
    when that directory falls OUTSIDE ``projects_root``.

    The containment gate is load-bearing (#1100). ``live_directories`` is inherently
    instance-scoped: :func:`live_bridge_directories` sees only the sessions of the OS
    user running this instance, plus the pointers under *this* ``projects_root``. It
    is filtered against an **account-wide** environment list, so a live bridge owned
    by another instance or another OS user is missing from the live set through no
    fault of its own, and without this gate classifies as a ghost and gets archived
    out from under its running session. An instance may only reap what it could own.

    ``projects_root`` of ``None`` means nothing is attributable, so nothing is reaped
    — fail closed, and say so, because a silent empty result reads as "all clean".
    """
    if projects_root is None:
        skipped = sum(1 for e in environments if e.is_bridge and not e.is_cloud)
        if skipped:
            _log.warning(
                "reaper has no projects_root to attribute against; skipping all %d bridge "
                "environment(s) rather than risk archiving a live bridge (#1100)",
                skipped,
            )
        return []
    root = Path(_norm(str(projects_root)))
    live = {_norm(d) for d in live_directories}
    ghosts: list[Environment] = []
    for env in environments:
        normalized = _bridge_directory(env)
        if normalized is None:
            continue  # cloud, not a bridge, or no directory -> leave it alone
        if not Path(normalized).is_relative_to(root):
            continue  # another instance's / another user's tree -> not ours to reap
        if normalized not in live:
            ghosts.append(env)
    return ghosts


def count_out_of_scope(environments: list[Environment], *, projects_root: Path | None) -> int:
    """Count the bridge environments :func:`find_ghosts` skips as outside ``projects_root``.

    The environment list is account-wide, so a bare total cannot tell an operator
    how many environments this instance deliberately left alone. This is that
    number: bridge environments with a directory that is not inside
    ``projects_root``. Cloud, non-bridge and directory-less environments are not
    counted — they are skipped for other reasons. A ``projects_root`` of ``None``
    puts every such bridge environment out of scope, as :func:`find_ghosts` reaps none.
    """
    root = None if projects_root is None else Path(_norm(str(projects_root)))
    count = 0
    for env in environments:
        normalized = _bridge_directory(env)
        if normalized is None:
            continue
        if root is None or not Path(normalized).is_relative_to(root):
            count += 1
    return count


def _bridge_directory(env: Environment) -> str | None:
    """Return the normalized directory of an attributable bridge env, else ``None``.

    Cloud environments, non-bridge environments and bridges without a directory
    are never attributable to a projects tree, so they all map to ``None``.
    """
    if env.is_cloud or not env.is_bridge or not env.config.directory:
        return None
    return _norm(env.config.directory)


def _norm(directory: str) -> str:
    """Return ``directory`` user-expanded and fully resolved, for comparison as a string."""
    return str(Path(directory).expanduser().resolve())


def live_bridge_directories(binary: str, projects_root: Path | None = None) -> set[str]:
    """Directories that currently host a live bridge (the reaper's "keep" set).

    Sourced from ``claude agents --json`` cwds plus a live-pointer walk under
    projects_root. Unlike bridge attribution (which kind-gates, see ``inspector``),
    live `claude --bg` sessions count here too — over-keeping is the safe direction
    for the reaper. **Deliberately NOT best-effort**: if the agents-json probe fails
    this raises, because reaping with an incomplete live set could archive a
    still-live bridge. The CLI must abort rather than guess.

    **This set is instance-scoped, never host-wide** (#1100). ``claude agents --json``
    reports only the sessions of the OS user running it — a bridge owned by another
    user is invisible here — and the pointer walk covers only *this* ``projects_root``.
    So an empty/narrow result does NOT mean "no live bridge exists on this host", and
    callers must not treat absence from this set as proof a bridge is dead:
    :func:`find_ghosts` therefore also requires containment in ``projects_root``.
    """
    from . import inspector, pointers
    from .discovery import discover_projects_complete

    dirs = {str(s.cwd) for s in inspector.list_working_sessions(binary)}
    if projects_root is not None:
        # The complete scan: a project whose folder did not answer raises (TASK-586)
        # instead of dropping out, so its live pointer can never read as "not live".
        for proj in discover_projects_complete(projects_root):
            ptr = pointers.pointer_for_project(proj.path)
            if ptr is not None and pointers.is_live(ptr):
                dirs.add(str(proj.path))
    return dirs
