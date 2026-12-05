"""Hosted-channel session logic (CL-4 — Stage B interactive hosted sessions).

clauster's *hosted* channel runs a headless ``claude`` stream-json agent on plain
pipes, through the claustrum daemon or a clauster stream keeper — not a
``remote-control`` bridge. This module is the channel's engine: it builds the observed
claude-ssh spawn argv, drives one process via a
:class:`~clauster.hosted_transport.HostedTransport` (the claustrum client, or the
stream keeper transport of :mod:`clauster.keeper_transport`), routes the agent's stdout
NDJSON frames, sends user messages, and stops the session. It imports no transport
implementation. Each session records its transport's :attr:`~HostedTransport.kind`, and
a restart reattaches it only over a transport of that kind.

Frame routing splits the stdout stream two ways (per
``scratch/ccd-remote-protocol-spec.md`` §5–6 + ``scratch/hosted-protocol-empirical.md``):

* **control_request** frames are the control plane. The MCP handshake/transport
  subtypes (``initialize``, ``mcp_message`` — :data:`_AUTO_ACK_SUBTYPES`) are
  auto-answered with an empty success so a session never wedges on them. *Every
  other* control_request — notably tool-permission prompts (``can_use_tool``) — is
  **parked** (recorded, surfaced, never auto-answered): fail-closed, the agent waits
  until something explicitly responds. The approve/deny UI (CL-5) is built on
  :attr:`HostedSession.pending_requests`.
* **data** frames (``system``/``assistant``/``user``/``result``/…) are redacted
  (defense-in-depth, every string leaf), appended to a bounded ring buffer with a
  monotonic ``event_seq``, and fanned out to browser subscribers. The ``system``
  init frame yields :attr:`HostedSession.claude_session_uuid` (drives ``--resume``).

CL-4b (#231) wired this engine to the app: the app-layer ``channel`` dispatch in
``app.api_spawn`` routes ``channel="hosted"`` requests to :class:`HostedManager`
(a registry kept separate from the project-keyed bridge runner), plus the
``/api/instances/{id}/message`` endpoint and the ``/ws/hosted/{id}`` WebSocket.
The input/live-view UI (CL-4c), the permission approve/deny UI (CL-5), and
persistence + reattach for clauster-restart resilience (CL-6,
:mod:`clauster.hosted_state`) have since shipped on top of it. This module stays a
pure, daemon-driven library — the same posture CL-1 took for
:mod:`clauster.claustrum_client`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard, cast, get_args

from pydantic import ValidationError

from . import procutil
from .config import INHERIT_PERMISSION_MODE, PermissionMode
from .hosted_events import GapRangeEvent, HostedEvent, ReattachedEvent, StdinFrame
from .hosted_transport import (
    CLAUSTRUM_KIND,
    STREAM_KEEPER_KIND,
    HostedTransport,
    HostedTransportError,
    TransportStream,
    TransportUnreachable,
    _Subscriber,
)
from .models import (
    InstanceStatus,
    RemoteControlInstance,
    is_session_uuid,
    new_instance_id,
)
from .redact import redact_for_disk, sanitize_line
from .state import CorruptStateFile, KeyedStore

logger = logging.getLogger(__name__)

# The observed claude-ssh headless spawn contract (the "minimal mimic": no
# --plugin-dir/--allowedTools/--settings, no --remote-control — adding
# stream-json output is exactly what flips off the cloud door, so this channel is
# local-only by construction). Captured from a live Desktop-driven session
# (hosted-protocol-empirical.md, probe Q3 / RESUME-UUID phase 4).
_STREAM_JSON_ARGS: tuple[str, ...] = (
    "--output-format",
    "stream-json",
    "--input-format",
    "stream-json",
    "--verbose",
    "--permission-prompt-tool",
    "stdio",
    "--include-partial-messages",
    "--replay-user-messages",
)

# Control-request subtypes we answer automatically. Everything else is parked —
# we never auto-respond to a tool-permission request (fail closed).
_AUTO_ACK_SUBTYPES: frozenset[str] = frozenset({"initialize", "mcp_message"})

# Browser-facing ring depth (parsed events, not raw bytes). The per-subscriber queue
# default is sized to hold a full ring snapshot — the ring plus the one leading "gap"
# marker subscribe() may prepend — so a first-view reconnect never drops the newest
# events. HostedSession.__init__ raises any smaller queue to this floor (#422).
_DEFAULT_RING_SIZE = 4096
_DEFAULT_QUEUE_MAXSIZE = _DEFAULT_RING_SIZE + 1

# How long stop() waits for a clean exit after SIGINT before escalating to KILL.
_STOP_GRACE_SECONDS = 5.0

# Newest transcript turns a reattach restores into the ring (#1045). A conversation's
# on-disk JSONL grows without bound and the ring holds _DEFAULT_RING_SIZE events for
# everything, so the restored history is capped rather than replayed whole — enough to
# recognise the conversation, never an unbounded read into the ring.
_REHYDRATE_MAX_TURNS = 200

# Transcript roles a restored turn may be rendered as. The role becomes the synthetic
# frame's `type`, which the browser dispatches on, so it is whitelisted rather than
# forwarded — an unexpected role must not be able to impersonate a control frame.
_REHYDRATE_ROLES: frozenset[str] = frozenset({"user", "assistant", "system"})


# The reason a session shows when a reconnect found its process gone (TASK-518): the
# live view's `lost` event and the row's error_detail carry the same words.
_RECONNECT_LOST_DETAIL = "claustrum connection dropped and the daemon no longer has this session"
_REATTACH_FAILED_PREFIX = "claustrum connection lost; reattach failed"
# The start of an orphan row's detail (CL-8). It names no cause: a daemon restart, a
# dropped connection and a timeout all leave an agent that Clauster cannot reattach
# (TASK-526). The dashboard's orphan tooltip uses the same words.
_ORPHAN_DETAIL = "still running, but Clauster could not reattach it"
# The detail of an orphan row whose agent exited after it was classified (TASK-556).
_ORPHAN_EXITED_DETAIL = "the agent exited after Clauster could not reattach it; session lost"


class HostedSessionError(HostedTransportError):
    """Raised when a hosted-session operation is invalid for the current state."""


class HostedAgentMayBeRunning(HostedSessionError):
    """Raised when Stop, Kill, Forget or Resume refuses because the agent may still run.

    The routes map it to 409 with its text, so the refusal is visible and the row stays
    as it was for a retry (TASK-539).
    """


# Returns a transport of the given kind (the routes pass ``HostedChannel.connect``). Only
# an ERROR row needs one, to end its agent before Stop, Kill or Forget acts on the row. The
# manager asks for the kind the row recorded, so the kill never goes over another kind of
# transport, whose process ids mean nothing for this agent (TASK-611.4).
DaemonConnect = Callable[[str], Awaitable[HostedTransport]]


def _refused_uuid_shape(value: Any) -> str:
    """Describe a refused ``claude_session_uuid`` WITHOUT reproducing any of its bytes.

    Named, not typed, for the two string cases: the empty string IS a ``str``, so a bare
    type name would read as a type complaint about one of the shapes this refusal exists
    for. ``_restore_instance_id`` draws the same distinction for a falsy instance_id.

    The bytes never appear, in any form (#1392). Two sinks, both outside redaction's normal
    reach: a ``logger.warning`` and the message of the :class:`HostedSessionError` that
    :func:`build_hosted_argv` raises, which the resume route renders as a 409 ``detail`` in
    the browser. A session id is exactly the class :mod:`~clauster.redact` masks, and the
    day this refusal fires on a *real* id is the day claude changed its format — so passing
    the value through ``sanitize_line`` would not redact it, only strip its ANSI. Invariant
    4 says nothing sensitive reaches a log or the browser unmasked, and a shape name is the
    only description that satisfies it for every input at once. The length is safe to state
    and is what tells an operator whether the record holds a truncated id or something else
    entirely.

    The operator does not need the token to act. The 409 is raised about one known
    instance, and the log line names the field and its store the same way its three
    siblings (:func:`_as_pid`, :func:`_as_proc_start`, :func:`_as_permission_mode`) name
    theirs — none of them reproduces a value either. The record is a JSON object with one
    ``claude_session_uuid``; whoever opens it reads the token there, where it was already
    readable, instead of from a log a wider audience can see.
    """
    if not isinstance(value, str):
        return type(value).__name__
    return "empty string" if not value else f"malformed, {len(value)} chars"


def build_hosted_argv(
    claude_binary: str,
    *,
    permission_mode: PermissionMode,
    resume_uuid: str | None = None,
) -> list[str]:
    """Build the headless stream-json spawn argv for a hosted session.

    ``claude_binary`` must already be an absolute, resolved path (validate-before-
    spawn is the caller's job). ``resume_uuid`` adds ``--resume <uuid>`` for
    deterministic conversation resume (CL-7); omit it for a fresh session.

    ``resume_uuid`` is shape-checked *here* — the last seam before the value becomes an
    argv token, and the ONE place a refusal blocks execution (#1392, #1419). The persisted
    read (:func:`_as_session_uuid`) deliberately KEEPS an off-shape non-empty value so an
    operator has something to repair by hand; the display gate
    (:attr:`~clauster.models.RemoteControlInstance.claude_session_uuid_usable`) then hides
    Resume for it. So a future path that reaches the spawn without going through those two
    still cannot put a flag-shaped string next to ``--resume``, because this check shares
    the :func:`~clauster.models.is_session_uuid` predicate with the display gate. A refusal
    **raises** :class:`HostedSessionError` rather than dropping the flag — dropping it
    would silently start a *fresh* conversation under a name the operator asked to
    resume, and the resume route already maps this error to 409. The refusal is described
    by :func:`_refused_uuid_shape`, the same helper the persisted-read refusal logs with,
    so the two say the same thing about the same value — and, critically, neither of them
    reproduces its bytes: this message is rendered in the browser as that 409's ``detail``,
    and a session id is exactly what invariant 4 keeps out of a log or a page. It also must
    not assume a ``str``: a caller bypassing the mapper is exactly what this seam exists
    for, and the helper answers a non-string with its type name.

    ⚠️ The check runs BEFORE :meth:`HostedSession.start` subscribes to the process
    stream, which is why a refusal leaks nothing. Subscribing first would leak an
    undrained subscriber, and ``start``'s ``except BaseException`` cleanup would not
    cover it — the raise happens outside that ``try``.

    ``permission_mode`` of :data:`~clauster.config.INHERIT_PERMISSION_MODE` emits **no**
    ``--permission-mode`` flag (#1231), so the session starts in its own default mode
    instead of one forced into its spawn-time system prompt. The sentinel is a Clauster
    value only and never reaches the argv.
    """
    argv = [claude_binary, *_STREAM_JSON_ARGS]
    if permission_mode != INHERIT_PERMISSION_MODE:
        argv += ["--permission-mode", permission_mode]
    if resume_uuid is not None:
        if not is_session_uuid(resume_uuid):
            raise HostedSessionError(
                f"refusing an unusable resume session id: {_refused_uuid_shape(resume_uuid)}"
            )
        argv += ["--resume", resume_uuid]
    return argv


def _as_seq(value: Any) -> int | None:
    """Return ``value`` as a daemon frame seq, or ``None`` when it isn't one.

    ``bool`` is rejected explicitly: it subclasses ``int``, so a daemon answering
    ``true`` would otherwise be read as seq 1 and silently bound a suppression or
    gap window. Seqs arrive as untrusted JSON, so every read goes through here.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


@dataclass
class _ControlRequest:
    """A parked control-plane request awaiting an explicit response (CL-5)."""

    request_id: str
    subtype: str
    request: dict[str, Any]


def _parked_record(requests: Collection[_ControlRequest]) -> list[dict[str, Any]] | None:
    """Project parked prompts to their persisted record, or ``None`` when there are none.

    The request is kept whole, not redacted: an allow with no ``updatedInput`` sends the
    original tool input back (:meth:`HostedSession.respond_control`), so a redacted copy
    would change the tool call. The store lives in the private state dir, and claude's
    own transcript holds the same input on disk (TASK-537).
    """
    if not requests:
        return None
    return [
        {"request_id": r.request_id, "subtype": r.subtype, "request": r.request} for r in requests
    ]


def _parked_from_record(process_id: str, value: Any) -> tuple[_ControlRequest, ...]:
    """Rebuild the parked prompts of one persisted record; skip and log a malformed entry."""
    if value is None:
        return ()
    entries = value if isinstance(value, list) else [value]
    requests: list[_ControlRequest] = []
    for entry in entries:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("request_id"), str)
            and isinstance(entry.get("subtype"), str)
            and isinstance(entry.get("request"), dict)
        ):
            requests.append(
                _ControlRequest(entry["request_id"], entry["subtype"], entry["request"])
            )
        else:
            logger.warning("hosted: a stored parked prompt of %s is unreadable", process_id)
    return tuple(requests)


def _merged_requests(
    first: Collection[_ControlRequest], second: Collection[_ControlRequest]
) -> tuple[_ControlRequest, ...]:
    """Join two prompt lists, keeping the first entry for each request id."""
    seen: dict[str, _ControlRequest] = {}
    for request in (*first, *second):
        seen.setdefault(request.request_id, request)
    return tuple(seen.values())


def _lost_prompts_note(requests: Collection[_ControlRequest]) -> str:
    """Name the prompts a restart could not restore, for the row's error detail (TASK-537)."""
    names = []
    for request in requests:
        tool = request.request.get("tool_name")
        name = tool if isinstance(tool, str) and tool else request.subtype or "control request"
        names.append(f"{name} (request {request.request_id})")
    return (
        "; the agent was waiting on a permission prompt that Clauster could not restore, "
        f"so it cannot be answered here: {', '.join(names)}"
    )


@dataclass(frozen=True)
class _LostRow:
    """What a row lost to the connection carries to its retry (TASK-526).

    ``client`` is the connection the row was lost on: a retry over that same client
    is skipped, because it would only wait out the same timeout again. ``requests``
    are the prompts the loss resolved locally. No control_response reached the
    agent, so it still waits on them, and the replay does not send them again (the
    cursor is past them). ``event_seq`` is the retired session's last event number,
    so a browser that reopens the view with ``?after=`` that number still sees the
    new session's events. ``retired`` is that session itself, whose open viewers a
    successful retry tells to reconnect (:meth:`HostedSession.notify_replaced`).
    """

    client: HostedTransport
    requests: tuple[_ControlRequest, ...] = ()
    event_seq: int = 0
    retired: HostedSession | None = None


class HostedSession:
    """One headless stream-json ``claude`` session driven over the claustrum daemon.

    Construct with a connected :class:`HostedTransport`, a client-chosen
    ``process_id`` (a ULID — claustrum's spawn contract is client-keyed), and the
    resolved ``claude`` binary; then :meth:`start` to spawn and begin pumping the
    stream. Read live events via :meth:`subscribe`, drive the conversation with
    :meth:`send_message`, answer parked control requests with
    :meth:`respond_control`, and end it with :meth:`stop`.
    """

    def __init__(
        self,
        client: HostedTransport,
        process_id: str,
        claude_binary: str,
        *,
        ring_size: int = _DEFAULT_RING_SIZE,
        queue_maxsize: int = _DEFAULT_QUEUE_MAXSIZE,
        stop_grace: float | None = None,
        on_permission_needed: Callable[[str, str], None] | None = None,
    ) -> None:
        """Configure the session; nothing spawns until :meth:`start`.

        ``stop_grace`` defaults to the module-level :data:`_STOP_GRACE_SECONDS`,
        resolved at construction (not import) so a test can shorten it via the
        global — including for sessions that :class:`HostedManager` builds internally.

        ``on_permission_needed`` is an optional best-effort callback invoked with
        ``(process_id, subtype)`` whenever a control request is *parked* (a tool-
        permission prompt or unknown subtype that is never auto-answered) — the #432
        "come look" hook. It must not raise and must not block: it is called inline on
        the stream-pump path, so the wiring schedules a fire-and-forget webhook and
        returns. ``None`` (the default, used in unit tests) disables it.
        """
        self._client = client
        self._process_id = process_id
        self._claude_binary = claude_binary
        self._on_permission_needed = on_permission_needed
        # Raise any caller-supplied queue to the full-snapshot floor: a smaller queue would
        # keep the OLDEST replayed events and drop the freshest on a first-view reconnect
        # (_Subscriber.offer drops the NEW event when full). See _DEFAULT_QUEUE_MAXSIZE (#422).
        self._queue_maxsize = max(queue_maxsize, ring_size + 1)
        self._stop_grace = stop_grace if stop_grace is not None else _STOP_GRACE_SECONDS
        self.status: InstanceStatus = InstanceStatus.STARTING
        self.exit_code: int | None = None
        self.claude_session_uuid: str | None = None
        self.agent_pid: int | None = None
        self.agent_proc_start: float | None = None
        # Why the pump's failure path latched ERROR, for the row (TASK-461): it names a
        # kill that failed, so a row whose agent may still run says so, not only the log.
        self.error_detail: str | None = None
        # The parked requests that _latch_lost resolved locally (TASK-526); see repark().
        self.lost_requests: tuple[_ControlRequest, ...] = ()
        # Highest *daemon* frame seq drained — the reattach replay cursor across
        # clauster restarts (distinct from _event_seq, the clauster-side ring seq).
        self.daemon_last_seq = 0
        # Daemon seq through which replayed DATA frames are already represented by
        # transcript history this session rehydrated on reattach (#1045). Frames at or
        # below it are dropped so the seam can't double-render a turn; 0 suppresses
        # nothing, which is the state of every session that did not rehydrate.
        self._rehydrated_through = 0
        self._ring: deque[Mapping[str, Any]] = deque(maxlen=ring_size)
        self._event_seq = 0
        # Event numbers at or below this one belong to a retired session (continue_from).
        self._seq_floor = 0
        # Subscriber list: the DEPTH-bound (per-subscriber queue) is bounded above by
        # _queue_maxsize; the BREADTH-bound (list length) is the count of live WS
        # connections to this one session — unsubscribe() drops each on disconnect, so
        # it tracks concurrent viewers and is not an unbounded accumulation.
        self._subscribers: list[_Subscriber] = []
        self._pending: dict[str, _ControlRequest] = {}
        # Requests respond_control claimed out of _pending whose answer write is still in
        # flight (Greptile on PR 1858). The agent waits on them until the write lands, so
        # the stored and lost views include them (TASK-537).
        self._answering: dict[str, _ControlRequest] = {}
        # Set once a kill of this agent was confirmed: it waits on nothing any more, so a
        # failed answer write afterwards must not keep its prompt.
        self._agent_ended = False
        # Latched at the start of stop() so a concurrent respond_control fails closed
        # rather than writing a control_response into a session being killed.
        self._stopping = False
        self._stream: TransportStream | None = None
        self._source: asyncio.Queue[Mapping[str, Any]] | None = None
        self._pump_task: asyncio.Task[None] | None = None

    @property
    def process_id(self) -> str:
        """The client-chosen daemon process id for this session."""
        return self._process_id

    @property
    def client(self) -> HostedTransport:
        """The daemon connection this session currently runs over."""
        return self._client

    @property
    def pending_requests(self) -> list[_ControlRequest]:
        """Snapshot of parked control requests awaiting a response (CL-5 surfaces these)."""
        return list(self._pending.values())

    @property
    def stored_requests(self) -> tuple[_ControlRequest, ...]:
        """Every prompt the agent may still wait on, for the persisted record (TASK-537).

        The parked ones, those whose answer write is in flight, and those a loss took
        out of the parked set (:attr:`lost_requests`).
        """
        return _merged_requests(self._waiting(), self.lost_requests)

    def _waiting(self) -> tuple[_ControlRequest, ...]:
        """Return the parked prompts plus those whose answer write has not landed yet.

        Empty once a kill or an exit ended the agent (:meth:`end_lost`): an answer still
        in flight then reaches nobody, so nothing is stored or saved as lost for it.
        """
        if self._agent_ended:
            return ()
        return _merged_requests(self._pending.values(), self._answering.values())

    @property
    def agent_ended(self) -> bool:
        """Whether a confirmed kill or an exit ended the agent (it runs no more)."""
        return self._agent_ended

    def end_lost(self) -> None:
        """Record that a kill of the agent was confirmed: drop the prompts it waited on."""
        self.lost_requests = ()
        self._agent_ended = True

    async def start(
        self,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        permission_mode: PermissionMode = "acceptEdits",
        resume_uuid: str | None = None,
        want_pid: bool = False,
    ) -> None:
        """Spawn the agent and begin pumping its stream.

        Subscribes to the process stream *before* spawning so no early frame is
        missed, then launches the background pump. ``want_pid`` opts into the
        claustrum CT-1 ``pid``/``startTime`` result fields when the daemon
        supports them (absent → :attr:`agent_pid` stays ``None``).
        """
        if self._pump_task is not None:
            raise HostedSessionError("hosted session already started")
        argv = build_hosted_argv(
            self._claude_binary, permission_mode=permission_mode, resume_uuid=resume_uuid
        )
        self._stream = self._client.stream(self._process_id)
        self._source = self._stream.subscribe()
        try:
            result = await self._client.spawn(
                self._process_id, argv[0], args=argv[1:], cwd=cwd, env=env, want_pid=want_pid
            )
        except BaseException:
            # spawn RPC failed / timed out / was cancelled — drop the subscription we just made
            # so we don't leak an undrained subscriber on the stream (mirrors reattach not-found).
            self._drop_subscription()
            raise
        pid = result.get("pid")
        self.agent_pid = pid if isinstance(pid, int) else None
        start_time = result.get("startTime")
        self.agent_proc_start = float(start_time) if isinstance(start_time, (int, float)) else None
        self.status = InstanceStatus.RUNNING
        self._pump_task = asyncio.create_task(self._pump())

    async def reattach(
        self,
        from_seq: int = 0,
        *,
        history_loader: Callable[[], Awaitable[list[dict[str, Any]] | None]] | None = None,
    ) -> dict[str, Any]:
        """Reattach to an already-running daemon process, replaying frames past ``from_seq``.

        Used on clauster restart (CL-6): the agent kept running on the daemon while
        we were down. Subscribes before the ``process.reattach`` RPC so no replayed
        frame is missed, then — if the process is *found* — pumps the replay + live
        tail. A not-found process means the session was lost while we were down, so
        status latches to ``crashed`` and nothing is pumped. Returns the daemon's
        ``{found, running, firstSeq, lastSeq}`` result. ``from_seq`` is the persisted
        :attr:`daemon_last_seq`; a stale/zero value only costs replay overlap (the
        client de-dupes by seq), never a double-emit.

        The opposite direction — the daemon's capped replay buffer having *evicted*
        frames past ``from_seq`` — is reported rather than absorbed: see
        :meth:`_note_replay_gap` (#1175).
        ``history`` is the session's prior conversation read from claude's on-disk
        transcript (already redacted); when supplied it is restored into the ring
        before the pump starts, so a reattached session's view shows the conversation
        ``history_loader`` reads the session's prior conversation from claude's
        on-disk transcript, so a reattached session's view shows the conversation it
        had before the restart instead of an empty pane (#1045). It is a *callable*,
        not a pre-read list, because **it must run after the reattach RPC** — see
        :meth:`_rehydrate` for why reading first loses data.
        """
        if self._pump_task is not None:
            raise HostedSessionError("hosted session already started")
        self._stream = self._client.stream(self._process_id)
        self._source = self._stream.subscribe()
        try:
            result = await self._client.reattach(self._process_id, from_seq)
            if not result.get("found"):
                self._drop_subscription()  # session gone while we were down
                self.status = InstanceStatus.CRASHED
                return result
            # RING ORDER — history -> gap marker -> replayed frames, all before the
            # pump starts. Restored history is the OLDEST content; the gap sits
            # between it and the surviving tail. The marker is deliberately NOT
            # suppressed for a session that rehydrated: the transcript restores
            # conversation *turns* only, so stderr and control-plane frames inside
            # the evicted range are still gone — dropping it would claim a
            # completeness we don't have (the restart docs state this composition).
            backlog: list[Mapping[str, Any]] = []
            if history_loader is not None:
                # The subscriber queue is BOUNDED (ring + 1), and the transcript read
                # takes real time on a big .jsonl — a large replay plus live tail can
                # outrun the queue in that window and drop frames before the pump
                # exists (review catch: a dropped control_request parks claude on a
                # prompt the dashboard never shows). Spill the queue into an
                # unbounded local backlog while the read runs; the pump routes it
                # first, so nothing is lost and ring order is unchanged.
                source = self._source

                async def _spill() -> None:
                    """Drain the source queue into the local backlog while history loads."""
                    while True:
                        backlog.append(await source.get())

                spill = asyncio.create_task(_spill())
                try:
                    history = await history_loader()
                finally:
                    spill.cancel()
                    try:
                        await spill
                    except asyncio.CancelledError:
                        pass
                self._rehydrate(history, result.get("lastSeq"))
            gap_first = self._note_replay_gap(result.get("firstSeq"), from_seq)
            # SYNCHRONOUS with the report (#1175 review catch): the evicted range is
            # unrecoverable by definition, so the cursor jumps past the hole here
            # rather than waiting for the pump's first drained frame — a crash in
            # that window re-reported the same gap and re-replayed the survivors.
            self.daemon_last_seq = max(
                self.daemon_last_seq,
                from_seq,
                (gap_first - 1) if gap_first is not None else 0,
            )
        except BaseException:
            # RPC failed, or the history read raised/was cancelled — drop the
            # subscription we made above, mirroring start(); reattach_all() discards
            # the session on error, so nothing else would.
            self._drop_subscription()
            raise
        # If not running, the exit frame (seq > from_seq) replays through the pump,
        # which latches the terminal status; "stopped" is the neutral default until.
        self.status = InstanceStatus.RUNNING if result.get("running") else InstanceStatus.STOPPED
        self._pump_task = asyncio.create_task(self._pump(backlog))
        return result

    async def rebind(self, client: HostedTransport) -> dict[str, Any]:
        """Continue this running session over a new daemon connection (TASK-518).

        The daemon ended the old connection, but the agent kept running under it
        (claustrum ``streams.md``: a process survives the disconnect). This moves the
        session to ``client`` *in place*: the ring, the browser subscribers and the
        parked permission prompts stay, so an open view goes on streaming and a prompt
        that waited through the drop can still be answered.

        The :class:`TransportStream` stays too, adopted by the new client, and the
        reattach asks from the stream's own ``last_seq``. The stream holds any partial
        line of the frame at that seq, so the replay completes the line instead of
        losing its head. Events the old connection delivered but the pump had not
        routed yet are kept as a backlog and routed first.

        Ring order is the one :meth:`reattach` gives: old events, then the ``gap``
        marker when the daemon's replay buffer evicted frames past our cursor, then
        the replay. The daemon sends the replay *before* the result, so the marker
        cannot go through :meth:`_emit` here. It goes into the backlog, between the
        events it separates.

        Returns the daemon's reattach result. On ``found: false`` the agent is gone:
        the session latches ERROR with a ``lost`` event (fail closed) and nothing is
        pumped. Any failure after the pump stopped, a cancel included, also latches
        ERROR before it propagates, so the session is never left "running" with no
        pump. Each of these latches runs with no await before it, so a second cancel
        cannot skip it.
        """
        if self.status != InstanceStatus.RUNNING or self._stream is None:
            raise HostedSessionError(f"cannot rebind a {self.status} hosted session")
        stream = self._stream
        old_source = self._source
        try:
            await self._teardown()  # cancel the pump; its finally drops the subscription
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # _teardown() swallows CancelledError around the pump it awaits, which
                # also eats a cancel aimed at us (a shutdown). Honour it here.
                raise asyncio.CancelledError
            backlog: list[Mapping[str, Any]] = []
            while old_source is not None and not old_source.empty():
                backlog.append(old_source.get_nowait())
            client.adopt_stream(stream)
            self._client = client
            self._stream = stream
            self._source = stream.subscribe()
            from_seq = stream.last_seq
            stream.begin_replay(from_seq)
            result = await client.reattach(self._process_id, from_seq)
        except BaseException as exc:
            self._drop_subscription()
            cause = str(exc) if isinstance(exc, HostedTransportError) else type(exc).__name__
            self._latch_lost(redact_for_disk(f"{_REATTACH_FAILED_PREFIX}: {cause}"))
            raise
        if not result.get("found"):
            self._drop_subscription()
            self._latch_lost(_RECONNECT_LOST_DETAIL)
            return result
        gap = self._replay_gap(result.get("firstSeq"), from_seq)
        if gap is not None:
            backlog.append({**gap, "type": "replay_gap"})
            # Synchronous with the report, as in reattach(): the evicted range is gone.
            self.daemon_last_seq = max(self.daemon_last_seq, gap["to_seq"] - 1)
        self._pump_task = asyncio.create_task(self._pump(backlog))
        return result

    async def fail_lost(self, reason: str) -> None:
        """Stop pumping and latch ERROR with a visible ``lost`` event (fail closed).

        For a session whose daemon connection is gone and could not be replaced, so
        no kill can reach the agent: unlike :meth:`_fail_closed`, this sends none.
        """
        await self._teardown()
        self._latch_lost(reason)

    def _latch_lost(self, reason: str) -> None:
        """Latch ERROR first, then resolve parked requests and emit ``lost``.

        The resolved requests are kept in :attr:`lost_requests`: no control_response
        was written, so the agent still waits on them, and a retry over a later
        connection parks them again (:meth:`repark`, TASK-526).
        """
        self.status = InstanceStatus.ERROR
        self.lost_requests = _merged_requests(self.lost_requests, self._waiting())
        self._resolve_parked()
        self._emit({"type": "lost", "reason": reason})

    @property
    def event_seq(self) -> int:
        """The number of the newest event in the ring (0 before the first one)."""
        return self._event_seq

    def continue_from(self, event_seq: int) -> None:
        """Start this ring's numbering after ``event_seq``, a retired session's (TASK-526).

        A browser that watched the retired session reopens the view with ``?after=``
        that number, and :meth:`subscribe` sends only the events above it. Call this
        before :meth:`reattach`, so the restored history and the replay are above it.
        The numbers up to ``event_seq`` were never in this ring, so :meth:`subscribe`
        does not report them as a gap to a new viewer. A view that stayed open keeps
        its old events and gets the restored history again below them: a duplicate,
        the safe direction that :meth:`_rehydrate` accepts too.
        """
        self._event_seq = max(self._event_seq, event_seq)
        self._seq_floor = self._event_seq

    def repark(self, requests: Collection[_ControlRequest]) -> None:
        """Park again the prompts a lost connection or a restart took away (TASK-526, 537).

        For a session that a retry or a restart reattached while the agent still runs:
        the agent still waits on these prompts, and the replay starts past them, so
        without this the row would read "running" with a prompt that nobody can see. A
        request that is parked already is left alone.

        One edge is carried over, not added: an answer whose write failed with the
        session still running is parked again by :meth:`respond_control`, although
        the daemon may have taken the write. Such a prompt comes back here too, so a
        second answer can reach the agent. The same is true inside one connection.
        """
        for parked in requests:
            if parked.request_id not in self._pending:
                self._park(parked)

    def notify_replaced(self) -> None:
        """Tell this retired session's open viewers to reconnect (TASK-526).

        A retry reattached the agent under a new session, but an open view still
        reads this session's queue, and its ``lost`` event marked the view as ended.
        The ``reattached`` event goes to each queue directly, not through
        :meth:`_emit`: it has no ``event_seq``, so the viewer reconnects from this
        session's last event, which is where the new session's numbering continues.
        """
        event: ReattachedEvent = {"type": "reattached"}
        for sub in self._subscribers:
            sub.offer(event)

    def _drop_subscription(self) -> None:
        """Release the stream subscription for a start/reattach that will never pump."""
        if self._stream is not None and self._source is not None:
            self._stream.unsubscribe(self._source)
        self._stream, self._source = None, None

    async def detach(self) -> None:
        """Drop the local pump + stream subscription *without* killing the agent.

        Clauster-shutdown counterpart to :meth:`stop`: the daemon owns the agent and
        survives our restart (it ``setsid``s away from our cgroup), so we leave it
        running for :meth:`reattach` next start rather than sending it a signal.
        Idempotent; leaves status untouched (the remote process is still alive).
        """
        await self._teardown()

    async def send_message(self, text: str) -> None:
        """Send one user turn to the agent as a stream-json input frame.

        The minimal SDK input shape ``{"type":"user","message":{"role","content"}}``
        is what ``--input-format stream-json`` accepts; Desktop adds uuid/session_id/
        timestamp envelopes but the agent does not require them.
        """
        if self.status != "running":
            raise HostedSessionError(f"cannot send to a {self.status} hosted session")
        await self._write_stdin({"type": "user", "message": {"role": "user", "content": text}})

    async def respond_control(self, request_id: str, response: dict[str, Any]) -> None:
        """Answer a parked control request with a success ``control_response``.

        Removes it from :attr:`pending_requests` and fans out a ``control_resolved``
        event so other watchers (and browser reconnects replaying the ring) see the
        request is answered, not still actionable. CL-5 supplies the permission
        allow/deny ``response`` payload (``{"behavior": ...}``); this owns transport.

        Call it shielded, as :meth:`HostedManager.respond` does: the first chunk of the
        answer is on the socket before the first await, so only the daemon's reply may
        settle it.
        """
        if self.status != "running":
            # Guard before consuming the parked request: a crashed/stopped session
            # would make the stdin write raise HostedTransportError (which the API doesn't
            # map), and the request would be consumed with no control_response sent.
            raise HostedSessionError(f"cannot respond on a {self.status} hosted session")
        if self._stopping:
            # stop() is mid-flight (status is still "running" during the SIGINT grace);
            # don't write a response into a session we're tearing down.
            raise HostedSessionError("hosted session is stopping")
        if request_id not in self._pending:
            raise HostedSessionError(f"no parked control request {request_id!r}")
        # Claim the request atomically (no await between the check and the pop, so
        # under asyncio's cooperative model this is exclusive): a concurrent
        # responder would now fail the existence check rather than racing us past
        # it and writing a second control_response for the same request_id.
        # Popping BEFORE the await below is also load-bearing for the failure path:
        # a concurrent _on_exit/_resolve_parked() then can't see this id in _pending,
        # so the except branch is the SOLE emitter of its control_resolved (no dupe).
        parked = self._pending.pop(request_id)
        if response.get("behavior") == "allow" and "updatedInput" not in response:
            # The CLI's can_use_tool response schema requires updatedInput on every
            # allow (a bare {"behavior": "allow"} fails its union validation and the
            # tool call errors out as if denied). Default it to the parked request's
            # original input — "allow unchanged".
            tool_input = parked.request.get("input")
            response = {
                **response,
                "updatedInput": tool_input if isinstance(tool_input, dict) else {},
            }
        # In flight until the write lands: a loss or a persist during the await still sees
        # it (Greptile on PR 1858), because the agent waits on it until then.
        self._answering[request_id] = parked
        # No await between the checks above and the write: _send writes the first chunk of
        # the answer before its first await, so a stop() or a fail-closed latch cannot slip
        # in between. The caller (HostedManager.respond) shields this whole call, so a
        # cancelled caller cannot decide the outcome either: the daemon's reply does.
        try:
            await self._send_control_response(request_id, response)
        except BaseException:
            # Any failure, not only a daemon error (review): an unexpected error is a bug,
            # and a cancel can still reach this shielded task at loop teardown. The agent
            # may still wait in each case, so the prompt is kept, not dropped.
            # Restore the claim if the transport write fails: the request must stay
            # parked and retryable — but only while the session is still answerable. If a
            # concurrent exit/error drained _pending during the await (or stop() latched),
            # re-parking would resurrect a dead prompt that 409s forever with no
            # resolution; resolve it as interrupted instead so the live UI drops it.
            if self.status == "running" and not self._stopping:
                self._pending.setdefault(request_id, parked)
            else:
                if (
                    self.status in (InstanceStatus.RUNNING, InstanceStatus.ERROR)
                    and not self._agent_ended
                ):
                    # No answer reached the agent, and no kill was confirmed, so it may
                    # still wait on this: keep it with the lost prompts (TASK-537). For an
                    # ERROR latch this repeats what its _waiting() snapshot already kept;
                    # the stopping case (still RUNNING) depends on it alone. The status
                    # test is defensive: an exit sets _agent_ended before STOPPED/CRASHED.
                    self.lost_requests = _merged_requests(self.lost_requests, (parked,))
                self._emit(
                    {
                        "type": "control_resolved",
                        "request_id": request_id,
                        "behavior": "interrupted",
                    }
                )
            raise
        finally:
            self._answering.pop(request_id, None)
        # Answered: a loss during the write saved it with the lost prompts; it waits no more.
        self.lost_requests = tuple(r for r in self.lost_requests if r.request_id != request_id)
        self._emit(
            {
                "type": "control_resolved",
                "request_id": request_id,
                "behavior": response.get("behavior"),
            }
        )

    async def stop(self) -> None:
        """Interrupt the agent (SIGINT), then escalate to SIGKILL if it lingers.

        Idempotent: stopping an already-exited session is a no-op. The pump task
        is cancelled and the stream subscription dropped on the way out.
        """
        if self.status in ("stopped", "crashed", "error"):
            await self._teardown()
            return
        self._stopping = True  # reject any concurrent respond_control while we tear down
        try:
            await self._client.kill(self._process_id, signal="INT")
            if self._stream is not None:
                try:
                    await asyncio.wait_for(self._stream.exited.wait(), timeout=self._stop_grace)
                except TimeoutError:
                    await self._client.kill(self._process_id, signal="KILL")
                    # An accepted SIGKILL ends the agent, as in _fail_closed, also when no
                    # exit frame arrives in the grace below: it waits on no prompt now, so
                    # the open views drop them too (they were refused while stopping).
                    self.end_lost()
                    self._resolve_parked()
                    try:
                        # Give the daemon's exit frame for the KILL a chance to land,
                        # so the terminal latch below has an exit code to work with.
                        await asyncio.wait_for(
                            self._stream.exited.wait(), timeout=self._stop_grace
                        )
                    except TimeoutError:
                        pass
        except HostedTransportError as exc:  # daemon loss during stop (CL-4b)
            self.status = InstanceStatus.ERROR
            # The agent may still run: the row says why, as _fail_closed's does.
            self.error_detail = detail = redact_for_disk(f"stop failed: {exc}")
            # Kept, as _latch_lost keeps them: the agent may still wait on these, so they
            # stay stored until a kill ends it (TASK-537, async review catch).
            self.lost_requests = _merged_requests(self.lost_requests, self._waiting())
            self._resolve_parked()  # a dead session must not leave a parked request stranded
            self._emit({"type": "lost", "reason": detail})  # the daemon text can quote anything
        finally:
            await self._teardown()
            if (
                self.status == "running"
                and self._stream is not None
                and self._stream.exited.is_set()
            ):
                # The stream latches `exited` before the exit event reaches the pump's
                # queue, and the teardown above cancels the pump — live, stop() wins
                # that race and the row would stay "running" forever (blocking resume).
                # Latch the terminal status here from the stream's recorded exit code.
                self._on_exit(self._stream.exit_code)

    def subscribe(self, after_seq: int = 0) -> asyncio.Queue[Mapping[str, Any]]:
        """Register a browser watcher, replaying ring events past ``after_seq``.

        Returns a bounded queue pre-loaded with every retained event whose
        ``event_seq`` exceeds ``after_seq`` (a ``gap`` marker first if the ring has
        already evicted past the cursor), then fed live. :meth:`unsubscribe` when
        the consumer goes away.
        """
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue(maxsize=self._queue_maxsize)
        sub = _Subscriber(queue, overflow_type="gap")
        # The numbers up to _seq_floor were never in this ring (continue_from): not a gap
        # for a new viewer (after_seq 0). A viewer that saw only part of the retired
        # session's numbering did miss the rest of it, so it gets the gap marker.
        start = after_seq if after_seq > 0 else self._seq_floor
        if self._ring and self._ring[0]["event_seq"] > start + 1:
            gap: GapRangeEvent = {
                "type": "gap",
                "from_seq": start,
                "to_seq": self._ring[0]["event_seq"],
            }
            sub.offer(gap)
        for event in self._ring:
            if event["event_seq"] > after_seq:
                sub.offer(event)
        self._subscribers.append(sub)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Mapping[str, Any]]) -> None:
        """Drop a watcher's queue (called when its consumer disconnects)."""
        self._subscribers = [s for s in self._subscribers if s.queue is not queue]

    # -- internals ---------------------------------------------------------

    def _note_replay_gap(self, first_seq: Any, from_seq: int) -> int | None:
        """Report a daemon replay range that was evicted before we could read it (#1175).

        The daemon caps its per-process replay buffer (the reference ``claude-ssh``
        at 16 MiB), so a chatty agent can outrun it while clauster is down. Its
        reattach result then carries a ``firstSeq`` *above* our cursor, meaning
        ``from_seq + 1 .. firstSeq - 1`` no longer exist anywhere — not on the
        daemon, and never on us.

        Those frames are unrecoverable, so the hole is reported rather than absorbed:
        it is logged with its exact range and emitted into the ring as a ``gap``
        marker, which the caller orders ahead of the replayed frames so a watcher
        sees the break in position rather than a seamless transcript.

        **The cursor advance is synchronous with the report** (review catch): the
        caller uses the returned ``firstSeq`` to jump :attr:`daemon_last_seq` past
        the hole in the same block that emits the marker. Leaving the advance to the
        pump's first drained frame meant a crash between the report and that frame
        re-reported the same gap and re-replayed the survivors on the next restart.
        The evicted range is unrecoverable *by definition*, so jumping to
        ``firstSeq - 1`` loses nothing — the replay then delivers from ``firstSeq``
        exactly once. Refusing to advance at all would instead re-replay the whole
        surviving buffer every restart and duplicate the transcript.

        **Why an empty buffer is genuinely not a gap.** Verified against the
        claustrum daemon's source (``process.go`` reattach, current main; the v1.10
        cut's handler is byte-identical, its change surface being the
        ``server.version`` removal): ``firstSeq``/``lastSeq`` are only assigned when
        the buffer is non-empty, so an empty buffer puts ``firstSeq: 0`` on the wire
        (the fields are not ``omitempty``). That reads as "no gap" here — correctly,
        because eviction happens only on *append* and always keeps the frame just
        added. A process that emitted anything since our detach therefore has a
        non-empty buffer and a truthful ``firstSeq``; an empty buffer means nothing
        was emitted, so there is nothing to have lost. The fake daemon models this
        (``FakeClaustrum._m_process_reattach``) — don't "fix" either side to report a
        gap for an empty buffer.

        ``first_seq`` is untrusted daemon-supplied JSON, so it goes through
        :func:`_as_seq`; a non-int (or an in-range value) means no gap to report.
        """
        gap = self._replay_gap(first_seq, from_seq)
        if gap is None:
            return None
        self._emit(gap)
        return gap["to_seq"]

    def _replay_gap(self, first_seq: Any, from_seq: int) -> GapRangeEvent | None:
        """Log and return the ``gap`` marker for an evicted replay range, or None.

        The detection half of :meth:`_note_replay_gap`, without the emit, so
        :meth:`rebind` can place the marker in its backlog instead.
        """
        first = _as_seq(first_seq)
        if first is None or first <= from_seq + 1:
            return None
        logger.warning(
            "hosted: daemon replay buffer evicted frames %d-%d for process %s; "
            "that output is lost and cannot be replayed",
            from_seq + 1,
            first - 1,
            self._process_id,
        )
        return {"type": "gap", "from_seq": from_seq, "to_seq": first}

    def _rehydrate(self, history: list[dict[str, Any]] | None, last_seq: Any) -> None:
        """Restore a reattached session's prior conversation into the ring (#1045).

        The hosted transcript lives only in this process's ring, so a clauster
        restart used to leave a reattached Direct session's view empty even though
        the agent — and claude's own ``.jsonl`` — carried the whole conversation.
        ``history`` is that transcript, read **read-only** by the caller (invariant 5:
        claude owns its transcripts) and already redacted by ``usage``; each turn is
        re-emitted here in the same ``{"type": role, "message": {...}}`` shape the live
        stream uses, so the browser renders restored and live turns identically. It is
        passed back through :func:`_redact_obj` regardless — invariant 4 is enforced at
        this module's own boundary, not trusted from the reader.

        **The seam.** The daemon's replay buffer also still holds frames for turns that
        completed while we were down, so restoring the transcript *and* replaying them
        would double-render exactly those turns. The transcript is the authoritative
        record of the conversation up to ``last_seq``, so once it has been restored the
        replay's **data** frames through that cursor are suppressed
        (:meth:`_suppressed_by_history`) — every conversation turn is rendered exactly
        once, from one source.

        **Why the caller reads the transcript AFTER the reattach RPC, never before.**
        ``last_seq`` is the daemon's ``lastSeq`` as of the RPC. Reading the file first
        and reattaching second would let the agent emit frames *during* the read (a
        multi-MB file, read sequentially per session) that land at or below the
        later-captured cursor — suppressed as "already in the transcript" when the
        transcript was snapshotted before they existed. They would be shown nowhere,
        permanently. Reading afterwards inverts the error: the transcript is a superset
        of the replay window, so the failure mode becomes a duplicated turn, which is
        the safe direction.

        One residual race remains and is accepted: claude writes the stream frame and
        flushes the transcript line independently, so a turn that reached the daemon
        just before ``last_seq`` may not be in the file we then read. Its frame is
        suppressed while the transcript lacks it. The window is one turn wide and only
        opens at the instant of reattach; closing it would need a per-turn identity the
        transcript reader does not expose.

        Suppression is skipped entirely when ``last_seq`` is unusable (absent, non-int,
        ``bool``, or zero — which is what the daemon answers for an empty replay
        buffer): on an uncertain cursor the safe direction is a possible duplicate,
        never lost output.
        """
        if not history:
            return
        turns = history[-_REHYDRATE_MAX_TURNS:]
        restored = (
            f"restored {len(turns)} of {len(history)} turns from transcript"
            if len(history) > len(turns)
            else f"restored {len(turns)} turns from transcript"
        )
        self._emit({"type": "frame", "frame": {"type": "system", "subtype": restored}})
        for turn in turns:
            role = turn.get("role")
            content = turn.get("content")
            if not isinstance(content, str) or not content:
                continue  # not a renderable turn — skip rather than emit an empty bubble
            if not isinstance(role, str) or role not in _REHYDRATE_ROLES:
                # The role becomes the frame's `type`, which is what the browser
                # dispatches on. Whitelist it so an unexpected role out of the
                # transcript can never render as a control_request or other
                # privileged frame kind.
                continue
            frame = {"type": role, "message": {"role": role, "content": content}}
            self._emit({"type": "frame", "frame": _redact_obj(frame)})
        bound = _as_seq(last_seq)
        if bound is not None and bound > 0:
            self._rehydrated_through = bound
        logger.info(
            "hosted: restored %d transcript turns for process %s (replay data frames "
            "through seq %d are covered by them)",
            len(turns),
            self._process_id,
            self._rehydrated_through,
        )

    def _suppressed_by_history(self, seq: Any, frame: dict[str, Any]) -> bool:
        """Whether a replayed data frame is already covered by rehydrated history (#1045).

        True only for a session that actually rehydrated, and only for frames at or
        below the daemon ``lastSeq`` captured at reattach — a live frame always renders.

        ``result`` frames are exempt. The transcript reader only yields records that
        carry a ``message``, so it structurally cannot regenerate a ``result`` frame —
        and a ``result`` with ``is_error`` is how a failed turn (auth failure, quota,
        teardown) reaches the operator. Suppressing one would swallow an error state
        into a silently-truncated transcript, which invariant 1 forbids.
        """
        if frame.get("type") == "result":
            return False
        seq_value = _as_seq(seq)
        return (
            self._rehydrated_through > 0
            and seq_value is not None
            and seq_value <= self._rehydrated_through
        )

    async def _pump(self, backlog: list[Mapping[str, Any]] | None = None) -> None:
        """Drain the process stream, routing each event until exit or cancel.

        ``backlog`` carries the frames :meth:`reattach` spilled out of the bounded
        subscriber queue while the transcript was being read (review catch): they are
        routed first, in arrival order, through exactly the same loop — so ring order
        and the suppression/gap logic see one uninterrupted sequence.
        """
        source = self._source
        if source is None:  # pragma: no cover - start() always sets it before pumping
            return
        pending = deque(backlog or ())
        try:
            while True:
                event = pending.popleft() if pending else await source.get()
                etype = event.get("type")
                seq = event.get("seq")
                seq_value = _as_seq(seq)
                if seq_value is not None and seq_value > self.daemon_last_seq:
                    self.daemon_last_seq = seq_value  # advance the reattach replay cursor
                if (
                    self._rehydrated_through
                    and seq_value is not None
                    and seq_value > self._rehydrated_through
                ):
                    # Past the rehydration window: the replay it covered is drained, so
                    # stop filtering. Makes the window terminal rather than a standing
                    # filter, so a daemon that under-reported `lastSeq` self-corrects on
                    # the first live frame instead of blanking the pane for good (#1045).
                    self._rehydrated_through = 0
                if etype == "line":
                    await self._on_line(event.get("stream"), event.get("line", ""), seq)
                elif etype == "exit":
                    self._on_exit(event.get("exit_code"))
                    return
                elif etype == "overflow":
                    self._emit({"type": "gap", "dropped": event.get("dropped", 0)})
                elif etype == "replay_gap":
                    # Only rebind() puts this in a backlog; the daemon never sends it.
                    self._emit(
                        {
                            "type": "gap",
                            "from_seq": event["from_seq"],
                            "to_seq": event["to_seq"],
                        }
                    )
        except asyncio.CancelledError:
            raise
        except HostedTransportError as exc:  # daemon loss mid-pump (CL-4b)
            # A daemon-side failure surfaced through the reader or a stdin write; report it,
            # don't swallow. An RpcError comes from a healthy daemon whose agent still runs,
            # so this path ends the agent too; on a lost connection that kill just fails.
            await self._fail_closed(str(exc))
        except Exception as exc:  # any other failure while routing a frame (#1342)
            # Fail visibly instead of letting the task die with the session still shown as
            # running and nothing on its stream. CancelledError is a BaseException, so it
            # is not caught here.
            # The reason names only the exception class: its message can quote frame
            # content and the lost event goes to the browser unredacted. The full
            # traceback goes to the server log; its formatter masks known token and id
            # shapes only, which is the same guarantee every other server log line has.
            logger.exception("hosted: pump for process %s failed", self._process_id)
            await self._fail_closed(f"internal error ({type(exc).__name__})")
        finally:
            # The pump owns the subscription it drains; drop it whenever the pump exits on its
            # own (natural exit, daemon loss, or cancel) so a subscriber is never left on the
            # stream until a later stop()/detach(). _teardown()'s unsubscribe is guarded on
            # `self._source`, so this stays idempotent when both run.
            if self._stream is not None and self._source is source:
                self._stream.unsubscribe(source)
                self._source = None

    async def _fail_closed(self, reason: str) -> None:
        """Latch ERROR, resolve parked requests, emit ``lost``, then SIGKILL the agent.

        The pump's failure path (#1342). Status changes BEFORE any emit, so a fault inside
        ``_emit`` itself still leaves a truthful row, and the kill sits in a ``finally`` so
        that fault cannot skip it. Parked requests resolve as "interrupted": no
        control_response is written, so a still-parked request is never answered with an
        allow (fail closed).

        **Why the agent is killed.** Nothing reads its output or answers its prompts any
        more. An ERROR row is also one :meth:`stop` treats as already ended, and one Resume
        and Forget accept: a live agent would let Resume start a second agent on the same
        conversation, and let Stop or Forget drop it unkilled. Its transcript survives, so
        Resume reloads the conversation.

        **Why one SIGKILL, not stop()'s INT-then-grace-then-KILL.** No await sits between
        the ERROR assignment and the kill's socket write (``kill`` → ``call`` → ``_send``
        writes before its first ``drain``), so the kill is on the wire before any Resume
        can act on the ERROR row, and a later cancel (Stop, Forget, Resume's detach)
        cannot drop it. A grace window would reopen exactly that race. Keep it that way:
        no await may be added before the kill.

        "On the wire first" is not "handled first": the daemon serves one connection's
        requests concurrently. So Resume does not rely on this kill. It sends its own
        and waits for the answer before it spawns (TASK-461,
        :meth:`HostedManager._resume_locked`).

        A kill the daemon cannot take (the connection is gone, or the daemon refused it)
        is not raised: it goes into :attr:`error_detail`, which the row shows, because
        the agent may still run.
        """
        self.status = InstanceStatus.ERROR
        try:
            # Redacted for the browser too: a daemon error's text can quote anything.
            self.error_detail = detail = redact_for_disk(reason)
            # Kept until the kill below is accepted: if it fails, the agent may still
            # wait on these, and they stay stored (TASK-537).
            self.lost_requests = _merged_requests(self.lost_requests, self._waiting())
            self._resolve_parked()
            self._emit({"type": "lost", "reason": detail})
        finally:
            try:
                await self._client.kill(self._process_id, signal="KILL")
                self.end_lost()
            except HostedTransportError as kill_exc:
                logger.warning(
                    "hosted: could not end agent %s after pump failure: %s",
                    self._process_id,
                    kill_exc,
                )
                self.error_detail = redact_for_disk(
                    f"{reason}; could not end the agent, it may still be running: {kill_exc}"
                )

    async def _on_line(self, stream: Any, line: str, seq: Any = None) -> None:
        """Route one reassembled output line: stderr/non-JSON as text, else by frame type.

        ``seq`` is the daemon frame seq the line arrived on; it gates only the
        rehydration seam (:meth:`_suppressed_by_history`, #1045). It defaults to
        ``None`` rather than 0 so an unseq'd call fails *away* from suppression —
        0 would compare below every window and silently drop the line.
        """
        if stream == "stderr":
            self._emit({"type": "stderr", "text": sanitize_line(line)})
            return
        if not line.strip():
            return
        try:
            frame = json.loads(line)
        except (ValueError, RecursionError):
            # Not NDJSON — forward as opaque text rather than dropping it silently.
            # RecursionError: a deeply-nested line overflows the recursive JSON scanner and
            # raises RecursionError on every supported interpreter (the message changed from
            # "maximum recursion depth exceeded" on <=3.13 to "Stack overflow" on 3.14+, but
            # not the type), and it is not a ValueError — so without this arm it escapes into
            # `_pump`, whose catch-all then ends the whole session as ERROR for one bad
            # line (#1342; before that catch-all the pump died silently). The scanner's
            # depth ceiling is low — on the order of a thousand nested levels — and the
            # agent output line is unbounded, so a hostile line reaches it on every platform.
            # Degrading to opaque text isolates the bad frame instead of the stream.
            self._emit({"type": "text", "text": sanitize_line(line)})
            return
        if not isinstance(frame, dict):
            self._emit({"type": "text", "text": sanitize_line(line)})
            return
        if frame.get("type") == "control_request":
            await self._handle_control_request(frame)
            return
        # Capture the uuid BEFORE any suppression: the replayed `system` init frame is
        # where it comes from, and a rehydrated session still needs it for --resume.
        self._capture_session_uuid(frame)
        if self._suppressed_by_history(seq, frame):
            return
        self._emit({"type": "frame", "frame": _redact_obj(_drop_delta_text(frame))})

    async def _handle_control_request(self, frame: dict[str, Any]) -> None:
        """Auto-ack the MCP handshake/transport subtypes; park anything else (fail-closed).

        The auto-answered set is exactly :data:`_AUTO_ACK_SUBTYPES` (``initialize`` and
        ``mcp_message``); every other subtype — notably ``can_use_tool`` — is parked.
        """
        request_id = frame.get("request_id")
        request = frame.get("request")
        request = request if isinstance(request, dict) else {}
        subtype = request.get("subtype")
        if not isinstance(request_id, str):
            logger.warning("hosted: control_request without a string request_id; ignoring")
            return
        if isinstance(subtype, str) and subtype in _AUTO_ACK_SUBTYPES:
            await self._send_control_response(request_id, {})
            self._emit({"type": "control_ack", "request_id": request_id, "subtype": subtype})
            return
        if request_id in self._pending or request_id in self._answering:
            # Parked already, or its answer is being written: a reattach restored it from
            # the store (TASK-537), and a replay from an older cursor delivers it again.
            return
        # Never auto-answer a request that could grant a capability.
        self._park(
            _ControlRequest(request_id, subtype if isinstance(subtype, str) else "", request)
        )

    def _park(self, parked: _ControlRequest) -> None:
        """Record a control request as pending, show it to watchers, and notify (CL-5)."""
        request_id, request = parked.request_id, parked.request
        self._pending[request_id] = parked
        self._emit(
            {
                "type": "control_request",
                "request_id": request_id,
                "subtype": parked.subtype,
                "request": _redact_obj(request),
            }
        )
        self._notify_permission_needed(parked.subtype)

    def _notify_permission_needed(self, subtype: str) -> None:
        """Best-effort #432 "come look" callback on a parked permission prompt.

        Runs inline on the stream pump, so it must never raise or block — it only
        schedules a fire-and-forget webhook. We send the session's process id and the
        request subtype (e.g. ``can_use_tool``), never the request body: the prompt's
        tool input can carry a path or argument and the operator already sees the
        redacted detail in the live view. Any callback error is logged and swallowed
        so a webhook problem can't stall or kill the session's stream.
        """
        if self._on_permission_needed is None:
            return
        try:
            self._on_permission_needed(self._process_id, subtype)
        except Exception as exc:  # noqa: BLE001 - a notify error must never reach the pump
            logger.warning("hosted: permission-needed callback failed: %s", exc)

    def _capture_session_uuid(self, frame: dict[str, Any]) -> None:
        """Latch the first ``session_id`` seen (drives ``--resume``); never overwrite it.

        Deliberately NOT shape-checked (:func:`~clauster.models.is_session_uuid`), unlike
        the argv seam and the display gate (#1392, #1419). This is the value's *source* —
        claude's own init frame — so refusing it here would mean capturing nothing at all
        the day claude changes its id format, and a session that simply has no Resume is the
        silent failure invariant 1 exists to prevent. The argv seam instead makes that same
        day produce a named 409 the operator can read, and
        :attr:`~clauster.models.RemoteControlInstance.claude_session_uuid_usable` hides the
        Resume button rather than offering one that only 409s — the SAME behaviour a
        persisted off-shape uuid now gets, so a live-captured value and a reloaded one are
        consistent. The latch cannot strand a good id behind a bad one either: every frame
        of one session carries the same ``session_id``, so "off-shape now, well-formed
        later" is not a state that occurs.
        """
        if self.claude_session_uuid is not None:
            return
        sid = frame.get("session_id")
        if isinstance(sid, str) and sid:
            self.claude_session_uuid = sid

    def _resolve_parked(self, behavior: str = "interrupted") -> None:
        """Clear every parked control request, fanning out a resolution for each.

        Called on any terminal/error transition: the agent is gone, so a parked
        permission request can never be answered (respond_control fails closed on a
        non-running session). Clearing it and telling watchers via control_resolved
        keeps the live UI from showing a dead Allow/Deny that 409s forever, and a
        reattach from replaying it through the ring as still-actionable.
        """
        parked_ids = list(self._pending)
        self._pending.clear()
        for request_id in parked_ids:
            self._emit(
                {"type": "control_resolved", "request_id": request_id, "behavior": behavior}
            )

    def _on_exit(self, exit_code: Any) -> None:
        """Latch the terminal status, resolve parked requests, emit the exit event."""
        self.exit_code = exit_code if isinstance(exit_code, int) else None
        self.status = InstanceStatus.STOPPED if self.exit_code == 0 else InstanceStatus.CRASHED
        self.end_lost()  # the agent exited: it waits on no prompt any more (TASK-537)
        self._resolve_parked()
        self._emit({"type": "exit", "exit_code": self.exit_code})

    async def _write_stdin(self, frame: StdinFrame) -> None:
        """Serialize one NDJSON frame and write it to the agent's stdin."""
        data = (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")
        await self._client.stdin(self._process_id, data)

    async def _send_control_response(self, request_id: str, response: dict[str, Any]) -> None:
        """Write a success ``control_response`` for ``request_id`` to stdin."""
        await self._write_stdin(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": response,
                },
            }
        )

    def _emit(self, payload: HostedEvent) -> None:
        """Stamp an ``event_seq``, append to the ring, and fan out to subscribers."""
        self._event_seq += 1
        event = {"event_seq": self._event_seq, **payload}
        self._ring.append(event)
        for sub in self._subscribers:
            sub.offer(event)

    async def _teardown(self) -> None:
        """Cancel the pump task and drop the stream subscription (idempotent).

        A pump that ended with any other exception is logged here, not raised
        (TASK-460). That is a fault inside the pump's own failure path, for example
        an ``_emit`` that raises in :meth:`_fail_closed`. :meth:`_fail_closed` latched
        ERROR and sent its kill before the fault, so the session is already visibly
        failed. Raising it would instead end :meth:`stop`, :meth:`detach` and, through
        them, :meth:`HostedManager.aclose` early, which then skips the other sessions
        and the final persist. A fault that came before :meth:`_fail_closed` latched
        anything leaves a session with no pump, so it is latched ERROR here.
        """
        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except (asyncio.CancelledError, HostedTransportError):
                pass
            except Exception as exc:
                logger.exception(
                    "hosted: pump for process %s failed in its failure path",
                    self._process_id,
                )
                if self.status in (InstanceStatus.RUNNING, InstanceStatus.STARTING):
                    self.status = InstanceStatus.ERROR
                    self.error_detail = f"internal error ({type(exc).__name__})"
            self._pump_task = None
        if self._stream is not None and self._source is not None:
            self._stream.unsubscribe(self._source)
            self._source = None


