"""Run a pty bridge in a Rex terminal tab instead of under the PTY keeper (TASK-636).

``claude.pty_launcher: rex`` hands the terminal of an Interactive Session bridge to Rex, the
terminal multiplexer from superlogical.com, so a person can watch the bridge and type into it
from the Rex app while Clauster still manages it. This module is the thin, synchronous client
for that: it drives the ``rex`` command-line tool (``rex api call <method> <json>``), which
finds the Rex server of the same user by its socket, and it reads the tab's screen for the
connect URL the way the keeper reads its PTY bytes.

What it keeps from the keeper path, and why:

- **Validate before spawning.** ``rex`` is resolved to an absolute path, every call passes
  a list argv (never a shell), and the bridge starts with ``shell: "none"``, so no shell
  parses its argv. With no shell, claude also writes no Program Resume record, so Rex never
  restarts the bridge on its own: Clauster alone restarts bridges.
- **Fail closed.** A missing ``rex``, an unreachable server or a failed call raises
  :class:`RexError`, whose text the caller puts on an ERROR row. Nothing falls back to the
  keeper.
- **The keeper's environment, and no credential at rest.** Rex applies a terminal's ``env``
  on top of the Rex server's own environment and saves it with the terminal. The caller
  passes the complete scrubbed environment a keeper-launched bridge would get, so the bridge
  sees the same ``HOME``, ``PATH`` and ``claude.env``. A variable that only the Rex server
  has still reaches the bridge, and no check here can see it. Because Rex saves the
  environment it is given, :func:`credential_env_names` names every variable that looks
  like a credential, and the caller refuses the launch when there is one.
- **No secret in an argv.** The parameters of each call go to ``rex`` on stdin.

The screen text read here is used only to find the URL and the screens that hold a bridge.
It never reaches the WebSocket (invariant 4). Rex itself keeps the full, unredacted
scrollback of every tab on its own server; the docs say so beside the option.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import procutil, pty_keeper, redact

_log = logging.getLogger("clauster.rex_launcher")

#: The label prefix of the Rex session that holds a project's bridges: ``clauster:<project>``.
#: The prefix keeps it apart from a session the user named, such as one called ``clauster``.
SESSION_LABEL_PREFIX = "clauster:"

#: The Rex block flavor of a terminal that runs a shell or a command.
TERMINAL_FLAVOR = "com.superlogical.terminal.shell"

#: The terminal size of a bridge tab. Wide, so that the connect URL does not wrap on the
#: screen (120 columns was enough in the live test; this leaves room for a longer id).
TERMINAL_SIZE = {"columns": 200, "rows": 50}

#: Seconds one ``rex`` call may take before it counts as a failure.
_CALL_TIMEOUT = 10.0

#: Seconds to wait for the tab's program to become the bridge (a task-limit scope execs it).
_PID_TIMEOUT = 10.0

#: Seconds between two looks at the tab while the bridge starts.
_POLL_INTERVAL = 0.5

#: The most screen text read in one ``format`` call. The URL is printed at startup, so it
#: is in the first part of the scrollback.
_FORMAT_MAX_BYTES = 256 * 1024

#: How many characters of a failed ``rex`` call's output go into the error.
_ERROR_TAIL = 500

#: Parts of an environment variable name that mark it as a credential. Rex saves a
#: terminal's environment on its server, so the launch refuses a name that holds one. A name
#: test, not a value test: a credential under an innocent name is not caught.
_CREDENTIAL_NAME_PARTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "API_KEY",
    "APIKEY",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "COOKIE",
)
# Name endings that mark a credential: a bare ``KEY``, a personal access token (``_PAT``), an
# auth value (``_AUTH``) or a connection string (``_DSN``), which can embed a password.
_RE_CREDENTIAL_SUFFIX = re.compile(r"(?:^|_)(?:KEY|PAT|AUTH|DSN)$")
# Whole names that usually embed a password in a connection URL.
_CREDENTIAL_NAMES = frozenset({"DATABASE_URL"})

#: Seconds a quick probe may take: the closed-tab check of the poll loop and the tab close
#: after a stop. Short, so a hung Rex server cannot hold a poll tick or a stop for long.
PROBE_TIMEOUT = 3.0


class RexError(RuntimeError):
    """A Rex launch or call failed. The message is written for the ERROR row."""


def session_label(project: str) -> str:
    """Return the label of the Rex session that holds ``project``'s bridges."""
    return f"{SESSION_LABEL_PREFIX}{project}"


