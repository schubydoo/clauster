"""The hosted transport seam (TASK-611.1): the protocol, its claustrum implementation, and
the engine driving an agent through a transport that is not claustrum."""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import clauster.hosted as hosted
from clauster.claustrum_client import (
    AuthRejected,
    ClaustrumClient,
    ClaustrumError,
    DaemonUnreachable,
    ProcessStream,
    RpcError,
)
from clauster.hosted import HostedAgentMayBeRunning, HostedSession, HostedSessionError
from clauster.hosted_transport import (
    HostedTransport,
    HostedTransportError,
    TransportStream,
    TransportUnreachable,
    _Subscriber,
)
from clauster.models import InstanceStatus

_PID = "01TRANSPORTSEAM00000000000"
_BIN = "/usr/bin/claude"


class _MemoryStream:
    """A TransportStream that a test feeds by hand (no claustrum code involved)."""

    def __init__(self, process_id: str) -> None:
        self.process_id = process_id
        self.exit_code: int | None = None
        self.exited = asyncio.Event()
        self.last_seq = 0
        self.replay_from: int | None = None
        self._subscribers: list[_Subscriber] = []

    def subscribe(self) -> asyncio.Queue[Mapping[str, Any]]:
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.append(_Subscriber(queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Mapping[str, Any]]) -> None:
        self._subscribers = [s for s in self._subscribers if s.queue is not queue]

    def begin_replay(self, from_seq: int) -> None:
        self.replay_from = from_seq

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def line(self, text: str, *, stream: str = "stdout") -> None:
        # A byte cursor, as a log-tailing transport keeps: the line and its newline.
        self.last_seq += len(text.encode("utf-8")) + 1
        for sub in self._subscribers:
            sub.offer({"type": "line", "stream": stream, "seq": self.last_seq, "line": text})

    def exit(self, code: int) -> None:
        self.last_seq += 1  # the exit is a unit of its own (the protocol's exit rule)
        self.exit_code = code
        self.exited.set()
        for sub in self._subscribers:
            sub.offer({"type": "exit", "seq": self.last_seq, "exit_code": code})


class _MemoryTransport:
    """A HostedTransport over in-memory streams: records stdin and signals."""

    kind = "memory"

    def __init__(self, *, reattach_result: dict[str, Any] | None = None) -> None:
        self.streams: dict[str, _MemoryStream] = {}
        self.stdin_data: dict[str, bytes] = {}
        self.signals: list[tuple[str, str | None]] = []
        self.spawned: list[tuple[str, str, list[str] | None]] = []
        self.reattached: list[tuple[str, int]] = []
        self.reattach_result = reattach_result or {"found": True, "running": True}
        self._lost = asyncio.Event()

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    @property
    def is_open(self) -> bool:
        return not self._lost.is_set()

    async def wait_lost(self) -> None:
        await self._lost.wait()

    def stream(self, process_id: str) -> _MemoryStream:
        return self.streams.setdefault(process_id, _MemoryStream(process_id))

    def adopt_stream(self, stream: TransportStream) -> None:
        assert isinstance(stream, _MemoryStream)
        self.streams[stream.process_id] = stream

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
        self.stream(process_id)
        self.spawned.append((process_id, command, args))
        return {"success": True, "pid": 4242, "startTime": 1.5} if want_pid else {}

    async def stdin(self, process_id: str, data: bytes) -> dict[str, Any]:
        self.stdin_data[process_id] = self.stdin_data.get(process_id, b"") + data
        return {"success": True}

    async def kill(self, process_id: str, *, signal: str | None = None) -> dict[str, Any]:
        self.signals.append((process_id, signal))
        return {"success": True}

    async def reattach(self, process_id: str, from_seq: int = 0) -> dict[str, Any]:
        self.stream(process_id)
        self.reattached.append((process_id, from_seq))
        return self.reattach_result

    def frames(self, process_id: str = _PID) -> list[dict]:
        raw = self.stdin_data.get(process_id, b"").decode("utf-8")
        return [json.loads(line) for line in raw.splitlines() if line.strip()]


async def _until(queue: asyncio.Queue, etype: str) -> dict:
    async def _loop() -> dict:
        while True:
            event = await queue.get()
            if event.get("type") == etype:
                return event

    return await asyncio.wait_for(_loop(), timeout=1.0)


# -- the contract and its claustrum implementation ----------------------------------------