class HostedManager:
    """Owns the live :class:`HostedSession` objects and their dashboard instances.

    Kept separate from :class:`~clauster.runner.SessionRunner`'s bridge registry,
    which is project-keyed and bridge-shaped (one bridge per project): hosted
    sessions are keyed by a client-chosen id and there may be several per project.
    A deliberate divergence from the design doc's "single registry" — the bridge
    registry's invariants don't fit, and keeping them apart means hosted plumbing
    touches no bridge-lifecycle code. The dashboard unions both for display.
    """

    def __init__(
        self,
        store: KeyedStore | None = None,
        *,
        on_permission_needed: Callable[[str, str], None] | None = None,
    ) -> None:
        """Create an empty manager (no sessions until :meth:`spawn`/:meth:`reattach_all`).

        ``store`` enables CL-6 restart resilience: spawn/stop persist the registry and
        :meth:`reattach_all` restores it on startup. ``None`` (the default, used in
        unit tests) keeps the manager purely in-memory — persistence calls no-op.

        ``on_permission_needed`` is the optional best-effort #432 hook, forwarded to
        every :class:`HostedSession` the manager builds (spawn, resume, reattach), so a
        parked tool-permission prompt can fire a "come look" webhook. The app wires it
        to the runner's emitter; it stays ``None`` in unit tests.
        """
        self._sessions: dict[str, HostedSession] = {}
        self._instances: dict[str, RemoteControlInstance] = {}
        self._store = store
        self._on_permission_needed = on_permission_needed
        self._last_saved: dict[str, dict] | None = None
        # Serialize persist: spawn/stop/aclose/poll can race, and an older snapshot
        # finishing last would overwrite a newer file (dropping a session / regressing
        # the cursor). The lock makes snapshot→save→_last_saved atomic per writer.
        self._persist_lock = asyncio.Lock()
        # Per-hosted_id lifecycle lock — mirrors SessionRunner._spawn_lock_for. The
        # lifecycle ops (stop/resume/forget/kill_orphan) each guard an entry-time
        # registry check, then await (kill/spawn/detach/to_thread), then mutate the
        # registry. Without serialization two concurrent resume(id) both pass the
        # running-check and both spawn → two live processes for one conversation
        # (the #715-shaped race, structurally prevented here rather than relied-upon-
        # .get()/.pop()-staying-KeyError-safe). Distinct from _persist_lock: never
        # held together, so no lock-ordering inversion.
        self._id_locks: dict[str, asyncio.Lock] = {}
        # Set by aclose(): the reconnect hooks (rebind_all, fail_unreachable) then do nothing.
        self._closing = False
        # Set once reattach_all has loaded the store. Until then _persist keeps the stored
        # rows it has not loaded, because the store's save() prunes absent rows.
        self._restored = False
        # Set when the restore pass could not read the store and went on with no rows
        # (TASK-611.5). The rows in memory then do not say which sessions exist, so
        # _persist keeps the stored rows as before a restore (TASK-624).
        self._store_unread = False
        self._unloaded: dict[str, dict] | None = None
        # Ids this process removed (forget, resume's retire) while the rows are not
        # complete (not yet restored, or restored from an unread store). The
        # unloaded-row merge never writes them back, whether or not the snapshot above
        # was read before the removal (review catch).
        self._removed: set[str] = set()
        # Serializes the restore pass (startup, or the first connect after a failed one)
        # against the reconnect hook, so the two never reattach the same rows at once.
        # Lock order: this lock, then a per-id lock, then _persist_lock.
        self._restore_lock = asyncio.Lock()
        # Rows lost to the connection, not to the daemon (TASK-526): their reattach failed
        # because the connection dropped, closed or timed out, so the agent may still run on
        # the daemon. The next connection's hook reattaches them (_retry_lost_rows).
        self._reattach_retry: dict[str, _LostRow] = {}
        # Stored prompts of rows a restart could not reattach (TASK-537). The row names them
        # in its error detail, and they stay persisted: a later reattach that finds the agent
        # still running parks them again, and every other one names them again.
        self._unrestored: dict[str, tuple[_ControlRequest, ...]] = {}
        # The shielded answer tasks of respond(), held so a cancelled caller cannot leave
        # one unreferenced while it still runs.
        self._respond_tasks: set[asyncio.Task[None]] = set()

    @property
    def restored(self) -> bool:
        """Whether :meth:`reattach_all` has loaded the persisted sessions."""
        return self._restored

    @property
    def rows_complete(self) -> bool:
        """Whether the listed rows are every stored session (TASK-611.5).

        True only after a restore pass that read the store and finished. A pass that
        could not read the store goes on with no rows, so the list can miss a stored
        session. Stream keeper retention runs only while this is True (fail closed).
        """
        return self._restored and not self._store_unread

    def list_instances(self) -> list[RemoteControlInstance]:
        """Snapshot of every hosted instance, each synced to its live session state."""
        return [self._synced(inst) for inst in self._instances.values()]

    def get_instance(self, hosted_id: str) -> RemoteControlInstance | None:
        """Return the hosted instance for ``hosted_id`` (status-synced), or None.

        ``hosted_id`` may be the registry key (``claustrum_process_id``) or the row's
        ``instance_id`` — resolved via :meth:`_key_for` (#834).
        """
        key = self._key_for(hosted_id)
        inst = self._instances.get(key) if key is not None else None
        return self._synced(inst) if inst is not None else None

    def session(self, hosted_id: str) -> HostedSession | None:
        """Return the live :class:`HostedSession` for ``hosted_id``, or None.

        Accepts the registry key or the row's ``instance_id`` (see :meth:`_key_for`, #834).
        """
        key = self._key_for(hosted_id)
        return self._sessions.get(key) if key is not None else None

    async def spawn(
        self,
        client: HostedTransport,
        *,
        project: str,
        label: str,
        cwd: str,
        claude_binary: str,
        permission_mode: PermissionMode,
        resume_uuid: str | None = None,
    ) -> RemoteControlInstance:
        """Start a hosted session and register its dashboard instance.

        ``client`` is the connected daemon client (the caller sources it from
        ``app.state.claustrum_daemon``). Propagates :class:`HostedTransportError` if the
        spawn RPC fails — the caller maps it to an HTTP error and nothing is
        registered.
        """
        instance = await self._spawn_session(
            client,
            project=project,
            label=label,
            cwd=cwd,
            claude_binary=claude_binary,
            permission_mode=permission_mode,
            resume_uuid=resume_uuid,
        )
        await self._persist()  # record the new session so a restart can reattach it
        return self._synced(instance)

    async def _spawn_session(
        self,
        client: HostedTransport,
        *,
        project: str,
        label: str,
        cwd: str,
        claude_binary: str,
        permission_mode: PermissionMode,
        resume_uuid: str | None = None,
    ) -> RemoteControlInstance:
        """Spawn + register a hosted session WITHOUT persisting (caller persists).

        Split out so :meth:`resume` can spawn the fresh process first, then retire
        the dead row and persist *once* — the first on-disk write after a resume
        contains only the resumed row, never both (no duplicate-card window on a
        crash mid-resume). A spawn failure here registers nothing.
        """
        process_id = uuid.uuid4().hex
        session = HostedSession(
            client,
            process_id,
            claude_binary,
            on_permission_needed=self._on_permission_needed,
        )
        await session.start(
            cwd=cwd, permission_mode=permission_mode, resume_uuid=resume_uuid, want_pid=True
        )
        # Registered at once, before the thread hops below (TASK-518 review catch): a
        # connection drop inside them would otherwise run its rebind_all over a registry
        # that does not hold this session yet, leaving it "running" on the dead client.
        instance = RemoteControlInstance(
            project=project,
            label=label,
            channel="hosted",
            permission_mode=permission_mode,
            claustrum_process_id=process_id,
            hosted_transport=client.kind,
            agent_pid=session.agent_pid,
            status=InstanceStatus.RUNNING,
            started_at=datetime.now(UTC),
        )
        self._sessions[process_id] = session
        self._instances[process_id] = instance
        # Measure our OWN start identity for the (CT-1-reported) pid — that's what
        # CL-8 orphan validation compares against, NOT the daemon's startTime token
        # (decision (b)). Both halves in ONE `proc_start_pair` read (#1404): sampling the
        # epoch and the ticks separately puts a suspension point between two `/proc` reads,
        # and an agent that dies in that window can have its pid recycled, leaving a pair
        # whose halves describe DIFFERENT processes — which `is_live_process` would then
        # authenticate, because it matches the ticks exactly and the epoch only coarsely.
        # `(None, None)` when there's no pid (pre-CT-1 daemon) or it's unreadable.
        # `to_thread`, matching the bridge twin at `runner._spawn`: the pair is two blocking
        # `/proc` reads (`/proc/<pid>/stat` plus `boot_time()`'s `/proc/stat`), and the
        # sibling kill paths `_resume_locked` and `kill_orphan` already offload `kill_if_match`.
        proc_start, start_ticks = (
            await asyncio.to_thread(procutil.proc_start_pair, session.agent_pid)
            if session.agent_pid
            else (None, None)
        )
        # The boot these ticks belong to (#1401), so `is_killable_hosted` can reject a later
        # boot's recycled pid on identity rather than on the wall-clock epoch NTP moves. A
        # separate hop from the pair is fine: boot_id is a system-wide per-boot value, not a
        # per-pid one, so it needs no atomic sample with this pid's ticks. Only stamped when we
        # have a pid to guard — with none there is nothing to compare a boot id against.
        boot_id = await asyncio.to_thread(procutil.proc_boot_id) if session.agent_pid else None
        instance.agent_proc_start = proc_start
        instance.agent_start_ticks = start_ticks
        instance.agent_boot_id = boot_id
        return instance

    async def send(self, hosted_id: str, text: str) -> None:
        """Route a user turn to a hosted session (404/409 mapping is the caller's)."""
        await self._require(hosted_id).send_message(text)

    async def respond(self, hosted_id: str, request_id: str, response: dict[str, Any]) -> None:
        """Answer a parked control request on a hosted session (caller maps 404/409).

        Persists afterwards, on success and on failure (TASK-537). An answered prompt
        must leave the store at once: after a hard crash the restore would otherwise park
        it again although the agent already has its answer. A failed write parks it
        again in memory, and that must reach the store too, also when a shutdown
        persisted while the write was in flight.

        The answer and its persist run shielded in a tracked task (async review): the
        answer's first chunk is on the socket before the first await, so a cancelled caller (a
        dropped request) must decide neither the outcome nor skip the save that follows
        the daemon's reply. The cancel still reaches the caller at once.
        """
        session = self._require(hosted_id)
        task = asyncio.ensure_future(self._respond_and_persist(session, request_id, response))
        self._respond_tasks.add(task)
        task.add_done_callback(self._respond_done)
        await asyncio.shield(task)

    async def _respond_and_persist(
        self, session: HostedSession, request_id: str, response: dict[str, Any]
    ) -> None:
        """Answer on ``session``, then persist whatever the answer settled to."""
        try:
            await session.respond_control(request_id, response)
        finally:
            await self._persist()

    def _respond_done(self, task: asyncio.Task[None]) -> None:
        """Forget a finished answer task; log an unexpected error a cancelled caller misses."""
        self._respond_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()  # retrieved, so a cancelled caller leaves no warning
        if exc is not None and not isinstance(exc, HostedTransportError):
            # The class name only: the message can quote the answer.
            logger.error("hosted: answering a parked prompt failed (%s)", type(exc).__name__)

    async def stop(
        self, hosted_id: str, *, connect: DaemonConnect | None
    ) -> RemoteControlInstance:
        """Stop a hosted session and return its final (status-synced) instance.

        Serialized per id (see :meth:`_lock_for`): a concurrent forget/resume on the
        same id waits rather than racing the stop's grace-window awaits.

        An ERROR session's agent may still run, and :meth:`HostedSession.stop` sends it
        no signal. So the agent is killed by id over ``connect``'s client first, or the
        Stop is refused with :class:`HostedAgentMayBeRunning` (TASK-539).
        """
        key = self._key_for(hosted_id)
        if key is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        async with self._lock_for(key):
            session = self._require(key)
            await self._end_error_row_agent(key, connect=connect, action="stop")
            await session.stop()
            # The per-id lock now bars a concurrent forget()/resume() from popping the
            # row mid-grace; the re-fetch + absent→404 mapping stays as defense-in-depth
            # (and still covers the no-session-but-row corner) rather than a 500.
            instance = self._instances.get(key)
            if instance is None:
                raise HostedSessionError(f"no such hosted session: {hosted_id}")
            # Mark the intent so a restart shows it as stopped, not "lost"/crashed. Not
            # for a session that ended in ERROR (TASK-461): its agent may still run, and
            # a stopped row skips the restart's reattach and Resume's kill of the agent.
            # An ERROR stop whose agent is known to be dead loses the flag too: after a
            # restart it then reads crashed, not stopped, which is safe.
            if session.status != InstanceStatus.ERROR:
                instance.intentional_stop = True
            await self._persist()
            return self._synced(instance)

    async def resume(
        self,
        client: HostedTransport,
        hosted_id: str,
        *,
        cwd: str,
        claude_binary: str,
    ) -> RemoteControlInstance:
        """Respawn a lost/ended hosted session from its captured ``claude_session_uuid``.

        The original daemon process is gone (stopped/crashed/error/daemon-restart), so
        this starts a *fresh* process with ``--resume <uuid>`` to reload the
        conversation — keyed by a new ``claustrum_process_id``; the dead row is retired
        once the resumed one is live. Raises :class:`HostedSessionError` if the session
        is unknown, still running, has no captured uuid to resume from, has a captured
        uuid that :func:`build_hosted_argv` refuses as malformed (#1392), or has no
        ``project`` to respawn into — the last of which is what a record that degraded on
        ``project`` leaves behind (#1381). A :class:`HostedTransportError` from the spawn
        propagates (the caller maps it).

        Serialized per id (see :meth:`_lock_for`): two concurrent resume(id) can't
        both pass the running-check and both spawn — the second blocks at the lock,
        then sees the row already retired and 404s, so exactly one process results.
        """
        key = self._key_for(hosted_id)
        if key is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        async with self._lock_for(key):
            return await self._resume_locked(client, key, cwd=cwd, claude_binary=claude_binary)

    async def _resume_locked(
        self,
        client: HostedTransport,
        hosted_id: str,
        *,
        cwd: str,
        claude_binary: str,
    ) -> RemoteControlInstance:
        """Body of :meth:`resume`, always run under the per-id lifecycle lock.

        ``hosted_id`` is the resolved registry key (``claustrum_process_id``) — the
        caller applies :meth:`_key_for` before taking the lock (#834).
        """
        old = self._instances.get(hosted_id)
        if old is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        # Sync first so the captured uuid lands on the row regardless of whether a
        # poll/get_instance happened since the init frame (don't depend on the caller).
        old = self._synced(old)
        old_session = self._sessions.get(hosted_id)
        if (
            old_session is not None and old_session.status in ("running", "starting")
        ) or old.status in (InstanceStatus.RUNNING, InstanceStatus.STARTING):
            # The row's own status too, like forget(): a row a restore pass is still
            # reattaching has no session yet, and resuming it would start a second agent.
            raise HostedSessionError(f"hosted session {hosted_id} is still running")
        resume_uuid = old.claude_session_uuid
        if not resume_uuid:
            raise HostedSessionError("no captured session uuid to resume from")
        if not old.project:
            # A record that degraded on `project` gets `project=""` (`_degraded_row`). It
            # still reattaches — that binds by claustrum_process_id — but a respawn cannot:
            # the caller resolves the spawn cwd from this name, and the row below would carry
            # an empty project forward (#1381).
            #
            # The HTTP route checks this FIRST, before it resolves the project path, because
            # otherwise an empty name 404s there as "project '' not found" — which reads as
            # "that project is gone" and sends the operator looking in the wrong place. This
            # guard is the defence-in-depth half, for a caller that is not that route.
            raise HostedSessionError(NO_PROJECT_RESUME_DETAIL)
        if old.status == InstanceStatus.ERROR:
            if _kind_of(old) != client.kind:
                # The kill below goes by process id over ``client``. Another kind of
                # transport does not know this id, so it would end nothing, and the
                # resumed agent would run beside the old one (TASK-611.4).
                name = _TRANSPORT_NAMES.get(
                    _kind_of(old), "a transport this Clauster does not know"
                )
                raise HostedAgentMayBeRunning(
                    f"cannot resume: the old agent may still be running under {name}, which "
                    "Clauster does not use now; select that transport again to end it"
                )
            await self._end_error_agent(client, hosted_id, action="resume")
            await self._kill_agent_by_pid(old)  # an agent the connected daemon lost
            self._drop_stored_prompts(hosted_id)  # also if the spawn below fails
        # Spawn the fresh process FIRST, without persisting — a spawn failure then
        # leaves the dead row untouched and retryable.
        instance = await self._spawn_session(
            client,
            project=old.project,
            label=old.label,
            cwd=cwd,
            claude_binary=claude_binary,
            permission_mode=old.permission_mode,
            resume_uuid=resume_uuid,
        )
        # Carry the uuid forward so the resumed row is itself re-resumable before its
        # first frame re-captures it.
        instance.claude_session_uuid = resume_uuid
        # Atomically retire the dead row (detach a same-runtime dead session), THEN
        # persist once — so the first on-disk write holds only the resumed row and a
        # crash mid-resume can't restore both as duplicate cards.
        if old_session is not None:
            await old_session.detach()
            self._sessions.pop(hosted_id, None)
        elif old.is_orphan and old.agent_pid is not None:
            # Orphan survivor still running on this conversation — kill it (gated on a pid +
            # start-identity match, both halves) so the resumed agent doesn't share its
            # session. Operator-initiated: this runs only inside a Resume the operator
            # asked for, never from a background reaper.
            await asyncio.to_thread(
                procutil.kill_if_match,
                old.agent_pid,
                old.agent_proc_start,
                start_ticks=old.agent_start_ticks,
                boot_id=old.agent_boot_id,
            )
        self._instances.pop(hosted_id, None)
        self._removed.add(hosted_id)  # or a persist before restore writes it back
        self._reattach_retry.pop(hosted_id, None)  # nothing left to reattach
        self._unrestored.pop(hosted_id, None)
        # Prune this id's lock too: resume retires the old hosted_id permanently (the
        # resumed agent runs under a fresh id), so the old lock would otherwise strand
        # in _id_locks. Safe under the held lock, same as forget().
        self._id_locks.pop(hosted_id, None)
        await self._persist()
        return self._synced(instance)

    @staticmethod
    async def _end_error_agent(client: HostedTransport, hosted_id: str, *, action: str) -> None:
        """End an ERROR row's agent through the daemon before Resume spawns (TASK-461).

        An ERROR row can still own a live agent: the pump's kill failed, a stop lost
        the daemon, or a reattach failed while the agent ran on. So Resume sends its
        own SIGKILL by process id over the connection it will spawn on, and waits for
        the answer. An unknown, spent or ended id signals nothing and still answers
        ``{"success": true}`` (claustrum ``docs/protocol/process-kill.md``, and
        ``Manager.Kill`` at v1.20.0; also measured against a live v1.20.0 daemon), so
        this is safe for an agent that is already gone. Stop, Kill and Forget of an
        ERROR row use it too (:meth:`_end_error_row_agent`, TASK-539); ``action`` names
        the refused operation.

        Waiting for the answer is what makes the order hold against a daemon that
        serves one connection's requests concurrently: the spawn request is not
        written until the daemon has sent the signal. The bound is SIGKILL's own: the
        old process runs no more code once the signal is delivered, and it cannot
        catch it. A kill that fails refuses the Resume (fail closed), and the row
        stays as it was, so the operator can try again.

        This reaches only an agent that the connected daemon still manages. An agent
        that outlived a daemon restart is an orphan row, which Resume ends with the
        pid-gated kill instead.
        """
        try:
            await client.kill(hosted_id, signal="KILL")
        except HostedTransportError as exc:
            raise HostedAgentMayBeRunning(
                redact_for_disk(
                    f"cannot {action}: the old agent may still be running, and the daemon "
                    f"refused or did not answer the kill ({exc})"
                )
            ) from exc

    async def _end_error_row_agent(
        self, key: str, *, connect: DaemonConnect | None, action: str
    ) -> None:
        """End an ERROR row's agent before Stop, Kill or Forget acts on it (TASK-539).

        The same kill-first path as Resume (:meth:`_end_error_agent`): an ERROR row can
        still own a live agent, and a Stop or Forget that only drops the row leaves that
        agent running with no row to see it. A row in any other state is left alone. With
        no ``connect``, or a transport it cannot reach, the action is refused with
        :class:`HostedAgentMayBeRunning` (fail closed), and the row stays as it was. The
        caller holds the row's per-id lock.

        ``connect`` is asked for the transport kind the row recorded (TASK-611.4). A
        transport of another kind is refused too: a kill by id over it would answer
        success and signal nothing, and the row would go while its agent runs on.
        """
        instance = self._instances.get(key)
        if instance is None or self._synced(instance).status != InstanceStatus.ERROR:
            return
        kind = _kind_of(instance)
        name = _TRANSPORT_NAMES.get(kind, "a transport this Clauster does not know")
        if connect is None:
            raise HostedAgentMayBeRunning(
                f"cannot {action}: the agent may still be running, and no claustrum daemon "
                "is connected to end it"
                if kind == CLAUSTRUM_KIND
                else f"cannot {action}: the agent may still be running, and {name} is not "
                "in use to end it"
            )
        try:
            client = await connect(kind)
        except (HostedTransportError, OSError) as exc:
            raise HostedAgentMayBeRunning(
                redact_for_disk(
                    f"cannot {action}: the agent may still be running, and {name} "
                    f"cannot be reached to end it ({exc})"
                )
            ) from exc
        if client.kind != kind:
            raise HostedAgentMayBeRunning(
                f"cannot {action}: the agent may still be running under {name}, and the "
                "transport in use is another one"
            )
        await self._end_error_agent(client, key, action=action)
        await self._kill_agent_by_pid(instance)
        self._drop_stored_prompts(key)

    def _drop_stored_prompts(self, key: str) -> None:
        """Forget the prompts an ended agent waited on, so no persist stores them again.

        Called right after a confirmed kill of an ERROR row's agent (TASK-537, 539): it
        waits on nothing now, and its unredacted input must not stay in the store.
        """
        session = self._sessions.get(key)
        if session is not None:
            session.end_lost()  # also for an answer write that fails after this
        self._unrestored.pop(key, None)
        self._reattach_retry.pop(key, None)  # ended: nothing left to reattach either

    @staticmethod
    async def _kill_agent_by_pid(instance: RemoteControlInstance) -> None:
        """End an ERROR row's agent by its pid too, gated on its full start identity.

        The daemon kill reaches only an agent the connected daemon manages. An agent
        that outlived a daemon restart (``-keep-children``) is unknown to the new
        daemon, whose kill then answers success and signals nothing. The pid kill is
        the same identity-gated one :meth:`kill_orphan` uses, so a reused or unrelated
        pid is never touched, and a row with no pid evidence skips it.
        """
        if instance.agent_pid is None:
            return
        await asyncio.to_thread(
            procutil.kill_if_match,
            instance.agent_pid,
            instance.agent_proc_start,
            start_ticks=instance.agent_start_ticks,
            boot_id=instance.agent_boot_id,
        )

    async def kill_orphan(
        self, hosted_id: str, *, connect: DaemonConnect | None
    ) -> RemoteControlInstance:
        """Terminate a survived-but-orphaned hosted agent and mark its row stopped (CL-8).

        For an orphan (a live agent the restarted daemon no longer manages): hard-kill
        the survivor pid+tree — gated on a pid + start-time pair (both halves) +
        hosted-cmdline match so a reused/unrelated PID is never touched — then mark the
        row stopped. Raises :class:`HostedSessionError` for an unknown id.

        A row that reads running or starting (a live session, or a restore pass is still
        reattaching it) is refused with :class:`HostedAgentMayBeRunning`: marking it
        stopped would leave its live agent behind a row that skips the next reattach and
        Resume's kill (review of PR 1848). An ERROR row's
        agent is ended through the daemon first, or the call is refused (TASK-539).

        Serialized per id (see :meth:`_lock_for`) so a concurrent resume can't spawn
        a fresh agent off this row while we're hard-killing the survivor.
        """
        key = self._key_for(hosted_id)
        if key is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        async with self._lock_for(key):
            inst = self._instances.get(key)
            if inst is None:
                raise HostedSessionError(f"no such hosted session: {hosted_id}")
            if self._synced(inst).status in (InstanceStatus.RUNNING, InstanceStatus.STARTING):
                raise HostedAgentMayBeRunning(
                    "cannot kill: the session is running, or Clauster is still reattaching "
                    "it, so its agent may be live; if the card shows running, use Stop"
                )
            await self._end_error_row_agent(key, connect=connect, action="kill")
            # The orphan kill. For an ERROR row it repeats the pid kill above, which is
            # then a no-op: the identity gate finds the process gone or ending.
            if inst.agent_pid is not None:
                await asyncio.to_thread(
                    procutil.kill_if_match,
                    inst.agent_pid,
                    inst.agent_proc_start,
                    start_ticks=inst.agent_start_ticks,
                    boot_id=inst.agent_boot_id,
                )
            inst.is_orphan = False
            inst.intentional_stop = True
            inst.status = InstanceStatus.STOPPED
            self._reattach_retry.pop(key, None)  # killed: nothing left to reattach
            self._unrestored.pop(key, None)  # and no prompt left to wait on
            # Clear any orphan/loss recovery prompt — the row is now a clean stop, not a
            # "Resume or Kill" survivor, so a stale detail would mislead the UI.
            inst.error_detail = None
            await self._persist()
            return self._synced(inst)

    async def forget(self, hosted_id: str, *, connect: DaemonConnect | None) -> None:
        """Drop a stopped hosted session's record so it leaves the Recent list (fail closed).

        Lets the operator clear an ended (stopped/crashed/error) hosted session out of
        the Recent/resumable list to start fresh. ``detach``es any lingering session
        handle (drops its client-side stream subscription — its pump already completed
        when the session reached a terminal state), removes the registry entry, then
        re-persists — ``_persist`` writes the full registry, so the dropped row is gone
        from ``hosted_state.json``.

        Fail closed: a running/starting session, or a live orphan survivor, is refused
        with :class:`HostedSessionError` — Stop it (or Kill the orphan) first. Raises
        :class:`HostedSessionError` for an unknown id. The one process forget ends is
        an ERROR row's agent, which may still run: it is killed by id over ``connect``'s
        client before the row goes, or the forget is refused with
        :class:`HostedAgentMayBeRunning` (TASK-539).

        Serialized per id (see :meth:`_lock_for`): the still-running guard and the
        registry-pop are held together, so a concurrent stop→running-transition or a
        resume can't slip between the check and the drop.
        """
        key = self._key_for(hosted_id)
        if key is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        async with self._lock_for(key):
            inst = self._instances.get(key)
            if inst is None:
                raise HostedSessionError(f"no such hosted session: {hosted_id}")
            inst = self._synced(inst)
            session = self._sessions.get(key)
            if (
                session is not None and session.status in ("running", "starting")
            ) or inst.status in (
                InstanceStatus.RUNNING,
                InstanceStatus.STARTING,
            ):
                raise HostedSessionError(
                    f"hosted session {hosted_id} is still running — Stop it first"
                )
            if inst.is_orphan:
                raise HostedSessionError(
                    f"hosted session {hosted_id} is a live orphan — Kill it first"
                )
            await self._end_error_row_agent(key, connect=connect, action="forget")
            # Detach the terminal session like resume() retires a dead row — drops the
            # client-side TransportStream subscriber deterministically instead of leaking it.
            if session is not None:
                await session.detach()
            self._sessions.pop(key, None)
            self._instances.pop(key, None)
            self._removed.add(key)  # or a persist before restore writes it back
            self._reattach_retry.pop(key, None)  # nothing left to reattach
            self._unrestored.pop(key, None)
            # Prune the per-id lock so _id_locks doesn't grow unbounded — it's keyed by
            # the fresh per-session UUID, not by a finite stable set like the runner's
            # spawn locks. Safe under the held lock: a coroutine already waiting on this
            # lock object still acquires it, finds no instance, and raises; a later
            # arrival mints a fresh lock and hits the same not-found result.
            self._id_locks.pop(key, None)
            await self._persist()

    @staticmethod
    async def _is_orphan(instance: RemoteControlInstance) -> bool:
        """Whether a not-found instance is a recoverable (killable) survivor.

        Uses the same fail-closed predicate as the guarded kill, so a row is only
        classified as an orphan when we actually have killable ``(pid, start-time pair)``
        evidence. A survivor we can't safely kill (e.g. a pre-CL-8 row with no recorded
        ``agent_proc_start``) is treated as lost, not as a recoverable orphan — otherwise
        ``kill_orphan``/resume would transition the row to a clean stop while the process
        kept running.

        Both halves of the start identity are handed over (#1404). Without
        ``agent_start_ticks`` the epoch is compared against a 0.05s bound while psutil
        re-derives it from a ``/proc/stat`` btime that NTP moves by seconds, so on a
        drifting host a survivor reads as lost — the row loses Kill and Resume, and a
        Resume off a *different* row spawns a second agent beside the one still running.

        Async, and the predicate runs in a thread: it is two blocking ``/proc`` reads per row
        (``/proc/<pid>/stat`` plus ``boot_time()``'s ``/proc/stat``), and ``reattach_all``
        calls it once per persisted row while the event loop is also serving the dashboard
        that is waiting for exactly these cards. The pid check stays inline and short-
        circuits, so a row with no pid evidence costs no thread hop at all.
        """
        if instance.agent_pid is None:
            return False
        return await asyncio.to_thread(
            procutil.is_killable_hosted,
            instance.agent_pid,
            instance.agent_proc_start,
            start_ticks=instance.agent_start_ticks,
            boot_id=instance.agent_boot_id,
        )

    async def aclose(self) -> None:
        """Detach every live hosted session at app shutdown — leave them running.

        Clauster restart resilience (CL-6): the daemon owns the agents and survives
        our restart, so we drop our local pump/subscription (``detach``) rather than
        killing them (``stop``). :meth:`reattach_all` restores them next start. A
        final persist flushes the freshest ``daemon_last_seq`` cursor for each.
        """
        # Latched first: a reconnect hook still running must not move a session onto a
        # new connection, or persist, after the sessions were detached here.
        self._closing = True
        for session in list(self._sessions.values()):
            await session.detach()
        await self._persist()

    async def reattach_all(
        self,
        client: HostedTransport,
        *,
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None = None,
    ) -> list[RemoteControlInstance]:
        """Restore persisted hosted sessions; see :meth:`_reattach_all_locked`.

        Held under the restore lock, so it never runs at the same time as the
        reconnect hook (:meth:`on_connected`), which may reattach too.
        """
        async with self._restore_lock:
            if self._restored:
                # A reconnect hook already ran the restore over a newer connection (the
                # startup connection dropped before this call took the lock). A second
                # full pass would only rebuild and probe rows the hook already handled.
                return [self._synced(inst) for inst in self._instances.values()]
            return await self._reattach_all_locked(client, history_for=history_for)

    async def on_connected(
        self,
        client: HostedTransport,
        *,
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None,
    ) -> None:
        """Move the hosted sessions onto a new daemon connection (TASK-518).

        The daemon manager's ``on_reconnect`` hook. Before the stored sessions were
        restored (the startup connect failed), this restores them over ``client``;
        afterwards it rebinds the running ones (:meth:`rebind_all`). The check runs
        under the restore lock: a hook that fires while the startup pass still runs
        waits for it and then rebinds, instead of starting a second, concurrent pass.

        A retried restore is followed by a rebind too: an earlier pass that stopped on
        a dropped connection can have attached some sessions to it, and the retried
        pass skips those (they are in ``_sessions``), so only the rebind moves them.
        Sessions the pass just attached to ``client`` are skipped by the rebind.

        Between the two, the rows an earlier connection lost are reattached again
        (:meth:`_retry_lost_rows`, TASK-526), also when the store is already restored.
        """
        async with self._restore_lock:
            if not self._restored:
                await self._reattach_all_locked(client, history_for=history_for)
            await self._retry_lost_rows(client, history_for=history_for)
        await self.rebind_all(client)

    async def _retry_lost_rows(
        self,
        client: HostedTransport,
        *,
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None,
    ) -> None:
        """Reattach the rows an earlier connection lost, over ``client`` (TASK-526).

        A row lands in the retry set when its reattach failed because of the
        connection, not because of the daemon: during a restore pass, during a
        rebind, or when the reconnect failed. Until this runs, the row is a visible
        error or orphan row (fail closed), and it stays that row until a reattach
        succeeds. A row that the operator resumed, forgot or killed since then is
        skipped. So is a row lost on ``client`` itself: a retry over the same slow
        connection would only wait out the same timeout again. The caller holds the
        restore lock.
        """
        for process_id, lost in list(self._reattach_retry.items()):
            if self._closing or not client.is_open:
                return  # the ids stay in the set for the next connection
            if lost.client is client:
                continue
            if process_id not in self._instances or process_id in self._removed:
                self._reattach_retry.pop(process_id, None)
                continue
            async with self._lock_for(process_id):
                # Checked again under the lock: a Resume, Forget or Kill of this row can
                # have run while an earlier row of this loop reattached.
                instance = self._instances.get(process_id)
                if (
                    instance is None
                    or instance.intentional_stop
                    or process_id in self._sessions
                    or process_id in self._removed
                ):
                    self._reattach_retry.pop(process_id, None)
                    continue
                if _kind_of(instance) != client.kind:
                    continue  # kept for a connection of its own kind (TASK-611.3)
                if self._reattach_retry.get(process_id) is not lost:
                    # A confirmed kill dropped the entry while this loop waited (a Resume
                    # whose spawn then failed), so its stale prompts must not come back
                    # (async review catch). Only a removal can happen here today: every
                    # writer of the retry set runs under the restore lock or in the hook
                    # chain. A replaced entry would wait for the next connection.
                    continue
                try:
                    await self._reattach_row(
                        client,
                        process_id,
                        instance,
                        history_for=history_for,
                        lost=lost,
                        # A retired row can hold the same prompts here and on ``lost``
                        # (_retire_lost keeps both); the merge removes the duplicates.
                        stored=self._unrestored.get(process_id, ()),
                    )
                except Exception:
                    # Not a daemon error (those are classified inside). A fault before the
                    # outcome keeps the row as it was, with its retry entry; one after it
                    # leaves the row as classified, still visible. The other rows go on.
                    logger.exception("hosted: retried reattach of %s failed", process_id)
                    continue
            entry = self._reattach_retry.get(process_id)
            if entry is not None and entry.client is client:
                # Lost again on this same connection (a timeout on a slow daemon): the
                # other rows would each wait out the same timeout, under the restore lock
                # and ahead of the rebind. They stay for the next connection.
                return

    def _read_store(self) -> dict[str, dict]:
        """Return the stored rows for a restore pass, or ``{}`` if the store is unreadable.

        An unreadable store degrades to no rows, as before, so startup goes on. The
        failure is remembered (:attr:`rows_complete`), because no rows from a failed
        read is not the same as a store with no rows (TASK-611.5).
        """
        if self._store is None:
            self._store_unread = False
            return {}
        try:
            records = self._store.load_strict()
        except (OSError, CorruptStateFile) as exc:
            logger.warning("hosted-state load failed, degrading to empty: %s", exc)
            self._store_unread = True
            return {}
        self._store_unread = False
        return records

    async def _reattach_all_locked(
        self,
        client: HostedTransport,
        *,
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None = None,
    ) -> list[RemoteControlInstance]:
        """Restore persisted hosted sessions on startup, reattaching the live ones.

        For each persisted record: an intentionally-stopped one is rebuilt as a
        stopped row (no reattach); otherwise we ``process.reattach`` from its saved
        ``daemon_last_seq``. Found+running → a live, pumping session; found+exited →
        finalized via the replayed exit; not-found → a CRASHED "session lost" row.
        Tolerates a daemon error per session (records it, keeps going — one bad
        reattach never blocks the rest or startup), and likewise an unreadable
        persisted record: :meth:`_instance_from_record` degrades that one row to
        defaults and logs it rather than raising through this loop (#1343). One
        cross-record repair happens here rather than in the mapper, because it needs
        the whole file: :meth:`_unique_instance_id` breaks an ``instance_id`` collision
        that would otherwise make :meth:`_key_for` resolve to the wrong session (#1381).
        Returns the restored instances.

        ``history_for`` resolves a row to its prior conversation, read from claude's
        on-disk transcript, so a reattached session's view isn't empty (#1045); the app
        supplies it, unit tests leave it ``None`` for a purely in-memory manager. It is
        blocking (it reads a file), so :meth:`_load_history` runs it off the loop and
        treats any failure as "no history" — rehydration must never fail a reattach.
        """
        records = self._read_store()
        # Seeded from the live registry rather than empty, so a second call cannot mint an id
        # that already belongs to a row this pass is not touching. Rows these records are
        # about to REPLACE are excluded, or a re-run would find every row's own id in `seen`,
        # re-mint all of them, warn a false collision each time, and persist the churn —
        # destroying exactly the cached client handles the keep-first rule protects.
        seen_instance_ids = {
            inst.instance_id for pid, inst in self._instances.items() if pid not in records
        }
        for process_id, fields in records.items():
            # A closed or lost client stops the pass: a queued hook can run after probe()
            # or ensure() replaced this connection, and reattaching over it would mark
            # every stored row lost although a newer connection could reattach it.
            if self._closing or not client.is_open:
                break
            if process_id in self._sessions:
                continue  # already attached and pumping: never rebuild it over itself
            # Per-id lock: a pass the reconnect hook runs overlaps live routes, and a
            # Resume of this row must not spawn a second agent while it reattaches.
            async with self._lock_for(process_id):
                # Checked again under the lock: `records` is read once at the start, and
                # a retried pass runs while the rows an earlier pass reached are visible.
                # A forget or resume of this row while the pass awaited an earlier
                # reattach must not bring the row back from the stale record.
                if process_id in self._removed or process_id in self._sessions:
                    continue
                await self._restore_record(
                    client,
                    process_id,
                    fields,
                    seen_instance_ids=seen_instance_ids,
                    record_keys=records.keys(),
                    history_for=history_for,
                )
        if self._closing or not client.is_open:
            # Stopped early by aclose(), which already persisted with the unreached rows
            # merged in, or by a connection that closed or dropped: the next connection's
            # hook runs the pass again. Marking the store restored now, and persisting,
            # would prune every stored row this pass never reached (TASK-518 review catch).
            return [self._synced(inst) for inst in self._instances.values()]
        self._restored = True
        await self._persist()
        return [self._synced(inst) for inst in self._instances.values()]

    async def _restore_record(
        self,
        client: HostedTransport,
        process_id: str,
        fields: dict,
        *,
        seen_instance_ids: set[str],
        record_keys: Collection[str],
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None,
    ) -> None:
        """Restore one persisted record: the loop body of :meth:`_reattach_all_locked`.

        The caller holds the record's per-id lock.
        """
        instance = self._instance_from_record(process_id, fields)
        self._unique_instance_id(instance, seen_instance_ids, record_keys)
        self._instances[process_id] = instance
        # From the row, not the raw record, for the same reason as the uuid below:
        # the mapper is the one place a persisted value is type-checked. Both agree
        # for every value today (`bool(...)` vs truthiness), so this is consistency,
        # not a fix — but the raw-record read is the pattern that produced one.
        if instance.intentional_stop:
            instance.status = InstanceStatus.STOPPED
            return
        if _kind_of(instance) != client.kind:
            # Its process id means nothing to this transport: a reattach would read as "not
            # found" and could drop a live agent's row (TASK-611.3). The row stays, visibly
            # not reattached, with its record and the prompts its agent may still wait on.
            stored = _parked_from_record(process_id, fields.get("parked_requests"))
            instance.status = InstanceStatus.ERROR
            instance.error_detail = _other_transport_detail(instance)
            if stored:
                self._unrestored[process_id] = stored
            self._name_unrestored(instance, stored)
            return
        # A row that a failed reconnect retired while the store was not yet restored has a
        # retry entry: its prompts and event numbering carry over here too (review catch).
        await self._reattach_row(
            client,
            process_id,
            instance,
            history_for=history_for,
            lost=self._reattach_retry.get(process_id),
            # The prompts the agent was waiting on when Clauster stopped (TASK-537).
            stored=_parked_from_record(process_id, fields.get("parked_requests")),
        )

    async def _reattach_row(
        self,
        client: HostedTransport,
        process_id: str,
        instance: RemoteControlInstance,
        *,
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None,
        lost: _LostRow | None,
        stored: Collection[_ControlRequest],
    ) -> None:
        """Reattach one row's agent over ``client``, or classify the row if that fails.

        Shared by the restore pass and :meth:`_retry_lost_rows` (which passes the
        row's ``lost`` entry); the caller holds the row's per-id lock. A failure caused
        by the connection puts the row in the retry set, so the next connection tries
        again (TASK-526). Any other outcome takes it out. On a successful retry the row
        drops its orphan and loss state, and the new session numbers its events after
        the retired one's.

        ``stored`` are the prompts the agent was waiting on when Clauster stopped, read
        back from the store (TASK-537). With ``lost``'s prompts they are parked again
        when the agent still runs. When the reattach cannot reach a running agent, the
        row's error detail names them (fail closed: a prompt never vanishes silently).
        They stay stored for the next reattach while the agent may still wait on them
        (an orphan, an ERROR row, a retry). An agent that is gone, or that ended
        meanwhile, waits on nothing, so its prompts are dropped after that.
        """
        requests = _merged_requests(lost.requests if lost else (), stored)
        if requests:
            # Kept stored until an outcome is known: a fault in the reattach keeps them.
            self._unrestored[process_id] = requests
        else:
            self._unrestored.pop(process_id, None)
        # reattach() never builds argv (it binds by process id), so the binary is
        # unused here — a respawn path (CL-7) re-resolves it from config.
        session = HostedSession(
            client,
            process_id,
            "",
            on_permission_needed=self._on_permission_needed,
        )
        if lost is not None:
            session.continue_from(lost.event_seq)
        # Pre-set the live session's uuid ONLY when the persisted value is a usable
        # session id, so the `_capture_session_uuid` latch stays OPEN for anything else.
        # An empty / non-string value never reached the session (the mapper nulled it),
        # and #1419 keeps an off-shape NON-empty value on the record for repair — but a
        # found-daemon row must still re-latch the real id from its replayed init frame,
        # exactly as it did before #1419, so an off-shape (or absent) value is left off
        # the session here. The record keeps the bytes regardless (`_synced` only copies
        # a truthy session uuid back), and a later respawn is refused at the argv seam:
        # `build_hosted_argv` rejects the off-shape `--resume` slot. Reading the rebuilt
        # row, never the raw `fields`, keeps this the one place a persisted value is
        # normalized (the assignment is unvalidated — no `validate_assignment`).
        if is_session_uuid(instance.claude_session_uuid):
            session.claude_session_uuid = instance.claude_session_uuid
        # A loader, not a pre-read list: reattach runs it AFTER the RPC has fixed
        # the daemon's lastSeq. Reading first would suppress frames emitted during
        # the read — see HostedSession._rehydrate.
        loader = partial(self._load_history, history_for, instance)
        try:
            # Reuse the cursor `_instance_from_record` already coerced rather than
            # re-deriving it from the raw record: a bare `int()` here raised
            # ValueError/TypeError/OverflowError on a junk persisted value, which is
            # not a HostedTransportError, so it escaped the handler below AND the lifespan's
            # (app.py) — a junk cursor failed the whole app boot. One coercion site.
            result = await session.reattach(instance.daemon_last_seq, history_loader=loader)
        except HostedTransportError as exc:
            detail = redact_for_disk(f"reattach failed: {exc}")
            logger.warning(
                "hosted: reattach of %s failed: %s", process_id, redact_for_disk(str(exc))
            )
            if client.lost or isinstance(exc, TransportUnreachable):
                # The connection dropped during the pass (a write can fail before the
                # reader sees the EOF), or the request timed out on a slow daemon that
                # still owns the agent: either way it may well still run. Probe for it,
                # so a survivor is offered as an orphan with Kill and a Resume never
                # starts a second agent beside it. The timeout is included on purpose.
                # The next connection reattaches it (TASK-526): the pass may still mark
                # the store restored, if the client looks open when the pass ends.
                await self._mark_unfound(
                    instance, lost_status=InstanceStatus.ERROR, lost_detail=detail
                )
                # The prompts ride on the retry entry, which the next connection parks.
                # Named meanwhile: a Kill, Forget or Resume before that retry drops them,
                # and a retry that works clears the note with the rest of the detail.
                self._unrestored.pop(process_id, None)
                self._reattach_retry[process_id] = _LostRow(
                    client,
                    requests,
                    lost.event_seq if lost else 0,
                    lost.retired if lost else None,
                )
                self._name_unrestored(instance, requests)
                return
            self._reattach_retry.pop(process_id, None)
            instance.status = InstanceStatus.ERROR
            instance.error_detail = detail
            self._name_unrestored(instance, requests)
            return
        self._reattach_retry.pop(process_id, None)
        if not result.get("found"):
            await self._mark_unfound(
                instance,
                lost_status=InstanceStatus.CRASHED,
                lost_detail="the daemon no longer has this session; session lost",
            )
            self._name_unrestored(instance, requests)
            if not instance.is_orphan:
                # The agent is gone and waits on nothing: named this once, then dropped,
                # so its unredacted tool input does not stay in the store.
                self._unrestored.pop(process_id, None)
            return
        self._unrestored.pop(process_id, None)
        # A clean reattach: drop the salvage's "record was unreadable" note so it does
        # not later render as this running session's ENDING reason (the WARNING logged at
        # salvage time stays the durable record). Only that note is cleared.
        if instance.error_detail == _UNREADABLE_RECORD_DETAIL:
            instance.error_detail = None
        # Registered before the re-park below, so a fault in it cannot leave a pump
        # running for a session that nothing would detach (review catch).
        self._sessions[process_id] = session
        if lost is not None:
            # A retry that worked: the row is no longer an orphan or a loss.
            instance.is_orphan = False
            instance.error_detail = None
        if session.status == InstanceStatus.RUNNING:
            # No await since reattach() started the pump, so these are parked before a
            # replayed copy of one reaches it (_handle_control_request skips that copy).
            session.repark(requests)
        if lost is not None:
            if lost.retired is not None:
                # Last, once the new session holds its prompts: an open view of the
                # retired session reconnects to this one (Greptile on PR 1854).
                lost.retired.notify_replaced()
        if self._closing:
            # aclose() ran while this reattach was in flight (a hook-run pass): the
            # pump it just started must not outlive the shutdown.
            await session.detach()

    @staticmethod
    def _name_unrestored(
        instance: RemoteControlInstance, requests: Collection[_ControlRequest]
    ) -> None:
        """Append the prompts a reattach could not restore to the row's error detail."""
        if requests:
            instance.error_detail = redact_for_disk(
                f"{instance.error_detail or 'session lost'}{_lost_prompts_note(requests)}"
            )

    async def _mark_unfound(
        self,
        instance: RemoteControlInstance,
        *,
        lost_status: InstanceStatus,
        lost_detail: str,
    ) -> None:
        """Classify a row whose process the daemon answered ``found: false`` for.

        Shared by :meth:`reattach_all` and :meth:`rebind_all`. The row must already be
        out of ``_sessions``, so :meth:`_synced` cannot overwrite what is set here. If
        -keep-children left the agent running (CL-8), its (pid, start-time pair) still
        matches a live process: it is an orphan we can recover, with Kill offered so a
        Resume never starts a second agent beside it. Otherwise it is truly lost and
        gets ``lost_status`` with ``lost_detail``.
        """
        instance.status = InstanceStatus.CRASHED
        if await self._is_orphan(instance):
            instance.is_orphan = True
            # Heal a boot-id-less live orphan (a pre-#1401 row, or one spawned before
            # the column existed): `_is_orphan` just judged it live in THIS boot on its
            # drift-immune ticks, so the current boot id is its boot. Stamp it — the
            # caller's `_persist` writes it — so the row gains the cross-boot defense across
            # the next restart instead of standing on ticks-plus-coarse-epoch forever,
            # the hosted twin of the bridge poll's self-heal (#1401). Gated on the ticks
            # so a row judged only on the drifting epoch never reaches it, and on
            # drift-prone so a non-Linux row (no boot id to read) is left alone.
            if (
                instance.agent_boot_id is None
                and instance.agent_start_ticks is not None
                and procutil.start_time_is_drift_prone()
            ):
                if healed := await asyncio.to_thread(procutil.proc_boot_id):
                    instance.agent_boot_id = healed
            # A salvaged row can be an orphan AND have lost its `project` — the
            # per-field salvage keeps the pid evidence while a model-rejected project
            # falls back to empty. Naming Resume for such a row points at a button the
            # dashboard does not render and an endpoint that answers 409 (#1381), so
            # the offer is dropped and only the action that works is named.
            #
            # Both halves of the dashboard's gate, not just `project`: it renders
            # Resume on `claude_session_uuid_usable && project`, and a row can lose
            # the uuid the same per-field way. `_as_session_uuid` now KEEPS an
            # off-shape non-empty uuid (#1419), so the mirror tests it for SHAPE with
            # the same `is_session_uuid` predicate the display gate uses — not
            # truthiness, which would name Resume for a value `build_hosted_argv`
            # would only 409 on. Testing one half named an action the other half hid.
            # Neutral about the cause (TASK-526): a daemon restart, a dropped connection
            # and a timeout all end here, and only the first one is a restart.
            instance.error_detail = (
                f"{_ORPHAN_DETAIL} — Resume to recover, or Kill"
                if instance.project and is_session_uuid(instance.claude_session_uuid)
                else f"{_ORPHAN_DETAIL} — Kill to clean up"
            )
        else:
            # A retried row can have been an orphan before; it is not one now.
            instance.is_orphan = False
            instance.status = lost_status
            instance.error_detail = lost_detail

    async def recheck_orphans(self) -> None:
        """Re-classify each orphan row whose agent exited since it was judged (TASK-556).

        An orphan row (CL-8) says its agent still runs, but nothing judged it again. An
        agent that exits on its closed pipes seconds after a reconnect left the row
        saying "still running" until the operator acted. The dashboard's hosted poll
        calls this, so each orphan's agent is probed again. Only positive evidence that
        it ended counts (:func:`procutil.hosted_agent_gone`): the change drops Kill, so
        a probe that merely cannot read the process must not make it. A row whose agent
        is gone becomes a lost row: it stays CRASHED, Kill gives way to Forget, and
        Resume stays offered where the row can be resumed.

        No lock is taken, so the poll never waits behind a Resume, Kill or reattach.
        The probe runs first. Then, with no await before the change, the row is checked
        again: still the same orphan, not in ``_sessions``, and its per-id lock not
        held. A held lock means a lifecycle op owns the row, and the next poll judges
        it again. An op still queued for the lock runs after the change and finds a
        lost row, which it handles as one.

        The prompts stored for the agent are named on the row and dropped, as a
        reattach does for an agent that is gone (TASK-537), also from a retry entry.
        The entry itself is kept, so a later connection still reattaches the row if
        the daemon has it. Persists on a change.
        """
        changed = False
        for key in [k for k, i in self._instances.items() if i.is_orphan]:
            instance = self._instances.get(key)
            if self._closing or instance is None or instance.agent_pid is None:
                continue
            if not await self._agent_gone(instance):
                continue
            lock = self._id_locks.get(key)
            if (
                self._closing
                or (lock is not None and lock.locked())
                or self._instances.get(key) is not instance
                or not instance.is_orphan
                or key in self._sessions
            ):
                continue
            logger.info("hosted: orphan %s exited; marking it lost", key)
            lost = self._reattach_retry.get(key)
            requests = _merged_requests(
                lost.requests if lost else (), self._unrestored.pop(key, ())
            )
            if lost is not None and lost.requests:
                self._reattach_retry[key] = replace(lost, requests=())
            instance.is_orphan = False
            instance.status = InstanceStatus.CRASHED
            instance.error_detail = _ORPHAN_EXITED_DETAIL
            self._name_unrestored(instance, requests)
            changed = True
        if changed:
            await self._persist()

    @staticmethod
    async def _agent_gone(instance: RemoteControlInstance) -> bool:
        """Whether an orphan row's agent has provably ended (TASK-556), off the loop."""
        if instance.agent_pid is None:
            return False
        return await asyncio.to_thread(
            procutil.hosted_agent_gone,
            instance.agent_pid,
            instance.agent_proc_start,
            start_ticks=instance.agent_start_ticks,
        )

    async def rebind_all(self, client: HostedTransport) -> None:
        """Reattach every running session over a new daemon connection (TASK-518).

        The daemon manager calls this after it replaced a connection the daemon ended.
        Each session moves in place (:meth:`HostedSession.rebind`), so open views keep
        streaming. A session that cannot move becomes a visible error row, never a
        silent "running" one (invariant 1):

        * ``found: false``: the daemon no longer has the process.
        * a failed reattach: the session already latched ERROR. If the new connection
          still works, the agent is also killed over it, as :meth:`HostedSession._fail_closed`
          does: an ERROR row is one Resume accepts and Stop treats as ended, so a live
          agent behind it would get a second agent beside it.

        Either way the session is retired from ``_sessions`` and the row classified
        like a restart's lost row (:meth:`_mark_unfound`), so an agent that still runs
        is offered as an orphan with Kill. Each session is handled under its per-id
        lock, so a concurrent stop, resume or forget of the same id waits instead of
        racing the reattach. After :meth:`aclose` this does nothing.

        A connection that drops while a session's rebind is in flight ends that session
        the same visible way, but its agent is not killed over a connection that is no
        longer open. The row goes into the retry set instead, so the next connection's
        hook reattaches it (TASK-526).
        """
        for key in list(self._sessions):
            async with self._lock_for(key):
                session = self._sessions.get(key)
                instance = self._instances.get(key)
                if (
                    self._closing
                    # Not only a lost client: a queued hook can run after probe() or
                    # ensure() already closed this connection for a newer one, and a
                    # closed client is not marked lost. Moving a session onto it would
                    # fail the session for no reason.
                    or not client.is_open
                    or session is None
                    or instance is None
                    or session.status != InstanceStatus.RUNNING
                    or session.client is client
                    # A session on another kind of transport did not lose this connection,
                    # and the new one cannot reach its agent (TASK-611.3).
                    or session.client.kind != client.kind
                ):
                    continue
                try:
                    result = await session.rebind(client)
                except Exception as exc:
                    # Any fault, not only a daemon error: one bad session must not leave
                    # the rest of the loop on the dead client (reattach_all's rule).
                    # rebind() has already latched ERROR on this session.
                    cause = (
                        str(exc) if isinstance(exc, HostedTransportError) else type(exc).__name__
                    )
                    reason = redact_for_disk(f"{_REATTACH_FAILED_PREFIX}: {cause}")
                    logger.warning(
                        "hosted: rebind of %s failed: %s",
                        key,
                        reason,
                        exc_info=not isinstance(exc, HostedTransportError),
                    )
                    killed = False
                    # Not during shutdown: the agent would otherwise survive the restart.
                    if client.is_open and not self._closing:
                        try:
                            await client.kill(key, signal="KILL")
                            killed = True
                        except HostedTransportError as kill_exc:
                            logger.warning(
                                "hosted: could not end agent %s after a failed reattach: %s",
                                key,
                                kill_exc,
                            )
                    # A kill the daemon accepted ends the agent; probing for an orphan right
                    # after it could still see the dying process and offer it as a survivor.
                    await self._retire_lost(
                        key, session, instance, reason, probe_orphan=not killed
                    )
                    # Named on the row, as every other loss path names them (TASK-537).
                    self._name_unrestored(instance, session.lost_requests)
                    if not killed and not client.is_open and not self._closing:
                        # The new connection ended under the reattach, so no kill reached
                        # the agent and it may still run: the next connection reattaches it.
                        self._reattach_retry[key] = self._lost_row(client, session)
                    continue
                if not result.get("found"):
                    logger.warning("hosted: the daemon no longer has %s after a reconnect", key)
                    await self._retire_lost(
                        key, session, instance, _RECONNECT_LOST_DETAIL, probe_orphan=True
                    )
                    # As a restart's not-found row does (TASK-537): name the prompts, and
                    # keep them stored only for an orphan, whose agent may still wait.
                    self._name_unrestored(instance, session.lost_requests)
                    if not instance.is_orphan:
                        self._unrestored.pop(key, None)
                elif self._closing:
                    # aclose() detached the sessions while this reattach was in flight; the
                    # pump rebind() just started must not outlive the shutdown.
                    await session.detach()
        if not self._closing:
            await self._persist()

    async def fail_unreachable(self, reason: str) -> None:
        """Mark every running session as an error: the daemon cannot be reached.

        The daemon manager calls this when the reconnect after a lost connection
        failed. The sessions have no stream and no way to answer a prompt, so leaving
        them "running" would be the silent failure invariant 1 forbids. No kill can
        reach their agents, so each row is classified like a restart's lost row: an
        agent that still runs is offered as an orphan with Kill. Each row also goes into
        the retry set, so a later connection reattaches it (TASK-526). After
        :meth:`aclose` this does nothing.

        Only sessions whose own connection is gone are touched. This hook runs queued
        behind earlier ones, so by the time it runs a later ``ensure()`` may have
        connected again and spawned a session on the new connection; that session is
        healthy and must not be retired (review catch).
        """
        detail = redact_for_disk(reason)
        for key in list(self._sessions):
            async with self._lock_for(key):
                session = self._sessions.get(key)
                instance = self._instances.get(key)
                if (
                    self._closing
                    or session is None
                    or instance is None
                    or session.status != InstanceStatus.RUNNING
                    or session.client.is_open
                ):
                    continue
                await session.fail_lost(detail)
                await self._retire_lost(key, session, instance, detail, probe_orphan=True)
                # No kill reached the agent. If a later connect succeeds, its hook runs
                # after this one and reattaches the row (TASK-526).
                self._reattach_retry[key] = self._lost_row(session.client, session)
                # Named meanwhile; a retry that works clears the note (TASK-537).
                self._name_unrestored(instance, session.lost_requests)
        if not self._closing:
            await self._persist()

    @staticmethod
    def _lost_row(client: HostedTransport, session: HostedSession) -> _LostRow:
        """Build the retry entry of a retired ``session`` lost on ``client`` (TASK-526)."""
        return _LostRow(client, session.lost_requests, session.event_seq, session)

    async def _retire_lost(
        self,
        key: str,
        session: HostedSession,
        instance: RemoteControlInstance,
        detail: str,
        *,
        probe_orphan: bool,
    ) -> None:
        """Retire a session that lost its daemon backing (caller holds the per-id lock).

        The session has already latched ERROR and told its viewers. Taking it out of
        ``_sessions`` lets :meth:`_mark_unfound` set the row, and makes a later Resume
        take the orphan path that kills a surviving agent first. ``probe_orphan`` is
        false only when a kill was just accepted for the agent.
        """
        logger.warning("hosted: session %s marked lost: %s", key, detail)
        # Sync BEFORE the session leaves the registry (review catch): a session uuid that
        # an init frame delivered since the last poll lives only on the session, and
        # without it the error row would lose Resume. The status set below wins.
        self._synced(instance)
        await session.detach()
        self._sessions.pop(key, None)
        if probe_orphan and session.lost_requests:
            # With no await since the pop (async review catch): a shutdown that persists
            # inside the probe below, before the caller sets the retry entry, must still
            # find the prompts the agent may wait on (TASK-537). A kill the daemon took
            # (probe_orphan false) ended the agent, so its prompts are not kept.
            self._unrestored[key] = session.lost_requests
        if probe_orphan:
            await self._mark_unfound(
                instance, lost_status=InstanceStatus.ERROR, lost_detail=detail
            )
        else:
            instance.status = InstanceStatus.ERROR
            instance.error_detail = detail

    @staticmethod
    async def _load_history(
        history_for: Callable[[RemoteControlInstance], list[dict[str, Any]]] | None,
        instance: RemoteControlInstance,
    ) -> list[dict[str, Any]] | None:
        """Read one reattaching session's prior transcript off the event loop (#1045).

        Rehydration is a convenience layered on top of reattach, so it degrades rather
        than propagates: a missing transcript, an unreadable one, or a resolver that
        raises leaves the view exactly as it was before this feature (empty, plus
        whatever the daemon replays) and is logged — never a failed reattach or a
        blocked startup. ``history_for`` reads a file, so it runs in a thread.

        The catch is deliberately broad (same posture as :meth:`_notify_permission_needed`):
        this runs inside the app lifespan, so *any* resolver fault — a decode error, a
        ``MemoryError`` on an oversized transcript, a bug in the resolver — must degrade
        to "no history" rather than abort startup and take every session down with it.
        ``CancelledError`` is a ``BaseException``, so shutdown cancellation still
        propagates and this stays cancel-safe.
        """
        if history_for is None:
            return None
        try:
            return await asyncio.to_thread(history_for, instance)
        except Exception as exc:  # noqa: BLE001 - a transcript fault must not fail startup
            logger.warning(
                "hosted: could not restore the transcript for %s: %s",
                instance.claustrum_process_id,
                exc,
            )
            return None

    async def persist(self) -> None:
        """Public debounced persist — the dashboard poll calls this to refresh cursors."""
        await self._persist()

    def _key_for(self, hosted_id: str) -> str | None:
        """Resolve a caller-supplied id to the registry key, or None if unknown (#834).

        The hosted registry keys ``_instances``/``_sessions`` by ``claustrum_process_id``
        (client-chosen at spawn), but API clients naturally reach for the row's
        ``instance_id`` (a dashed UUID) — the field the dashboard and standard bridges
        expose. Accept either: a direct key hit wins (the common path), otherwise scan
        for the row whose ``instance_id`` matches. The two id formats never collide
        (32-hex vs. dashed UUID), and the registry is small (a handful of sessions), so
        the linear fallback is cheap. Returns the ``claustrum_process_id`` to key by.
        """
        if hosted_id in self._instances:
            return hosted_id
        for pid, inst in self._instances.items():
            if inst.instance_id == hosted_id:
                return pid
        return None

    def _require(self, hosted_id: str) -> HostedSession:
        """Return the live session for ``hosted_id`` or raise ``HostedSessionError``.

        Resolves ``hosted_id`` (registry key or the row's ``instance_id``) via
        :meth:`_key_for` (#834).
        """
        key = self._key_for(hosted_id)
        session = self._sessions.get(key) if key is not None else None
        if session is None:
            raise HostedSessionError(f"no such hosted session: {hosted_id}")
        return session

    def _lock_for(self, hosted_id: str) -> asyncio.Lock:
        """Return the per-id lifecycle lock, creating it on first use.

        Synchronous (no ``await``) so the get-or-create can't itself race on the
        loop — two coroutines for the same id can never each mint a distinct lock.
        Mirrors :meth:`SessionRunner._spawn_lock_for`.
        """
        lock = self._id_locks.get(hosted_id)
        if lock is None:
            lock = self._id_locks[hosted_id] = asyncio.Lock()
        return lock

    def _synced(self, instance: RemoteControlInstance) -> RemoteControlInstance:
        """Reflect the live session's status, uuid, failure reason and cursor onto the row."""
        session = self._sessions.get(instance.claustrum_process_id or "")
        if session is not None:
            instance.status = session.status
            if session.claude_session_uuid:
                instance.claude_session_uuid = session.claude_session_uuid
            if session.error_detail:
                instance.error_detail = session.error_detail
            # The reattach cursor is the *daemon* seq, not the clauster ring seq.
            instance.daemon_last_seq = max(instance.daemon_last_seq, session.daemon_last_seq)
        return instance

    async def _persist(self) -> None:
        """Write the registry's persisted subset, but only when it actually changed.

        Best-effort: the store is non-authoritative, so a write failure (disk full,
        revoked perms) degrades to a stale reattach cursor — never a failed spawn/stop
        or a 500 on the dashboard poll. ``_last_saved`` is left unchanged on failure so
        the next persist retries.

        **Before :meth:`reattach_all` has run, stored rows are kept, not pruned.** The
        store's ``save`` deletes every row absent from what it is given, and until the
        reattach the registry holds none of the stored rows. A hosted spawn through the
        first connection after a failed startup connect, or a shutdown with claustrum
        unavailable, would otherwise delete every earlier session's record while its
        agent may still run on the daemon (TASK-518 review catch).

        The same holds after a restore pass that could not read the store
        (:attr:`rows_complete` is False, TASK-624): the registry then misses every
        stored row, so they are kept too. The stored rows are read strictly. While that
        read fails, the save is skipped with a warning, because a save without them
        would delete them. The next persist tries again.
        """
        if self._store is None:
            return
        async with self._persist_lock:
            subset = {
                pid: self._record(self._synced(i), parked=self._parked_for(pid))
                for pid, i in self._instances.items()
            }
            if not self.rows_complete:
                if self._unloaded is None:
                    # Read once (by the first read that succeeds): the rows stored before
                    # this process registered any of its own. A later forget() of a session
                    # spawned here must still prune it.
                    try:
                        stored = await asyncio.to_thread(self._store.load_strict)
                    except (OSError, CorruptStateFile) as exc:
                        logger.warning(
                            "hosted: stored sessions unreadable, save skipped to keep them: %s",
                            exc,
                        )
                        return
                    self._unloaded = {p: r for p, r in stored.items() if p not in subset}
                subset = {
                    **{
                        p: r
                        for p, r in self._unloaded.items()
                        if p not in subset and p not in self._removed
                    },
                    **subset,
                }
            if subset == self._last_saved:
                return
            try:
                await asyncio.to_thread(self._store.save, subset)
            except OSError as exc:
                logger.warning("hosted: could not persist session state: %s", exc)
                return
            self._last_saved = subset

    def _parked_for(self, process_id: str) -> tuple[_ControlRequest, ...]:
        """Return the prompts a row's agent waits on, for its persisted record (TASK-537).

        A live session's parked prompts and those a loss took from it; else those its
        retry entry carries (TASK-526); else those a restart could not restore yet. So
        a plain restart (``aclose`` persists last) finds them in the store and parks
        them again.
        """
        session = self._sessions.get(process_id)
        if session is not None:
            # With the prompts a loss resolved locally: a lost or failed session holds
            # them there while the hooks retire it (async review catch).
            return session.stored_requests
        lost = self._reattach_retry.get(process_id)
        if lost is not None:
            return lost.requests
        return self._unrestored.get(process_id, ())

    @staticmethod
    def _record(
        instance: RemoteControlInstance, *, parked: Collection[_ControlRequest]
    ) -> dict[str, Any]:
        """Project a hosted instance to its JSON-safe persisted record (Path/datetime → str)."""
        return {
            "project": instance.project,
            "label": instance.label,
            "permission_mode": instance.permission_mode,
            "claude_session_uuid": instance.claude_session_uuid,
            "daemon_last_seq": instance.daemon_last_seq,
            "hosted_log_path": str(instance.hosted_log_path) if instance.hosted_log_path else None,
            "agent_pid": instance.agent_pid,
            "agent_proc_start": instance.agent_proc_start,
            "agent_start_ticks": instance.agent_start_ticks,
            "agent_boot_id": instance.agent_boot_id,
            "started_at": instance.started_at.isoformat() if instance.started_at else None,
            "intentional_stop": instance.intentional_stop,
            "instance_id": instance.instance_id,
            "parked_requests": _parked_record(parked),
            "transport": instance.hosted_transport,
        }

    @staticmethod
    def _instance_from_record(process_id: str, fields: dict) -> RemoteControlInstance:
        """Rebuild a hosted instance row from a persisted record (inverse of _record).

        Total over the record map (#1343). :func:`_coerce_seq` made one field total;
        every *other* persisted field still reached the model unguarded, so a junk
        ``project``/``label``/``permission_mode``/``agent_pid``/… raised
        ``ValidationError`` — which is not a :class:`HostedTransportError`, so it escaped
        both :meth:`reattach_all`'s per-session handler and the lifespan's in
        ``app.py``: one corrupt record failed the whole app boot. Such a record now
        degrades to :meth:`_degraded_row` and is logged at WARNING — visibly, not
        silently, and per-record, so the other sessions still reattach.
        """
        try:
            return HostedManager._row_from_record(process_id, fields)
        except ValidationError as exc:
            # Field names + pydantic's error *codes* only. The values are what the
            # daemon and claude wrote; echoing them into the log would put session
            # metadata in a file redaction never sees.
            bad = ", ".join(
                f"{'.'.join(str(part) for part in err['loc'])}:{err['type']}"
                for err in exc.errors()
            )
            logger.warning(
                "hosted: persisted record for %s is unreadable (%s); reattaching it with "
                "default metadata rather than failing startup",
                process_id,
                bad or "unknown field",
            )
            return HostedManager._degraded_row(process_id, fields)

    @staticmethod
    def _degraded_row(process_id: str, fields: dict) -> RemoteControlInstance:
        """Rebuild the row field by field, keeping every value that checks out.

        The salvage half of the guard above, and the reason a rejected record degrades
        rather than being skipped: reattach binds by ``claustrum_process_id``, so the
        row this returns still reattaches the live daemon session. Dropping it would
        orphan a running agent — the failure hosted persistence exists to prevent.

        Per field rather than wholesale, because ``reattach_all`` ends in a
        :meth:`_persist` that rewrites the record from this row: defaulting the other
        eleven fields because one is junk would *destroy* them on the first boot after
        corruption, leaving nothing to repair by hand. Four of them are load-bearing
        beyond display — ``agent_pid``/``agent_proc_start``/``agent_start_ticks`` are the
        only evidence :meth:`_is_orphan` has, so losing them downgrades a recoverable CL-8
        survivor to "session lost" and lets ``forget`` drop clauster's last record of a
        live process, and ``claude_session_uuid`` is what drives ``--resume``. Only the
        value the model actually rejected falls back to its default.

        This function must not raise, or it reopens the very escape it exists to close
        (its caller catches ``ValidationError`` and nothing else). Every value is
        therefore type-tested against the model's own annotation — which
        ``RemoteControlInstance`` constrains no further — and the two coercions that
        can fail on a well-typed value, :func:`_as_permission_mode` (a membership test
        *hashes*) and :func:`_as_proc_start` (``float()`` overflows), swallow their own
        errors. Verified by sweeping every field against every JSON shape, not asserted.
        """
        project = fields.get("project")
        label = fields.get("label")
        mode = fields.get("permission_mode")
        session_uuid = fields.get("claude_session_uuid")
        agent_pid = fields.get("agent_pid")
        proc_start = fields.get("agent_proc_start")
        instance = RemoteControlInstance(
            project=project if isinstance(project, str) else "",
            label=label if isinstance(label, str) else f"hosted:{process_id[:8]}",
            channel="hosted",
            permission_mode=_as_permission_mode(mode),
            claustrum_process_id=process_id,
            hosted_transport=_as_transport(fields.get("transport")),
            claude_session_uuid=_as_session_uuid(session_uuid),
            daemon_last_seq=_coerce_seq(fields.get("daemon_last_seq")),
            hosted_log_path=_as_log_path(fields.get("hosted_log_path")),
            agent_pid=_as_pid(agent_pid),
            agent_proc_start=_as_proc_start(proc_start),
            agent_start_ticks=_as_start_ticks(fields.get("agent_start_ticks")),
            agent_boot_id=_as_boot_id(fields.get("agent_boot_id")),
            started_at=_as_started_at(fields.get("started_at")),
            intentional_stop=bool(fields.get("intentional_stop", False)),
            status=InstanceStatus.STARTING,
            error_detail=_UNREADABLE_RECORD_DETAIL,
        )
        return HostedManager._restore_instance_id(instance, fields)

    @staticmethod
    def _row_from_record(process_id: str, fields: dict) -> RemoteControlInstance:
        """Map a well-formed record onto the model; raises ``ValidationError`` if it isn't."""
        instance = RemoteControlInstance(
            project=fields.get("project", ""),
            label=fields.get("label", f"hosted:{process_id[:8]}"),
            channel="hosted",
            permission_mode=fields.get("permission_mode", "default"),
            claustrum_process_id=process_id,
            hosted_transport=_as_transport(fields.get("transport")),
            # Every evidence field below is coerced by the SAME helper on both paths, so
            # they cannot disagree about the same bytes and leave a degraded row without the
            # CL-8 orphan evidence (or the resume uuid) a healthy one would have kept.
            claude_session_uuid=_as_session_uuid(fields.get("claude_session_uuid")),
            daemon_last_seq=_coerce_seq(fields.get("daemon_last_seq")),
            hosted_log_path=_as_log_path(fields.get("hosted_log_path")),
            agent_pid=_as_pid(fields.get("agent_pid")),
            agent_proc_start=_as_proc_start(fields.get("agent_proc_start")),
            agent_start_ticks=_as_start_ticks(fields.get("agent_start_ticks")),
            agent_boot_id=_as_boot_id(fields.get("agent_boot_id")),
            started_at=_as_started_at(fields.get("started_at")),
            intentional_stop=bool(fields.get("intentional_stop", False)),
            status=InstanceStatus.STARTING,
        )
        return HostedManager._restore_instance_id(instance, fields)

    @staticmethod
    def _unique_instance_id(
        instance: RemoteControlInstance, seen: set[str], keys: Collection[str] = ()
    ) -> None:
        """Mint a fresh ``instance_id`` for ``instance`` if it would be ambiguous.

        :meth:`_restore_instance_id` type-checks a persisted id but cannot check
        UNIQUENESS: it sees one record at a time, and uniqueness is a property of the whole
        file. A hand-edited ``hosted_state.json`` with two records sharing an ``instance_id``
        therefore restored both, and :meth:`_key_for` resolves that id by scanning
        ``_instances`` and returning the FIRST match — so a client that cached the id could
        be handed the wrong session, and every lifecycle call keyed by it (stop, kill, resume,
        input) would land on that wrong session. Silently, since dict iteration order makes
        "first" the insertion order of a file the operator hand-edited (#1381).

        BOTH halves of the namespace :meth:`_key_for` searches are checked, not just the id
        one. That method tries the registry KEYS first, so an ``instance_id`` equal to another
        row's ``claustrum_process_id`` misroutes exactly the same way — and the two formats
        colliding is only implausible, not impossible, in a file someone edited by hand.
        ``keys`` carries the record keys, which ``reattach_all`` knows upfront. A row matching
        its OWN key is harmless (``_key_for`` returns that same row) and is left alone.

        Keep-first, mint-for-the-rest: the earlier record keeps the id a client may already
        hold. Minting rather than dropping the row matters for the same reason
        :meth:`_degraded_row` exists — reattach binds by ``claustrum_process_id``, so the row
        still reattaches its live daemon session; only the cached handle is lost, which is
        exactly what :meth:`_restore_instance_id` already warns about for an unusable id. The
        repair is durable: ``reattach_all`` ends in a :meth:`_persist` that writes the new id
        back, so the collision does not return on the next boot.

        Mutates in place and warns; the caller owns ``seen``.
        """
        own_key = instance.claustrum_process_id
        shadows_a_key = instance.instance_id in keys and instance.instance_id != own_key
        if instance.instance_id in seen or shadows_a_key:
            instance.instance_id = new_instance_id()
            # The colliding value is not echoed because it adds nothing: the process id below
            # is what identifies the row an operator has to go and fix, and the id they wrote
            # is already in front of them in the file. (It is not a redaction claim — the key
            # logged here comes from the same operator-editable store.)
            logger.warning(
                "hosted: the persisted instance_id for %s is already in use by another record "
                "or is another record's process id; minting a fresh one — a client's cached "
                "id will no longer resolve to this session",
                instance.claustrum_process_id,
            )
        seen.add(instance.instance_id)

    @staticmethod
    def _restore_instance_id(
        instance: RemoteControlInstance, fields: dict
    ) -> RemoteControlInstance:
        """Reinstate the persisted per-runtime ``instance_id`` on a rebuilt row.

        Restores it (#834/#840) so a client that cached the id before the restart still
        resolves via :meth:`HostedManager._key_for` instead of hitting the freshly-minted
        ``default_factory`` id (#841). Set after construction rather than passed to it —
        a bare ``**fields`` unpack would let heterogeneous/unknown persisted keys reach
        the model directly. An assignment is NOT validated (the model does not set
        ``validate_assignment``), so this ``str`` check is the only thing standing between
        a hand-edited record and a non-string key in the registry; the
        ``ValidationError`` guard cannot see an assignment. A dropped id is logged, since
        it costs a client its cached handle.
        """
        instance_id = fields.get("instance_id")
        if isinstance(instance_id, str) and instance_id:
            instance.instance_id = instance_id
        elif instance_id is not None:
            logger.warning(
                "hosted: persisted instance_id for %s is unusable (%s); minting a "
                "fresh one — a client's cached id will no longer resolve",
                instance.claustrum_process_id,
                "empty string" if isinstance(instance_id, str) else type(instance_id).__name__,
            )
        return instance