def credential_env_names(env: Mapping[str, str]) -> list[str]:
    """Return the sorted names in ``env`` that look like they hold a credential."""
    found = []
    for name in env:
        upper = name.upper()
        if (
            any(part in upper for part in _CREDENTIAL_NAME_PARTS)
            or _RE_CREDENTIAL_SUFFIX.search(upper)
            or upper in _CREDENTIAL_NAMES
        ):
            found.append(name)
    return sorted(found)


def credential_refusal(names: list[str]) -> str:
    """Return the ERROR row text for a launch refused for the credential names ``names``."""
    return (
        "The Rex launcher refused to start this bridge: its environment holds "
        f"{', '.join(names)}, which looks like a credential, and Rex saves the environment of "
        "each terminal on its server. Remove the variable from the Clauster service "
        "environment and from claude.env, or set claude.pty_launcher to native."
    )


@dataclass(frozen=True)
class Readiness:
    """What the tab of a starting bridge shows. ``state`` is a keeper sidecar state.

    A ``starting`` result can carry the ``session_id`` its read showed: the id that the next
    read must show again before it counts (:func:`scan_screen`).
    """

    state: str  # "starting" | "ready" | "error" | "exited"
    connect_url: str | None = None
    session_id: str | None = None
    error: str | None = None


def scan_screen(
    text: str, *, debug_log: Path | None, url_due: bool, seen_id: str | None
) -> Readiness:
    """Read the screen text of a starting bridge the way the keeper reads its PTY bytes.

    The connect URL makes it ready, but only when its id is ``seen_id``, the id that the
    previous read showed. Rex's ``format`` returns text with no cursor position, so the
    keeper's checks for an id that is still being drawn (TASK-469) cannot run here. A read
    that lands while claude draws the id ends in a part of it, or in blank cells after that
    part, and the part looks complete. So a new id is returned as ``starting`` with that id,
    which the caller passes back on its next read, and only a second read that shows the
    same id makes the bridge ready.

    claude's first-run login screen or its Settings Error screen, drawn first, holds the
    bridge at a keypress nobody sends, so either is an error with the keeper's own text.
    Once ``url_due`` (the keeper's URL timeout passed), a bridge with no URL is ready with
    no link, unless claude says it is not logged in and its debug log says it dropped Remote
    Control for that (TASK-567), which is an error.
    """
    raw = text.encode("utf-8", "replace")
    # The keeper's pattern wants a byte after the id, so an id at the very end still matches.
    match = pty_keeper._RE_CONNECT_URL.search(raw + b"\n")
    if match is not None:
        session_id = match.group(1).decode("ascii")
        if session_id != seen_id:
            return Readiness(state="starting", session_id=session_id)
        return Readiness(
            state="ready",
            connect_url=f"https://claude.ai/code/{session_id}",
            session_id=session_id,
        )
    head = pty_keeper._screen_text(raw[: pty_keeper._FIRST_SCREEN_WINDOW])
    if pty_keeper._login_screen_in(head):
        return Readiness(state="error", error=pty_keeper._LOGIN_SCREEN_ERROR)
    detail = pty_keeper._settings_detail_in(head)
    if detail is not None:
        return Readiness(state="error", error=pty_keeper._settings_screen_error(detail))
    if not url_due:
        return Readiness(state="starting")
    if pty_keeper._shows_not_logged_in(raw) and pty_keeper._debug_log_refuses_remote_control(
        debug_log
    ):
        return Readiness(state="error", error=pty_keeper._NOT_LOGGED_IN_ERROR)
    return Readiness(state="ready")