def test_hosted_imports_no_transport_implementation():
    # TASK-611.1: the engine types against the protocol only, so a second transport plugs
    # in without touching it. Positive control: the same walk finds the import in a module
    # that does have one (claustrum_daemon imports the client).
    def _claustrum_imports(source: str) -> list[str]:
        found = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                # `from . import claustrum_client` has no module, only the alias name.
                names = [node.module or "", *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            found += [n for n in names if "claustrum" in n]
        return found

    import clauster.claustrum_daemon as claustrum_daemon

    def _source(module: Any) -> str:
        return Path(module.__file__).read_text(encoding="utf-8")

    assert _claustrum_imports(_source(claustrum_daemon))
    assert _claustrum_imports("from . import procutil, claustrum_client\n")
    assert _claustrum_imports("import clauster.claustrum_client\n")
    assert _claustrum_imports(_source(hosted)) == []


def test_claustrum_client_and_stream_satisfy_the_protocols():
    client = ClaustrumClient("/nonexistent.sock", "token")
    assert isinstance(client, HostedTransport)
    assert isinstance(client.stream(_PID), TransportStream)
    assert isinstance(ProcessStream(_PID), TransportStream)
    assert isinstance(_MemoryTransport(), HostedTransport)
    assert isinstance(_MemoryStream(_PID), TransportStream)
    assert not isinstance(object(), HostedTransport)


@pytest.mark.parametrize("cls", [ClaustrumError, AuthRejected, DaemonUnreachable])
def test_claustrum_errors_are_transport_errors(cls):
    assert issubclass(cls, HostedTransportError)


def test_a_daemon_error_answer_is_a_transport_error():
    assert isinstance(RpcError(-32603, "boom"), HostedTransportError)


def test_only_an_unreachable_daemon_is_a_transport_unreachable():
    # hosted.py keeps a reattach row for retry on TransportUnreachable: the claustrum
    # dial/write/timeout failure must stay one, and a daemon's error answer must not.
    assert issubclass(DaemonUnreachable, TransportUnreachable)
    assert not issubclass(RpcError, TransportUnreachable)
    assert not issubclass(AuthRejected, TransportUnreachable)


def test_hosted_engine_errors_stay_transport_errors():
    # The routes order `except HostedSessionError` (409) before `except
    # HostedTransportError` (502), and the engine's own handlers catch both through the
    # base; the hierarchy is what keeps that mapping.
    assert issubclass(HostedSessionError, HostedTransportError)
    assert issubclass(HostedAgentMayBeRunning, HostedSessionError)


def test_claustrum_client_refuses_a_stream_from_another_transport():
    client = ClaustrumClient("/nonexistent.sock", "token")
    foreign = _MemoryStream(_PID)
    with pytest.raises(TypeError, match="_MemoryStream"):
        client.adopt_stream(foreign)
    assert client.stream(_PID) is not foreign  # nothing was registered
    own = ProcessStream("01OTHERPROCESS000000000000")
    client.adopt_stream(own)
    assert client.stream(own.process_id) is own


# -- the engine over a transport that is not claustrum ------------------------------------


async def test_session_runs_over_a_non_claustrum_transport():
    transport = _MemoryTransport()
    session = HostedSession(transport, _PID, _BIN, stop_grace=0.05)
    await session.start(cwd="/tmp/project", want_pid=True)
    assert transport.spawned[0][1] == _BIN
    assert session.agent_pid == 4242
    assert session.status == InstanceStatus.RUNNING
    view = session.subscribe()
    stream = transport.streams[_PID]

    # A data frame: redacted before the ring and the fan-out.
    stream.line(json.dumps({"type": "system", "session_id": "sess-1", "text": "ghp_" + "A" * 36}))
    event = await _until(view, "frame")
    assert "ghp_" + "A" * 36 not in json.dumps(event)
    assert session.claude_session_uuid == "sess-1"
    assert session.daemon_last_seq == stream.last_seq  # the cursor follows the transport

    # A permission prompt parks; nothing answers it until a response is given.
    stream.line(
        json.dumps(
            {
                "type": "control_request",
                "request_id": "perm-1",
                "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
            }
        )
    )
    await _until(view, "control_request")
    assert [r.request_id for r in session.pending_requests] == ["perm-1"]
    assert transport.frames() == []
    await session.respond_control("perm-1", {"behavior": "deny", "message": "no"})
    assert transport.frames()[-1]["response"]["request_id"] == "perm-1"

    await session.send_message("hello")
    assert transport.frames()[-1] == {
        "type": "user",
        "message": {"role": "user", "content": "hello"},
    }

    stream.exit(0)
    await _until(view, "exit")
    assert session.status == InstanceStatus.STOPPED
    await session.stop()
    assert transport.signals == []  # the agent had exited: stop sent no signal
    assert stream.subscriber_count == 0


async def test_stop_signals_through_the_transport():
    transport = _MemoryTransport()
    session = HostedSession(transport, _PID, _BIN, stop_grace=0.05)
    await session.start()
    await session.stop()
    assert transport.signals == [(_PID, "INT"), (_PID, "KILL")]


async def test_transport_failure_mid_pump_fails_closed():
    transport = _MemoryTransport()
    session = HostedSession(transport, _PID, _BIN, stop_grace=0.05)
    await session.start()
    view = session.subscribe()
    stream = transport.streams[_PID]
    stream.line(
        json.dumps(
            {
                "type": "control_request",
                "request_id": "perm-2",
                "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
            }
        )
    )
    await _until(view, "control_request")

    attempted: list[bytes] = []

    async def _broken(_process_id: str, data: bytes) -> dict[str, Any]:
        attempted.append(data)
        raise TransportUnreachable("keeper gone")

    transport.stdin = _broken  # type: ignore[method-assign]
    # An auto-acked handshake writes to stdin on the pump, so the failure reaches it.
    stream.line(
        json.dumps(
            {"type": "control_request", "request_id": "init", "request": {"subtype": "initialize"}}
        )
    )
    lost = await _until(view, "lost")
    assert "keeper gone" in lost["reason"]
    assert session.status == InstanceStatus.ERROR
    assert session.pending_requests == []  # resolved as interrupted, never allowed
    assert transport.frames() == []  # nothing reached the agent before the swap
    # The swap made the handshake ack fail; the parked perm-2 was never answered (no allow).
    assert attempted, "the auto-acked handshake must have tried to write"
    assert not any(b"perm-2" in data for data in attempted)
    assert (_PID, "KILL") in transport.signals
    await session.stop()


async def test_reattach_reports_a_gap_in_transport_cursor_units():
    # A byte-cursor transport whose oldest kept byte is past our cursor: the engine shows
    # the same gap marker it shows for evicted claustrum frames.
    transport = _MemoryTransport(reattach_result={"found": True, "running": True, "firstSeq": 501})
    session = HostedSession(transport, _PID, _BIN, stop_grace=0.05)
    await session.reattach(100)
    assert transport.reattached == [(_PID, 100)]
    view = session.subscribe()
    gap = await _until(view, "gap")
    assert (gap["from_seq"], gap["to_seq"]) == (100, 501)
    assert session.daemon_last_seq == 500
    await session.stop()


async def test_rebind_moves_a_session_to_a_new_transport():
    old, new = _MemoryTransport(), _MemoryTransport()
    session = HostedSession(old, _PID, _BIN, stop_grace=0.05)
    await session.start()
    stream = old.streams[_PID]
    stream.line(json.dumps({"type": "assistant", "message": {"content": []}}))
    await asyncio.wait_for(_cursor_reaches(session, stream.last_seq), timeout=1.0)
    result = await session.rebind(new)
    assert result["found"] is True
    assert session.client is new
    assert new.streams[_PID] is stream  # adopted, not replaced
    assert stream.replay_from == stream.last_seq
    assert new.reattached == [(_PID, stream.last_seq)]
    await session.stop()
    assert new.signals and not old.signals


async def test_rebind_onto_a_transport_of_another_kind_fails_closed():
    # ClaustrumClient.adopt_stream refuses a stream it did not make. Inside rebind that
    # refusal must latch the session lost, not leave it running with no pump, and must
    # leave no subscriber on the stream.
    old = _MemoryTransport()
    session = HostedSession(old, _PID, _BIN, stop_grace=0.05)
    await session.start()
    view = session.subscribe()
    stream = old.streams[_PID]
    with pytest.raises(TypeError):
        await session.rebind(ClaustrumClient("/nonexistent.sock", "token"))
    lost = await _until(view, "lost")
    assert "TypeError" in lost["reason"]
    assert session.status == InstanceStatus.ERROR
    assert session.client is old
    assert stream.subscriber_count == 0


async def _cursor_reaches(session: HostedSession, value: int) -> None:
    while session.daemon_last_seq < value:
        await asyncio.sleep(0)