#: Why a hosted row whose persisted ``project`` degraded to ``""`` cannot be resumed (#1381).
#: One constant because two layers must agree on it: the HTTP route checks before resolving
#: the project path (an empty name would 404 there as "project '' not found", which reads as
#: "that project is gone"), and :meth:`HostedManager._resume_locked` checks again for any
#: caller that is not that route. Carries no persisted value — fixed text only.
NO_PROJECT_RESUME_DETAIL = (
    "cannot resume: this session's saved record was unreadable and its project is unknown — "
    "Kill it and start a new session in the right project"
)

#: The permission modes the model accepts, read off the ``Literal`` itself so a mode
#: added to the config can never silently become "unsalvageable" here.
_PERMISSION_MODES = frozenset(get_args(PermissionMode))

#: Carried on a row rebuilt by :meth:`HostedManager._degraded_row`, so the degradation
#: travels with the API row and not only in the journal warning. Deliberately says
#: nothing about the reattach outcome: the row this lands on may go on to be reattached,
#: rebuilt as an intentionally-stopped row, or CRASHED — and in the last two cases
#: ``reattach_all`` overwrites this detail with the more actionable message anyway.
#: (No template renders a *running* hosted row's ``error_detail`` today; a stopped or
#: ended row's live view does. Treat the log line as the reliable channel.)
_UNREADABLE_RECORD_DETAIL = (
    "part of this session's saved record was unreadable and was reset to defaults"
)