def _process_cmdline(pid: int) -> list[str] | None:
    """Return the command line of a live, non-zombie ``pid``, or ``None``."""
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return procutil.read_cmdline(proc)
    except (psutil.Error, ValueError):
        return None


def is_bridge_with_debug_log(pid: int, debug_log: Path) -> bool:
    """Whether ``pid`` is a live bridge launched with this spawn's own ``--debug-file``.

    The debug log path is unique to each spawn, so this proves that the pid Rex reports is
    THIS bridge, not only some bridge.
    """
    cmdline = _process_cmdline(pid)
    if not cmdline:
        return False
    return pty_keeper._debug_log_from_argv(cmdline) == debug_log


class RexClient:
    """Call the Rex server through the ``rex`` command-line tool. Synchronous: use a thread.

    ``env`` is the environment of each ``rex`` call (Clauster's own, secret-scrubbed); the
    tool finds the server socket of the same user from it. ``REX_AUTOSTART=0`` is always set:
    a ``rex`` command otherwise starts a server of its own when it finds none, and a bridge
    would then run on a server that the person's Rex app does not show.
    """

    def __init__(
        self, *, binary: str, env: Mapping[str, str], timeout: float = _CALL_TIMEOUT
    ) -> None:
        """Bind to the absolute path of ``rex``, the environment its calls run with, a timeout."""
        self._binary = binary
        self._env = {**env, "REX_AUTOSTART": "0"}
        self._timeout = timeout

    @classmethod
    def resolve(
        cls, *, path: str | None, env: Mapping[str, str], timeout: float = _CALL_TIMEOUT
    ) -> RexClient:
        """Resolve ``rex`` on ``path`` to an absolute path, or raise :class:`RexError`.

        Fails closed on Windows: the Rex launcher was tested only on Linux.
        """
        if sys.platform == "win32":
            raise RexError(
                "claude.pty_launcher is rex, but the Rex launcher is supported only on Linux "
                "and macOS. Set claude.pty_launcher to native."
            )
        binary = shutil.which("rex", path=path)
        if binary is None:
            raise RexError(
                "claude.pty_launcher is rex, but the rex command was not found on the PATH of "
                "the bridge. Install Rex, or add its directory to claude.path_append."
            )
        return cls(binary=binary, env=env, timeout=timeout)

    def call(self, method: str, params: Mapping[str, object]) -> dict:
        """Call one Rex API method and return its JSON result, or raise :class:`RexError`.

        The parameters go on stdin (``-``), never in the argv: they can hold the bridge's whole
        environment, and the argv of a process is readable by every local user.
        """
        argv = [self._binary, "api", "call", method, "-"]
        try:
            res = subprocess.run(
                argv,
                input=json.dumps(params),
                capture_output=True,
                text=True,
                timeout=self._timeout,
                env=self._env,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RexError(f"rex api call {method} could not run: {exc}") from exc
        if res.returncode != 0:
            # The CLI's own words, bounded and redacted: they can quote the parameters.
            reason = redact.redact_for_disk((res.stderr or res.stdout).strip())[-_ERROR_TAIL:]
            raise RexError(f"rex api call {method} failed (exit {res.returncode}): {reason}")
        try:
            data = json.loads(res.stdout or "{}")
        except ValueError as exc:
            raise RexError(f"rex api call {method} returned output that is not JSON") from exc
        if not isinstance(data, dict):
            raise RexError(f"rex api call {method} returned JSON that is not an object")
        return data

    def block_call(self, method: str, session_id: str, block_id: str, **args: object) -> dict:
        """Call a terminal block method such as ``process`` or ``format``."""
        return self.call(
            f"com.superlogical.terminal.{method}",
            {"session_id": session_id, "block_id": block_id, "args": args},
        )

    def check_server(self) -> None:
        """Raise :class:`RexError` unless the Rex server answers."""
        try:
            self.call("server.whoami", {})
        except RexError as exc:
            raise RexError(f"the Rex server is not reachable: {exc}") from exc

    def sessions(self) -> list[dict]:
        """Return the server's sessions, each with ``session_id`` and ``label``."""
        found = self.call("session.list", {}).get("sessions") or []
        return [s for s in found if isinstance(s, dict) and isinstance(s.get("session_id"), str)]

    def block_ids(self, session_id: str) -> set[str]:
        """Return the ids of every block in the session."""
        found = self.call("session.list_blocks", {"session_id": session_id}).get("blocks") or []
        return {b["block_id"] for b in found if isinstance(b, dict) and b.get("block_id")}

    def project_session(self, project: str, stored_id: str | None) -> str:
        """Return the id of the project's Rex session: the stored one, by label, or a new one.

        The stored id wins while the server still has it. Otherwise the first session labeled
        ``clauster:<project>`` is used, and only when there is none is a session created.
        """
        label = session_label(project)
        sessions = self.sessions()
        if stored_id is not None and any(s["session_id"] == stored_id for s in sessions):
            return stored_id
        for session in sessions:
            if session.get("label") == label:
                return session["session_id"]
        created = self.call("session.create", {"label": label}).get("session_id")
        if not isinstance(created, str) or not created:
            raise RexError("rex api call session.create returned no session_id")
        return created

    def open_bridge_tab(
        self,
        session_id: str,
        *,
        label: str,
        argv: list[str],
        cwd: Path,
        env: Mapping[str, str],
        idempotency_key: str,
    ) -> str:
        """Start ``argv`` with no shell in a new tab of the session; return its block id.

        ``label`` must be unique to this spawn: after a failed call, it finds the tab that the
        call may still have made.

        The tab stays open when the program exits (``on_completion: false``), so a crash
        stays visible as a tab that still exists, and only a tab a person closed is gone.
        Clauster closes the tab itself after its own stop.
        """
        options = {
            "shell": "none",
            "command": list(argv),
            "cwd": str(cwd),
            "env": dict(env),
            "size": dict(TERMINAL_SIZE),
            "exit": {"on_completion": False},
        }
        params = {
            "session_id": session_id,
            "window_label": label[:128],
            "focus": False,
            "idempotency_key": idempotency_key[:128],
            "layout": {"block": {"flavor": TERMINAL_FLAVOR, "label": label, "options": options}},
        }
        try:
            result = self.call("session.new_window", params)
        except RexError:
            # A call that failed (a timeout, say) may still have made the tab, and its bridge
            # would then run with no row. ``label`` is unique to this spawn, so close any tab
            # that carries it, then fail. A tab the server makes after this look is not
            # caught.
            self._close_tabs_labeled(session_id, label)
            raise
        blocks = result.get("block_ids") or []
        if not blocks or not isinstance(blocks[0], str):
            raise RexError("rex api call session.new_window returned no block id")
        return blocks[0]

    def _close_tabs_labeled(self, session_id: str, label: str) -> None:
        """Close every block in the session labeled ``label``; best-effort, never raising."""
        try:
            found = self.call("session.list_blocks", {"session_id": session_id}).get("blocks")
            for block in found or []:
                if (
                    isinstance(block, dict)
                    and block.get("label") == label
                    and block.get("block_id")
                ):
                    self.close_tab(session_id, block["block_id"])
        except RexError as exc:
            _log.warning("could not look for the tab of a failed Rex launch: %s", exc)

    def bridge_pid(
        self, session_id: str, block_id: str, debug_log: Path, *, timeout: float = _PID_TIMEOUT
    ) -> int | None:
        """Wait for the tab's program to be this bridge and return its pid.

        ``None`` when the program exited first. Raises :class:`RexError` when Rex fails, or
        when the program is still something else at the timeout.
        """
        deadline = time.monotonic() + timeout
        while True:
            info = self.block_call("process", session_id, block_id)
            if info.get("last_exit") is not None:
                return None
            child = info.get("child")
            pid = child.get("pid") if isinstance(child, dict) else None
            if isinstance(pid, int) and pid > 0 and is_bridge_with_debug_log(pid, debug_log):
                return pid
            if time.monotonic() >= deadline:
                raise RexError(
                    "the program in the Rex tab did not become this bridge within "
                    f"{timeout:.0f} seconds"
                )
            time.sleep(_POLL_INTERVAL)

    def screen_text(self, session_id: str, block_id: str) -> str:
        """Return the tab's screen and scrollback as plain text, wrapped lines joined."""
        out = self.block_call(
            "format",
            session_id,
            block_id,
            format="text",
            trim=True,
            unwrap=True,
            max_bytes=_FORMAT_MAX_BYTES,
        )
        content = out.get("content")
        return content if isinstance(content, str) else ""

    def exit_reason(self, session_id: str, block_id: str) -> str | None:
        """Return how the tab's program exited and the end of its screen, redacted, or None."""
        try:
            info = self.block_call("process", session_id, block_id)
            screen = self.screen_text(session_id, block_id)
        except RexError as exc:
            return str(exc)
        last = info.get("last_exit")
        parts = []
        if isinstance(last, dict):
            parts.append(f"The bridge exited in its Rex tab (exit code {last.get('exit_code')}).")
        # Redact the whole screen BEFORE the cut: a cut first can split a secret, and the
        # exact-value redactor then misses the partial value.
        tail = redact.redact_for_disk(screen.strip())[-1500:]
        if tail:
            parts.append(tail)
        return redact.redact_for_disk("\n".join(parts))[-2000:] if parts else None

    def close_tab(self, session_id: str, block_id: str) -> None:
        """Close the tab, which sends SIGHUP to a program still running in it."""
        self.call("block.close", {"session_id": session_id, "block_id": block_id})

    def tab_closed(self, session_id: str, block_id: str) -> bool:
        """Whether a person closed the tab: the server answers, and the tab or its session is gone.

        A whole session that is gone counts too: Rex can close a session with its last tab
        (the "Closing last tab" setting), and a restarted Rex server brings its sessions
        back. False when Rex cannot say (an unreachable server), so a bridge that died with
        its Rex server is not mistaken for one a person closed.
        """
        try:
            if not any(s["session_id"] == session_id for s in self.sessions()):
                return True
            return block_id not in self.block_ids(session_id)
        except RexError as exc:
            _log.info("could not ask Rex whether tab %s was closed: %s", block_id, exc)
            return False


def await_ready(
    client: RexClient,
    session_id: str,
    block_id: str,
    *,
    bridge_alive: Callable[[], bool],
    debug_log: Path | None,
    url_deadline: float,
    until: float,
) -> Readiness:
    """Poll the tab until the bridge is ready, fails, exits, or ``until`` passes.

    ``url_deadline`` is the keeper's URL timeout as a ``time.monotonic`` instant: after it
    a live bridge with no URL is ready with no link. A Rex call that fails is retried on the
    next look; the bridge's own liveness decides whether it is gone. An id counts once two
    reads show it (:func:`scan_screen`).
    """
    seen_id: str | None = None
    while True:
        if not bridge_alive():
            return Readiness(state="exited")
        try:
            text = client.screen_text(session_id, block_id)
        except RexError as exc:
            _log.info("could not read Rex tab %s: %s", block_id, exc)
        else:
            seen = scan_screen(
                text,
                debug_log=debug_log,
                url_due=time.monotonic() >= url_deadline,
                seen_id=seen_id,
            )
            if seen.state != "starting":
                return seen
            seen_id = seen.session_id
        if time.monotonic() >= until:
            return Readiness(state="starting")
        time.sleep(_POLL_INTERVAL)
