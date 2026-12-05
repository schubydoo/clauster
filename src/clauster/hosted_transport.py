"""The transport contract between the hosted-session engine and an agent's process host.

:mod:`clauster.hosted` drives a headless stream-json ``claude`` agent, but it does not
own the agent's pipes. A *transport* does: it spawns the agent, writes its stdin, sends
it signals, and delivers its stdout and stderr as a stream that survives a Clauster
restart. :class:`HostedTransport` and :class:`TransportStream` are that contract, as
``typing.Protocol`` classes (the :class:`~clauster.state.KeyedStore` idiom), so the
engine types against the seam and not against one implementation.

:class:`~clauster.claustrum_client.ClaustrumClient` is the first implementation: one
connection to the claustrum daemon, with :class:`~clauster.claustrum_client.ProcessStream`
as its stream. Frame parsing, redaction, the ring buffer and fail-closed permission
parking all stay in :mod:`clauster.hosted`, above this seam.

**The cursor.** Each stream carries a replay cursor, :attr:`TransportStream.last_seq`.
It is an opaque, monotonic ``int``: the position of the last output unit received, so
``0`` means none yet. A claustrum unit is a daemon frame (the cursor is its ``seq``). A
transport that tails a log file can use bytes (the cursor is the byte offset after the
last byte read). :meth:`HostedTransport.reattach` replays every unit *after* its
``from_seq`` and returns ``firstSeq``, the cursor value of the first unit it still
holds. ``firstSeq > from_seq + 1`` therefore means units were evicted, and the engine
shows a gap marker. For a byte transport whose oldest kept byte has the zero-based
offset ``k``, that unit's cursor value is ``k + 1``. The rules a transport must keep:

* The agent's exit is a unit of its own, with a cursor value above every output unit,
  and ``lastSeq`` includes it. A reattach of an exited agent from any ``from_seq``
  below that value delivers exactly one ``exit`` event. If the exit used no cursor
  value, a restart between the last line and the exit would replay nothing, and the
  session would never learn the exit code.
* ``firstSeq`` may be ``0`` (no gap) only when the transport discarded no output after
  ``from_seq``. Claustrum keeps this rule because it evicts on append and always keeps
  the newest frame. A transport that drops whole files must report the cursor value of
  the next unit it will write instead.
* A cursor never goes back for one ``process_id``. A reattach with ``from_seq`` above
  the newest cursor value must answer ``found: false`` or raise: a stream would drop
  every new unit as a duplicate until the cursor passed ``from_seq`` again.
* Replayed units go into the subscriber queues, which are bounded. The engine starts
  draining them only after :meth:`HostedTransport.reattach` returns, so a replay that
  is longer than a queue turns into an ``overflow`` marker. Claustrum has this limit
  today (it sends the replay before the result).

**The lost-connection signal.** :attr:`HostedTransport.lost` turns true, and
:meth:`HostedTransport.wait_lost` returns, when the transport stops carrying requests
without a close from us. The agent may still run. The engine then moves its sessions to
a new transport (:meth:`HostedTransport.adopt_stream` plus a reattach) or fails them
visibly. :attr:`HostedTransport.is_open` is the inverse test a caller makes before it
uses a transport.

**Ordering that the engine relies on.** :meth:`HostedTransport.kill` and
:meth:`HostedTransport.stdin` must put their first byte on the wire before their first
``await`` that can suspend. The engine latches a status and then calls one of them with
no ``await`` between, so a second task (a Resume, a Stop, a cancel) cannot act in
between (see ``HostedSession._fail_closed`` and ``HostedSession.respond_control``).
So the engine takes no lock around a stdin write, and three of its tasks can write at
once (the pump's handshake answer, a user message, a permission answer). A transport
that splits one write into chunks must keep the chunks of one write together, or at
least in order. Claustrum keeps them only in order today: it sends one request per
700,000-byte chunk, and the daemon serves the requests of one connection concurrently.
A FIFO transport must serialize writes per process, with the enqueue or the first write
done before its first ``await``, because writes larger than ``PIPE_BUF`` from two
writers interleave.

**Errors.** Every transport failure is a :class:`HostedTransportError`. A failure that
means the transport cannot reach the agent's host at all (dial, write or timeout) is
also a :class:`TransportUnreachable`. The engine maps these to a visible failure, never
to silence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

#: The :attr:`HostedTransport.kind` of the claustrum client. A hosted record with no kind
#: was written before kinds existed (Clauster 1.6 and older), so it is a claustrum record.
CLAUSTRUM_KIND = "claustrum"
#: The :attr:`HostedTransport.kind` of :class:`clauster.keeper_transport.KeeperTransport`.
STREAM_KEEPER_KIND = "stream-keeper"


class HostedTransportError(Exception):
    """Base class for every hosted-transport failure."""


class TransportUnreachable(HostedTransportError):
    """The transport could not reach the agent's host, or its connection dropped."""