#: How a row's transport kind is named to the operator. A stored kind outside this map is
#: named as unknown, so no stored text reaches the row's detail.
_TRANSPORT_NAMES = {
    CLAUSTRUM_KIND: "the claustrum daemon",
    STREAM_KEEPER_KIND: "the clauster stream keeper",
}


def _kind_of(instance: RemoteControlInstance) -> str:
    """Return the transport kind a hosted row's agent runs on (none stored: claustrum)."""
    return instance.hosted_transport or CLAUSTRUM_KIND


def _other_transport_detail(instance: RemoteControlInstance) -> str:
    """Say why a row on another transport was not reattached (TASK-611.3)."""
    name = _TRANSPORT_NAMES.get(_kind_of(instance), "a transport this Clauster does not know")
    return (
        f"not reattached: this session's agent runs under {name}, which Clauster did not "
        "use for this restore; select that transport again (hosted.transport) to reattach "
        "or end it"
    )


def _as_transport(value: Any) -> str | None:
    """Return a persisted transport kind, or ``None`` (a claustrum row) for anything else."""
    if isinstance(value, str) and 0 < len(value) <= 32:
        return value
    return None


def _as_started_at(value: Any) -> datetime | None:
    """Parse a persisted ISO-8601 ``started_at``; ``None`` if absent or unparseable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _as_permission_mode(value: Any) -> PermissionMode:
    """Keep a persisted permission mode only if the config still defines it.

    Anything else becomes ``"default"`` — the restrictive direction, so a junk mode can
    never widen what the reattached session is allowed to do without asking.

    The ``isinstance`` is load-bearing, not belt-and-braces: ``x in frozenset`` *hashes*
    ``x``, so a persisted ``{}``/``[]`` would raise ``TypeError: unhashable type`` — an
    exception the caller's ``except ValidationError`` does not catch, i.e. the same
    escape to the lifespan that #1343 exists to close.
    """
    if isinstance(value, str) and value in _PERMISSION_MODES:
        # The membership test IS the validation — `_PERMISSION_MODES` is built from the
        # Literal's own members, so a hit is one of them by construction.
        return cast(PermissionMode, value)
    return "default"


def _as_proc_start(value: Any) -> float | None:
    """Coerce a persisted ``agent_proc_start`` to a float, falling back to ``None``.

    Used by BOTH mapping paths so they cannot disagree about the same bytes — the twin of
    :func:`_as_pid` for the other half of the orphan-recovery evidence pair. Stricter than
    pydantic's lax coercion on purpose: that would accept a numeric string (``"1234.5"`` →
    ``1234.5``) and ``true`` → ``1.0``, so handing the raw value to pydantic on the healthy
    path let it KEEP values the salvage path drops. ``_record`` only ever writes a float, so
    nothing legitimate is refused; a refusal is logged. And the *fallback* must not raise:
    JSON can hold an int too large for a float, and a bare ``float()`` on it raises
    ``OverflowError``, which the caller's ``except ValidationError`` does not catch — the
    escape #1343 exists to close, reopened inside its own fix. ``None`` means "unknown start
    time", which :func:`procutil.is_killable_hosted` treats as not-safely-killable: the
    fail-closed direction for orphan recovery.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        if value is not None:
            logger.warning(
                "hosted: refusing a non-numeric agent_proc_start (%s) from a persisted "
                "record; the row loses its orphan-recovery start-time evidence",
                type(value).__name__,
            )
        return None
    try:
        return float(value)
    except (OverflowError, ValueError):
        return None


