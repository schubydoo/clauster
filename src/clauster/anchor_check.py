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
"""

from __future__ import annotations

import json
import logging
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
# after this, and the whole check gives up (and keeps the pointer) after the budget.
_TIMEOUT_SECONDS = 6
_BUDGET_SECONDS = 20
_PAGE_SIZE = 100
_MAX_PAGES = 50
_TRANSPORT = https_transport(timeout=_TIMEOUT_SECONDS)


def code_session_id_for(starter_session_id: str) -> str:
    """Return the ``cse_<id>`` code-session id for a pointer's ``session_<id>``.

    The two ids share their random part; only the prefix differs.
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
        """Bind to credentials; the default transport has the short per-request timeout."""
        super().__init__(credentials, transport=transport or _TRANSPORT, base=base)
        self._clock = clock
        self._deadline = clock() + _BUDGET_SECONDS

    def _headers(self) -> dict:
        """Return the base headers plus the version header this namespace requires."""
        return {**super()._headers(), "anthropic-version": ANTHROPIC_VERSION}

    def _get(self, path: str) -> tuple[int, object] | None:
        """GET ``path``; return the status and decoded body, or ``None`` on any failure."""
        if self._clock() >= self._deadline:
            return None
        try:
            status, raw = self._transport("GET", self._base + path, self._headers(), None)
        except (OSError, EnvironmentsAPIError):
            return None
        try:
            return status, json.loads(raw)
        except (ValueError, RecursionError):
            return None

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
            return True if _is_session_not_found(body) else None
        if status != 200 or not isinstance(body, dict):
            return None
        session = body.get("response_shape", body)
        state = session.get("status") if isinstance(session, dict) else None
        if not isinstance(state, str):
            return None
        return state == "archived"

    def environment_has_other_open_session(self, environment_id: str, anchor: str) -> bool | None:
        """Return whether a session other than ``anchor`` in the environment is not archived.

        The list endpoint ignores an environment filter, so this pages the account's whole
        session list. Anything not ``archived`` counts as open, so a status this code does
        not know keeps the pointer. ``None`` means the list could not be read to its end.
        """
        cursor = ""
        for _ in range(_MAX_PAGES):
            query = f"limit={_PAGE_SIZE}" + (f"&cursor={quote(cursor, safe='')}" if cursor else "")
            got = self._get(f"/v1/code/sessions?{query}")
            if got is None or got[0] != 200 or not isinstance(got[1], dict):
                return None
            body = got[1]
            data = body.get("data")
            if not isinstance(data, list):
                return None
            for session in data:
                if not isinstance(session, dict):
                    return None
                if session.get("environment_id") != environment_id:
                    continue
                if session.get("id") != anchor and session.get("status") != "archived":
                    return True
            cursor = body.get("next_cursor") or ""
            if not data or not cursor:
                return False
            if not isinstance(cursor, str):
                return None
        return None


def clear_dead_anchor(
    project_path: Path,
    *,
    claude_projects_dir: Path,
    credentials_path: Path,
    claude_json_path: Path,
    transport: Transport | None = None,
) -> bool:
    """Clear the pointer's anchor if it is dead and its environment has no other open session.

    Returns ``True`` only when the pointer was rewritten. A missing pointer, an empty
    anchor, a live bridge, missing credentials, or any unknown answer leaves the pointer as
    it is. :func:`pointers.clear_pointer` keeps the environment id, so the bridge reuses its
    environment and creates one new session in it.
    """
    resolved = project_path.resolve()
    pointer = pointers.pointer_for_project(resolved, claude_projects_dir)
    if pointer is None or not pointer.session_id or not pointer.environment_id:
        return False
    if pointers.is_live(pointer):
        return False
    try:
        credentials = load_credentials(credentials_path, claude_json_path)
    except CredentialsError:
        return False
    client = SessionsClient(credentials, transport=transport)
    anchor = code_session_id_for(pointer.session_id)
    if client.anchor_is_dead(anchor) is not True:
        return False
    if client.environment_has_other_open_session(pointer.environment_id, anchor) is not False:
        return False
    try:
        cleared = pointers.clear_pointer(
            resolved, claude_projects_dir=claude_projects_dir, keep_mtime=False
        )
    except (pointers.PointerStillLive, OSError) as exc:
        _log.warning(
            "could not clear the dead anchor of the bridge pointer for %s: %s", resolved, exc
        )
        return False
    if cleared:
        _log.info(
            "cleared the bridge-pointer anchor for %s: the anchor session is archived or "
            "deleted and its environment has no other open session",
            resolved,
        )
    return cleared