@dataclass
class _Subscriber:
    """One watcher's bounded queue plus a never-block overflow accumulator.

    The producer must never stall on a slow viewer, so a full queue drops the event and
    counts it. The next event the queue *can* take is preceded by an overflow marker
    that carries the dropped count, so gaps are honest. The marker ``type`` is a
    parameter (``overflow_type``) because consumers tell the channels apart: a transport
    stream uses ``"overflow"`` and the hosted channel's browser fan-out uses ``"gap"``.
    """

    queue: asyncio.Queue[Mapping[str, Any]]
    dropped: int = 0
    overflow_type: str = "overflow"

    def offer(self, event: Mapping[str, Any]) -> None:
        """Enqueue ``event`` for this watcher, never blocking the caller."""
        if self.dropped:
            marker = {"type": self.overflow_type, "dropped": self.dropped}
            try:
                self.queue.put_nowait(marker)
            except asyncio.QueueFull:
                self.dropped += 1
                return
            self.dropped = 0
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1


@runtime_checkable
class TransportStream(Protocol):
    """One agent's output, demuxed into lines and fanned out to subscribers.

    A subscriber queue receives the Tier-1 events of :mod:`clauster.hosted_events`:
    ``{"type": "line", "stream": "stdout" | "stderr", "seq", "line"}`` for each complete
    output line, then one ``{"type": "exit", "seq", "exit_code"}``, whose ``seq`` is above
    that of every line. A full queue gets an
    ``{"type": "overflow", "dropped": n}`` marker before its next event. The ``seq`` of
    an event is the cursor value (see the module docstring) of the unit that completed it.
    """

    process_id: str
    exit_code: int | None
    exited: asyncio.Event
    last_seq: int

    def subscribe(self) -> asyncio.Queue[Mapping[str, Any]]:
        """Register a watcher and return its private bounded event queue."""
        ...

    def unsubscribe(self, queue: asyncio.Queue[Mapping[str, Any]]) -> None:
        """Drop a watcher's queue (called when its consumer goes away)."""
        ...

    def begin_replay(self, from_seq: int) -> None:
        """Expect a reattach replay that continues this stream after cursor ``from_seq``.

        If the replay starts above ``from_seq + 1``, units were evicted, and any partial
        line held from before the gap must be dropped rather than joined to unrelated
        bytes.
        """
        ...


@runtime_checkable
class HostedTransport(Protocol):
    """Spawn, drive and reattach one or more headless agents for the hosted engine.

    Every method that talks to the agent's host raises :class:`HostedTransportError` on
    failure. The ``dict`` results are untrusted input: the engine reads each field with
    an ``isinstance`` check.
    """

    @property
    def kind(self) -> str:
        """Name the kind of transport (:data:`CLAUSTRUM_KIND` or :data:`STREAM_KEEPER_KIND`).

        The engine stores it with each session, so a restart reattaches a session only
        over a transport of the same kind: a process id means nothing to another kind.
        """
        ...

    @property
    def lost(self) -> bool:
        """Whether the transport stopped carrying requests without a close from us."""
        ...

    @property
    def is_open(self) -> bool:
        """Whether the transport can still carry a request: open and not lost."""
        ...

    async def wait_lost(self) -> None:
        """Return once :attr:`lost` turns true."""
        ...

    def stream(self, process_id: str) -> TransportStream:
        """Return (creating it if needed) the output stream of ``process_id``."""
        ...

    def adopt_stream(self, stream: TransportStream) -> None:
        """Route ``stream``'s process output on this transport into that existing stream.

        For a reattach after a lost connection: the stream keeps its subscribers, its
        cursor and any partial line it holds, so the replay continues it without a lost
        or doubled unit. A transport may refuse a stream that another kind of transport
        made.
        """
        ...

    async def spawn(
        self,
        process_id: str,
        command: str,
        *,
        args: list[str] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        want_pid: bool = False,
    ) -> dict[str, Any]:
        """Start ``command`` as ``process_id``; its output then arrives on :meth:`stream`.

        With ``want_pid``, the result may carry ``pid`` and ``startTime``. Their absence
        is not an error.
        """
        ...

    async def stdin(self, process_id: str, data: bytes) -> dict[str, Any]:
        """Write ``data`` to the agent's stdin; the chunks of one call go in order."""
        ...

    async def kill(self, process_id: str, *, signal: str | None = None) -> dict[str, Any]:
        """Send ``signal`` (``"INT"`` or ``"KILL"``; ``None`` for the default) to the agent."""
        ...

    async def reattach(self, process_id: str, from_seq: int = 0) -> dict[str, Any]:
        """Replay the output after cursor ``from_seq`` into :meth:`stream`, then follow it.

        Returns ``{"found", "running", "firstSeq", "lastSeq"}``. ``found`` false means the
        agent is gone. ``firstSeq`` is the cursor value of the first unit still held, and
        ``lastSeq`` that of the newest unit, the exit included. The module docstring gives
        the rules for ``firstSeq: 0``, for the exit unit, and for a ``from_seq`` that is
        too new.
        """
        ...