def _as_session_uuid(value: Any) -> str | None:
    """Coerce a persisted ``claude_session_uuid`` to a non-empty str, else ``None``.

    Normalizes ``""`` and any non-``str`` to ``None`` (the #1380 symmetry the sibling
    :func:`_as_pid` / :func:`_as_proc_start` family shares), and otherwise KEEPS the bytes
    exactly as stored — off-shape ones included (#1419). The ``""``/non-``str`` half is
    load-bearing: an empty uuid is ``not None``, so it latched
    :meth:`HostedSession._capture_session_uuid` shut and the real id from the replayed
    init frame was discarded for the process lifetime — taking ``--resume`` with it.

    Keeping an off-shape non-empty value is the #1419 reversal of #1392's read-seam nulling.
    #1392 dropped every string that failed :func:`~clauster.models.is_session_uuid` here,
    and ``reattach_all`` ends in ``_persist``, which then wrote the ``None`` back — so a
    daemon-lost row lost the one thing an operator could have repaired by hand, with only a
    redacted log line as a trace. The shape check now lives at the two seams that act on the
    value: :func:`build_hosted_argv` still refuses an off-shape ``--resume`` slot and raises
    (the security guard is unchanged — invariant 2 holds), and
    :attr:`~clauster.models.RemoteControlInstance.claude_session_uuid_usable` hides the
    dashboard's Resume button for it. So the bytes survive on disk for repair without ever
    becoming an argv token. ``ops restore`` from a tampered backup reaches this function
    with no code execution, which is what makes the record an untrusted input — but the two
    executing/display seams are where that input is refused, not this read.
    """
    if isinstance(value, str) and value:
        if not is_session_uuid(value):
            # Kept, not dropped, but still logged: without this line the server holds no
            # trace that the record is unusable, and the dashboard chip is the only report.
            # Same shape-only description as the refusal below; no bytes reach the log.
            logger.warning(
                "hosted: keeping an unusable claude_session_uuid from a persisted record: "
                "%s; Resume stays hidden until the record is repaired",
                _refused_uuid_shape(value),
            )
        return value
    if value is not None:
        logger.warning(
            # Colon, not the `(%s)` its three siblings use: they interpolate a bare type
            # name, which reads fine parenthesised, while this helper's answer carries its
            # own punctuation and would nest a parenthesis inside one.
            "hosted: refusing a claude_session_uuid from a persisted record: %s; the row "
            "loses its resume evidence",
            _refused_uuid_shape(value),
        )
    return None


