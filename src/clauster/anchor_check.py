"""Clear a dead bridge anchor before a Restart or Resume, when nothing else uses its environment.

The anchor is the ``sessionId`` in ``bridge-pointer.json``. A standard bridge that starts
with a dead anchor (archived or deleted) adopts it, fails it in about one second, and stays
up with no session (TASK-598). Clearing the anchor makes the bridge create one new session.

A clear is safe only when the environment holds no other open session. A sandbox test on
claude 2.1.335 showed that a cleared anchor makes the bridge create a blank session even
when another session of the same environment is open, whether it was live at the stop or
idle with no running process. That other session comes back as soon as a client sends it
work, so the user sees two sessions. The bridge's ``Shutting down N active session(s)`` log
line does not count an idle session, so this module asks the API instead.

Every uncertainty (no credentials, a network error, an unexpected response, a session list
that cannot be read to its end within the budget) answers "do not clear". The check never
blocks or fails a start.

Each exit that keeps the pointer logs one line with the project path and the reason
(TASK-607), so an operator whose bridge came back with no session can read why. No such
line carries the token, a session id or an environment id.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

from . import pointers
from .environments import (
    API_BASE,
    Credentials,
    CredentialsError,
    EnvironmentsAPIError,
    Transport,
    _AnthropicHTTPClient,
    https_transport,
    load_credentials,
)

_log = logging.getLogger("clauster.anchor_check")

# The code-sessions namespace needs this version header, unlike the environments API.
ANTHROPIC_VERSION = "2023-06-01"
# The check runs under the per-project spawn lock, so it is short: one request times out
# after at most this, and the whole check gives up (and keeps the pointer) after the budget.
_TIMEOUT_SECONDS = 6
_BUDGET_SECONDS = 20
_PAGE_SIZE = 100
_MAX_PAGES = 50
# A pointer anchor the check accepts. Anything else (a space, a control character, another
# prefix) is never put into a URL: the pointer is kept.
_ANCHOR_RE = re.compile(r"session_[A-Za-z0-9]+")
# Every failure a request can raise: socket and TLS errors (OSError), a malformed or cut
# reply (http.client.HTTPException), a bad URL or a non-ASCII request line (ValueError), and
# the transport's own refusal of a non-https URL.
_REQUEST_ERRORS = (OSError, http.client.HTTPException, ValueError, EnvironmentsAPIError)


def code_session_id_for(starter_session_id: str) -> str:
    """Return the ``cse_<id>`` code-session id for a pointer's ``session_<id>``.

    The two ids share their random part. Only the prefix differs.
    """
    return "cse_" + starter_session_id.removeprefix("session_")


def _is_session_not_found(body: object) -> bool:
    """Whether a 404 body is the API's resource-not-found error for a session.

    Both signals are required, so a route-level 404 (a moved or removed endpoint) never
    reads as a deleted session.
    """
    if not isinstance(body, dict):
        return False
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    return error.get("type") == "not_found_error" and error.get("resource_type") == "session"


class SessionsClient(_AnthropicHTTPClient):
    """Read-only client for the ``/v1/code/sessions`` namespace."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Transport | None = None,
        base: str = API_BASE,
        clock=time.monotonic,
    ) -> None:
        """Bind to credentials. With no transport, each request gets its own short timeout."""
        super().__init__(credentials, transport=transport, base=base)
        # No stored default: the inherited 30 s transport must never run under the spawn
        # lock, so without a test transport each request builds its own (see _get).
        self._transport: Transport | None = transport  # type: ignore[assignment]
        self._clock = clock
        self._deadline = clock() + _BUDGET_SECONDS
        # Why the last answer was unknown (``None``), for the keep log line (TASK-607). It
        # never holds a response body, a URL or an exception text: those can carry ids.
        self.unknown_why = ""

    def _unknown(self, why: str) -> None:
        """Record why the answer is unknown and return ``None``."""
        self.unknown_why = why

    def _headers(self) -> dict:
        """Return the base headers plus the version header this namespace requires."""
        return {**super()._headers(), "anthropic-version": ANTHROPIC_VERSION}

    def _get(self, path: str) -> tuple[int, object] | None:
        """GET ``path``; return the status and decoded body, or ``None`` on any failure.

        The default transport's socket timeout is the smaller of the per-request limit and
        the time left in the budget, so the last request cannot run far past the budget.
        """
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            return self._unknown(f"the {_BUDGET_SECONDS} s time budget ran out")
        transport = self._transport or https_transport(timeout=min(_TIMEOUT_SECONDS, remaining))
        try:
            status, raw = transport("GET", self._base + path, self._headers(), None)
        except _REQUEST_ERRORS as exc:
            # The type only: the text of a request error can hold the URL, and so an id.
            return self._unknown(f"the API request failed ({type(exc).__name__})")
        try:
            return status, json.loads(raw)
        except (ValueError, RecursionError):
            return self._unknown(f"the API reply (HTTP {status}) was not JSON")

    def anchor_is_dead(self, cse_id: str) -> bool | None:
        """Return ``True`` for an archived or deleted session, ``False`` for any other status.

        ``None`` means the answer is unknown. A single-session GET wraps the session in
        ``response_shape`` (seen on claude 2.1.335's API), so both shapes are read.
        """
        got = self._get(f"/v1/code/sessions/{cse_id}")
        if got is None:
            return None
        status, body = got
        if status == 404:
            if _is_session_not_found(body):
                return True
            return self._unknown("the API answered HTTP 404 without a session-not-found error")
        if status != 200:
            return self._unknown(f"the API answered HTTP {status} for the anchor session")
        if not isinstance(body, dict):
            return self._unknown("the anchor session reply has an unknown shape")
        session = body.get("response_shape", body)
        state = session.get("status") if isinstance(session, dict) else None
        if not isinstance(state, str):
            return self._unknown("the anchor session reply has an unknown shape")
        return state == "archived"

    def environment_has_open_session(self, environment_id: str) -> bool | None:
        """Return whether any session of the environment is not archived.

        The list endpoint ignores an environment filter, so this pages the account's whole
        session list. Anything not ``archived`` counts as open, so a status this code does
        not know keeps the pointer, and so does the anchor itself if the list shows it open.
        ``None`` means the list could not be read to its end, or an item has a shape this
        code does not know.

        Paging, as seen live on 2026-12-04: a page that has more after it carries a string
        ``next_cursor`` (passed back as ``cursor``) and a ``resume_token``. The last page has
        no ``next_cursor`` key. Only an absent, ``None`` or empty ``next_cursor`` ends the
        list. Any other non-string value, or a truthy ``has_more`` with no cursor, is a
        shape this code does not know and keeps the pointer.
        """
        cursor = ""
        for _ in range(_MAX_PAGES):
            query = f"limit={_PAGE_SIZE}" + (f"&cursor={quote(cursor, safe='')}" if cursor else "")
            got = self._get(f"/v1/code/sessions?{query}")
            if got is None:
                return None
            if got[0] != 200:
                return self._unknown(f"the API answered HTTP {got[0]} for the session list")
            body = got[1]
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(body, dict) or not isinstance(data, list):
                return self._unknown("a session list page has an unknown shape")
            for session in data:
                if not isinstance(session, dict):
                    return self._unknown("a session list item has an unknown shape")
                env = session.get("environment_id")
                if not isinstance(env, str) or not isinstance(session.get("id"), str):
                    return self._unknown("a session list item has an unknown shape")
                if env == environment_id and session.get("status") != "archived":
                    return True
            cursor = body.get("next_cursor")
            if cursor is None or cursor == "":
                if body.get("has_more"):
                    return self._unknown("the session list has an unknown paging shape")
                return False
            if not isinstance(cursor, str):
                return self._unknown("the session list has an unknown paging shape")
        return self._unknown(f"the session list is longer than {_MAX_PAGES} pages")


def clear_dead_anchor(
    project_path: Path,
    *,
    claude_projects_dir: Path,
    credentials_path: Path,
    claude_json_path: Path,
    transport: Transport | None = None,
) -> bool:
    """Clear the pointer's anchor if it is dead and its environment has no other open session.

    Returns ``True`` only when the pointer was rewritten. A missing pointer, an empty or
    malformed anchor, a live bridge, missing credentials, or any unknown answer leaves the
    pointer as it is. :func:`pointers.clear_pointer` keeps the environment id, so the bridge
    reuses its environment and creates one new session in it. The pointer is read again
    right before the clear, and an anchor that changed in the meantime is kept.

    It runs in a worker thread. If the awaiting task is cancelled, the thread still
    finishes. A late clear is then refused by :func:`pointers.clear_pointer` when a new
    bridge already owns the pointer.

    Each exit that keeps the pointer logs one line with ``resolved`` and the reason
    (TASK-607): at INFO when the answer is known, at WARNING when it is a doubt.
    """
    resolved = project_path.resolve()
    pointer = pointers.pointer_for_project(resolved, claude_projects_dir)
    if pointer is None:
        return _keep(resolved, "there is no bridge pointer")
    if not pointer.environment_id:
        return _keep(resolved, "the pointer names no environment")
    if not pointer.session_id:
        return _keep(resolved, "the pointer has no anchor")
    if not _ANCHOR_RE.fullmatch(pointer.session_id):
        return _keep(resolved, "the anchor is malformed", doubt=True)
    if pointers.is_live(pointer):
        return _keep(resolved, "the bridge of the pointer is still running")
    try:
        credentials = load_credentials(credentials_path, claude_json_path)
    except CredentialsError as exc:
        # Its text names a file path or an expiry, never the token (see load_credentials).
        return _keep(resolved, f"no usable credentials: {exc}", doubt=True)
    client = SessionsClient(credentials, transport=transport)
    dead = client.anchor_is_dead(code_session_id_for(pointer.session_id))
    if dead is None:
        return _keep(resolved, f"the anchor state is unknown: {client.unknown_why}", doubt=True)
    if not dead:
        return _keep(resolved, "the anchor session is not archived or deleted")
    other = client.environment_has_open_session(pointer.environment_id)
    if other is None:
        return _keep(
            resolved, f"the environment's sessions are unknown: {client.unknown_why}", doubt=True
        )
    if other:
        return _keep(resolved, "its environment has an open session")
    again = pointers.pointer_for_project(resolved, claude_projects_dir)
    if again is None or (again.session_id, again.environment_id) != (
        pointer.session_id,
        pointer.environment_id,
    ):
        return _keep(resolved, "the pointer changed or went away during the check")
    try:
        cleared = pointers.clear_pointer(
            resolved, claude_projects_dir=claude_projects_dir, keep_mtime=False
        )
    except (pointers.PointerStillLive, OSError) as exc:
        _log.warning(
            "could not clear the dead anchor of the bridge pointer for %s: %s", resolved, exc
        )
        return False
    if not cleared:
        return _keep(resolved, "the pointer went away or was already cleared")
    _log.info(
        "cleared the bridge-pointer anchor for %s: the anchor session is archived or "
        "deleted and its environment has no other open session",
        resolved,
    )
    return True


def _keep(resolved: Path, reason: str, *, doubt: bool = False) -> bool:
    """Log why the pointer is kept and return ``False`` (TASK-607).

    ``reason`` is built from fixed text, HTTP status codes, exception type names and file
    paths only, never from a response body or a pointer field, so it carries no token,
    session id or environment id.
    """
    log = _log.warning if doubt else _log.info
    log("kept the bridge-pointer anchor for %s: %s", resolved, reason)
    return False