def _as_log_path(value: Any) -> Path | None:
    """Rebuild a persisted ``hosted_log_path``; ``None`` unless it is a non-empty string."""
    return Path(value) if isinstance(value, str) and value else None


def _is_plain_int(value: Any) -> TypeGuard[int]:
    """Report whether ``value`` is an ``int`` and not a ``bool`` (which subclasses ``int``)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _as_pid(value: Any) -> int | None:
    """Coerce a persisted ``agent_pid`` to an int, falling back to ``None``.

    Used by both mapping paths so they cannot disagree about the same bytes. Stricter
    than pydantic's lax coercion on purpose: that accepts ``true`` as pid **1** — init
    on every POSIX host — and ``4242.0`` as 4242. ``_record`` only ever writes an int,
    so nothing legitimate is refused; a refusal is logged. ``None`` means "no pid
    evidence", which :meth:`HostedManager._is_orphan` reads as not-recoverable: the
    fail-closed direction, since the alternative is offering Kill against a pid we cannot
    vouch for. The WARNING matters because ``_persist`` writes the ``None`` back, so the
    orphan evidence a prior release kept (lax ``"4242"`` → 4242) is dropped for good and a
    row can start reading "session lost" with nothing else to explain it.
    """
    if _is_plain_int(value):
        return value
    if value is not None:
        logger.warning(
            "hosted: refusing a non-integer agent_pid (%s) from a persisted record; the "
            "row loses its orphan-recovery pid evidence",
            type(value).__name__,
        )
    return None


def _as_start_ticks(value: Any) -> int | None:
    """Coerce a persisted ``agent_start_ticks`` to an int, falling back to ``None``.

    The fourth member of the :func:`_as_pid` / :func:`_as_proc_start` / :func:`_as_session_uuid`
    family, and used by BOTH mapping paths for the same reason they are: a value the healthy
    path kept and the salvage path dropped would leave a degraded row without the
    drift-immune half of its orphan evidence, and ``_persist`` writes that loss back.

    Stricter than pydantic's lax coercion on purpose, exactly as :func:`_as_pid` is: that
    accepts ``true`` as tick count **1** and ``770579.0`` as 770579. ``_record`` only ever
    writes an int (or ``None``), so nothing legitimate is refused.

    Range-checked as well as type-checked, which :func:`_as_pid` has no equivalent of, and
    bounded at BOTH ends exactly as its sibling :func:`clauster.runner._pointer_start_ticks`
    is. Field 22 of ``/proc/<pid>/stat`` is an unsigned count of ticks since boot, so neither
    a negative value nor one past the column's range can have come from
    :func:`procutil.proc_start_ticks`; both mean a hand-edited row or a tampered ``ops
    restore`` backup, which is the threat model that makes this an untrusted input at all.

    * **Negative** cannot authenticate a wrong process — an equality test against a live
      reading can only fail — but it fails in the #1404 direction, permanently. Dropping it
      lets the row fall back to the epoch it still has instead of a tick compare guaranteed
      to refuse every kill.
    * **Past 2**63** reaches an INTEGER column, and ``int(value)`` on it raises
      ``OverflowError`` out of ``_persist``, which catches only ``OSError`` — the same escape
      :func:`_coerce_seq` documents, where an exception here fails the whole app boot rather
      than degrading one row. The bound is the COLUMN's limit deliberately, not a guess at a
      plausible uptime: a 2**31 cap would start discarding real counts after ~248 days up at
      ``CLK_TCK=100``, dropping drift protection on exactly the long-lived hosts that have
      accumulated the most correction.

    A refusal is logged, and names WHICH rule it broke rather than only the type — a
    hand-edited ``-1`` logging "(int)" would report the one thing about it that was fine.
    ``_persist`` writes the ``None`` back, so the row silently reverts to the drifting
    epoch-only comparison #1404 exists to end, with nothing else to explain it.
    """
    if _is_plain_int(value):
        if 0 <= value < 2**63:
            return value
        logger.warning(
            "hosted: refusing an out-of-range agent_start_ticks (%d) from a persisted "
            "record; the row falls back to the drift-prone epoch-only liveness compare",
            value,
        )
        return None
    if value is not None:
        logger.warning(
            "hosted: refusing a non-integer agent_start_ticks (%s) from a persisted record; "
            "the row falls back to the drift-prone epoch-only liveness compare",
            type(value).__name__,
        )
    return None


def _as_boot_id(value: Any) -> str | None:
    """Coerce a persisted ``agent_boot_id`` to a non-empty ``str``, else ``None`` (#1401).

    The boot-id member of the :func:`_as_pid` / :func:`_as_proc_start` / :func:`_as_start_ticks`
    family, used by BOTH mapping paths for the same reason they are: a value the healthy path
    kept and the salvage path dropped would leave a degraded row without the cross-boot half of
    its orphan evidence, and ``_persist`` writes that loss back. A non-string OR empty value
    degrades to ``None`` — ticks-plus-coarse-epoch liveness, exactly as an absent boot id does —
    rather than reaching the identity compare as the wrong type or as an ``""`` that can never
    match a live boot id (which would read a live agent as lost). :func:`procutil.proc_boot_id`
    maps an empty read to ``None`` too, so the two ends of the round-trip agree.
    """
    return value if isinstance(value, str) and value else None


def _coerce_seq(value: Any) -> int:
    """Coerce a persisted ``daemon_last_seq`` to an int, falling back to ``0``.

    This keeps **this one field** of the on-disk ``hosted_state.json`` record map
    out of the mapper's fallback path. A bare ``int(...)``
    was not: a non-numeric string (``ValueError``), a dict/list (``TypeError``),
    a NaN (``ValueError``) or an ``inf`` (``OverflowError``) each aborted the
    whole reattach on restart. (The mapper's other persisted fields are covered
    separately, by :meth:`HostedManager._instance_from_record`'s ``ValidationError``
    guard — #1343. This helper is still the *only* thing that keeps a junk cursor
    from costing the rest of the row its metadata.) An uncoercible
    cursor degrades to 0 — replay from the
    start of the retained window, the fail-*visible* direction: the client sees
    frames it may already have, rather than the session silently vanishing.

    ``bool`` is rejected for the same reason :func:`_as_seq` rejects it: it
    subclasses ``int``, so a persisted ``true`` would read as seq 1 and *skip*
    frame 1 — a silent missed frame, the one direction this must not fail in.
    A negative cursor is clamped to 0 rather than passed through, so
    :meth:`HostedSession._note_replay_gap` cannot report a fabricated eviction
    range for frames that never existed.
    """
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


# Depth cap for the recursive walk in :func:`_redact_obj`. `json.loads` in `_on_line`
# parses frames nested far deeper than this walker can descend, so an unguarded
# recursion raised RecursionError inside `_pump` — which then caught only CancelledError
# and ClaustrumError. The pump task died and the hosted session went dark with no
# `lost` event: a fail-*silent*, which invariant 1 forbids. Real stream-json frames
# nest a handful of levels; this cap is orders of magnitude above that and far below
# CPython's recursion limit, so a legitimate frame can never reach it.
_REDACT_MAX_DEPTH = 100

# What a past-the-cap subtree is replaced by. A constant carrying no input bytes: the
# redactor must still return a value (the frame has to reach the browser), and dropping
# the subtree wholesale is the only way to keep invariant 4 — no unredacted leaf escapes.
_REDACT_TOO_DEEP = "<clauster: frame nesting too deep to redact>"


def _redact_obj(obj: Any, _depth: int = 0) -> Any:
    """Recursively sanitize every string leaf of a parsed JSON frame.

    Defense-in-depth over the structured stream: the same redaction the WS bridge
    log applies (ANSI strip + id/secret masking via :func:`sanitize_line`) is run
    on each string value, so a session/env identifier or obvious secret embedded
    anywhere in tool output or assistant text never reaches a browser subscriber.

    Never raises on a deeply-nested frame: a container nested past
    :data:`_REDACT_MAX_DEPTH` is replaced by :data:`_REDACT_TOO_DEEP` rather than
    recursed into. ``_depth`` is internal bookkeeping — callers pass one argument.
    """
    if isinstance(obj, str):
        return sanitize_line(obj)
    if isinstance(obj, dict | list):
        if _depth >= _REDACT_MAX_DEPTH:
            return _REDACT_TOO_DEEP
        if isinstance(obj, dict):
            return {k: _redact_obj(v, _depth + 1) for k, v in obj.items()}
        return [_redact_obj(v, _depth + 1) for v in obj]
    return obj


def _drop_delta_text(frame: dict[str, Any]) -> dict[str, Any]:
    """Empty the text of a partial-message delta frame, keeping the frame's shape (#1621).

    ``--include-partial-messages`` streams each reply as many small ``content_block_delta``
    events before the frame that holds the whole message. Redaction masks each string on its
    own, so a value split across deltas cannot be matched: a known id would reach the browser
    in pieces. So every string in the event's ``delta`` becomes ``""``, except a ``type``
    (``text_delta``, ``input_json_delta``, ...). The ``index``, the keys and every other event
    stay, so the stream stays well formed. The dashboard renders the whole message, which
    keeps its masking. A client that reads delta text gets empty deltas.
    """
    event = frame.get("event")
    if frame.get("type") != "stream_event" or not isinstance(event, dict):
        return frame
    if event.get("type") != "content_block_delta" or "delta" not in event:
        return frame
    delta = event["delta"]
    # Fail closed on an odd shape (a future or broken CLI): a delta that is not an object is
    # emptied whole, "" for a string, [] for a list, None for anything else. Never passed on.
    if isinstance(delta, dict):
        blank: Any = _blank_strings(delta)
    elif isinstance(delta, str):
        blank = ""
    elif isinstance(delta, list):
        blank = []
    else:
        blank = None
    return {**frame, "event": {**event, "delta": blank}}


def _blank_strings(obj: Any, _depth: int = 0) -> Any:
    """Return ``obj`` with every string ``""``, except a string under a ``type`` key."""
    if isinstance(obj, str):
        return ""
    if isinstance(obj, dict | list):
        if _depth >= _REDACT_MAX_DEPTH:
            return _REDACT_TOO_DEEP  # carries no input bytes, like `_redact_obj`'s cap
        if isinstance(obj, dict):
            return {
                k: v if k == "type" and isinstance(v, str) else _blank_strings(v, _depth + 1)
                for k, v in obj.items()
            }
        return [_blank_strings(v, _depth + 1) for v in obj]
    return obj
