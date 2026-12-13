"""Tests for the hosted-channel session engine (CL-4a).

Driven against the in-process ``fake_claustrum`` daemon: the stream-json spawn
contract, stdout-frame routing (data → redact → ring → fan-out; control_request
MCP-ack vs fail-closed permission parking), session-uuid capture, user-message
send, exit handling, stop (SIGINT → SIGKILL escalation), and ring replay.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from unittest import mock

import psutil
import pytest
from pydantic import ValidationError

import clauster.hosted as hosted
from clauster import procutil
from clauster.claustrum_client import (
    ClaustrumClient,
    ClaustrumError,
    DaemonUnreachable,
    RpcError,
)
from clauster.hosted import (
    HostedManager,
    HostedSession,
    HostedSessionError,
    _redact_obj,
    build_hosted_argv,
)
from clauster.hosted_state import HostedStateStore
from clauster.models import InstanceStatus, RemoteControlInstance
from conftest import wait_until

# Runs on Windows too: the fake daemon serves a named pipe there and the hosted
# engine drives it over the same client transport (no AF_UNIX dependency in the
# engine itself — the stop() escalation sends "INT"/"KILL" as RPC strings).

_PID = "01HOSTEDSESSION0000000000"
_BIN = "/usr/bin/claude"


@pytest.fixture(autouse=True)
def _fast_stop_grace(monkeypatch):
    """Shrink the stop grace so stop()'s INT→KILL escalation runs fast in tests.

    A handful of tests call ``stop()`` purely as teardown without first emitting an
    exit frame (the fake daemon must NOT auto-emit on kill — that deadlocks ``_push``
    against the awaited kill reply). Those otherwise burn the full 2×5s grace each.
    ``HostedSession.__init__`` resolves the grace from this global at construction, so
    patching it covers both direct and ``HostedManager``-built sessions; tests that
    pre-emit their exit are unaffected (``exited`` is already set, so the wait returns
    immediately). Tests that need a real grace pass ``stop_grace=`` explicitly.
    """
    monkeypatch.setattr(hosted, "_STOP_GRACE_SECONDS", 0.05)


async def _drain(queue: asyncio.Queue, *, timeout: float = 1.0) -> dict:
    return await asyncio.wait_for(queue.get(), timeout=timeout)


async def _drain_until(queue: asyncio.Queue, etype: str, *, timeout: float = 1.0) -> dict:
    """Pull events until one of type ``etype`` arrives (skips acks/markers)."""

    async def _loop() -> dict:
        while True:
            event = await queue.get()
            if event.get("type") == etype:
                return event

    return await asyncio.wait_for(_loop(), timeout=timeout)


def _stdin_frames(fake, pid: str = _PID) -> list[dict]:
    """Parse every NDJSON line the session wrote to the process's stdin."""
    raw = fake.stdin_received.get(pid, b"")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]


@asynccontextmanager
async def _session(fake_factory, *, stop_grace: float = 0.1, **start_kwargs):
    # Small default grace: the fake's process.kill never emits a terminal exit
    # frame, so a default-grace teardown otherwise waits out the full SIGINT +
    # SIGKILL windows (~10s/test). Tests that assert on the escalation timing pass
    # their own stop_grace; functional tests only need stop() to tear down.
    fake = await fake_factory()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN, stop_grace=stop_grace)
        await session.start(**start_kwargs)
        try:
            yield fake, session
        finally:
            await session.stop()


# -- argv contract ---------------------------------------------------------


def test_build_hosted_argv_minimal_contract():
    argv = build_hosted_argv(_BIN, permission_mode="acceptEdits")
    assert argv[0] == _BIN
    # The headless stream-json flag set, and explicitly NOT a bridge.
    assert "--output-format" in argv and "stream-json" in argv
    assert "--input-format" in argv
    assert "--permission-prompt-tool" in argv and "stdio" in argv
    assert "--include-partial-messages" in argv
    assert "--replay-user-messages" in argv
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--remote-control" not in argv
    assert "--resume" not in argv


def test_build_hosted_argv_omits_permission_mode_for_inherit():
    # #1231: hosted spawns honor the sentinel too — no --permission-mode at all, and the
    # stream-json contract flags are otherwise unchanged.
    argv = build_hosted_argv(_BIN, permission_mode="inherit", resume_uuid="abc-123")
    assert "--permission-mode" not in argv
    assert "inherit" not in argv  # the sentinel never reaches the subprocess
    assert "--output-format" in argv and "stream-json" in argv
    assert argv[argv.index("--resume") + 1] == "abc-123"


def test_build_hosted_argv_with_resume():
    argv = build_hosted_argv(_BIN, permission_mode="default", resume_uuid="abc-123")
    assert argv[argv.index("--resume") + 1] == "abc-123"


@pytest.mark.parametrize(
    "bad",
    [
        "--dangerously-skip-permissions",  # the shape that matters: a whole extra FLAG
        "-p",
        "--",  # commander's end-of-options marker, not a session id
        "",
        " abc-123",
        "abc 123",  # a space is one argv token here, but never a session id
        "abc-123\n",  # `$` matches before a trailing newline; `\Z` is why this is refused
        "../../etc/passwd",
        "a/b",
        "a\\b",
        "abc\x00123",
        "a" * 65,  # past the String(64) column the value round-trips through
    ],
)
def test_build_hosted_argv_refuses_a_resume_uuid_that_is_not_session_shaped(bad):
    """#1392: `--resume [sessionId]` takes an OPTIONAL value.

    A flag-shaped token in that slot is parsed as a fresh flag rather than consumed as
    data, so a persisted string could contribute an argument to the spawn argv (invariant
    2). This seam is the last one before the daemon, so it holds for a caller that never
    went through `_as_session_uuid`. It RAISES rather than dropping the flag: dropping it
    would silently start a fresh conversation under a name the operator asked to resume.
    """
    with pytest.raises(HostedSessionError, match="unusable resume session id"):
        build_hosted_argv(_BIN, permission_mode="default", resume_uuid=bad)


@pytest.mark.parametrize(
    "good",
    [
        "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",  # RFC-4122, what claude mints today
        "01ARZ3NDEKTSV4RRFFQ69G5FAV",  # a ULID, if it ever mints one
        "s-1",
        "abc.123_x",
        "a",
        "a" * 64,  # exactly the column width, inclusive
    ],
)
def test_build_hosted_argv_keeps_a_session_shaped_resume_uuid(good):
    """The guard is a SHAPE, not claude's current id format — see `_SESSION_UUID_SHAPE_RE`.

    Positive control for the test above: without these, a guard that refused *everything*
    would pass the refusal cases and silently take `--resume` away from every session.
    """
    argv = build_hosted_argv(_BIN, permission_mode="default", resume_uuid=good)
    assert argv[argv.index("--resume") + 1] == good


@pytest.mark.parametrize("bad", [7, True, {"a": 1}, ["x"], 1.5])
def test_build_hosted_argv_refuses_a_non_string_resume_uuid_without_a_type_error(bad):
    # The seam exists for a caller that bypassed `_as_session_uuid`, so it must not assume
    # a str. Slicing one of these to name it in the message would raise TypeError -- not a
    # `ClaustrumError`, so it would escape the resume route's handlers as a 500 instead of
    # the 409 every other refusal gets. The #1343 escape shape, in miniature.
    with pytest.raises(HostedSessionError) as excinfo:
        build_hosted_argv(_BIN, permission_mode="default", resume_uuid=bad)
    assert type(bad).__name__ in str(excinfo.value)


@pytest.mark.parametrize(
    "bad",
    [
        "--dangerously-skip-permissions",
        "-ghp_" + "a" * 36,  # a secret-shaped value: not even a masked form may appear
        "-sensitive-conversation-id-nobody-should-read",  # leading dash: fails the shape
        "-" + "x" * 5000,
        "-" + "\U000e0001" * 5000,  # non-printables, which a repr would expand not hide
    ],
    ids=["flag", "secret-shaped", "readable", "long", "non-printable"],
)
def test_build_hosted_argv_never_reproduces_the_refused_value(bad):
    """The 409 `detail` this message becomes is rendered in the browser (invariant 4).

    A session id is exactly the class `redact.py` masks, and the day this refusal fires on
    a REAL id is the day claude changed its format -- so a sanitized or truncated copy is
    not a redaction, it is a leak with fewer characters. `_refused_uuid_shape` describes
    the shape and the length; nothing else about the value survives into either sink.
    """
    with pytest.raises(HostedSessionError) as excinfo:
        build_hosted_argv(_BIN, permission_mode="default", resume_uuid=bad)
    message = str(excinfo.value)
    assert f"malformed, {len(bad)} chars" in message
    # No substring of the value, in any form: not verbatim, not a prefix, not a repr.
    assert bad not in message
    for width in (4, 8, 16):
        assert bad[:width] not in message
        assert repr(bad)[1 : 1 + width] not in message  # nor the repr-escaped form
    # ...and the message is bounded by construction, since only a length is interpolated.
    assert len(message) < 120


# -- spawn -----------------------------------------------------------------


async def test_start_spawns_stream_json_contract(fake_claustrum):
    async with _session(fake_claustrum, permission_mode="plan") as (fake, session):
        assert session.status == "running"
        assert session.process_id == _PID
        assert len(fake.spawned) == 1
        spawned = fake.spawned[0]
        assert spawned["id"] == _PID
        assert spawned["command"] == _BIN
        assert "--output-format" in spawned["args"]
        assert spawned["args"][spawned["args"].index("--permission-mode") + 1] == "plan"


async def test_start_twice_is_rejected(fake_claustrum):
    async with _session(fake_claustrum) as (_fake, session):
        with pytest.raises(HostedSessionError):
            await session.start()


async def test_start_drops_stream_subscription_when_spawn_fails(fake_claustrum, monkeypatch):
    # If the spawn RPC fails after we've already subscribed to the stream, start() must drop the
    # subscription so it doesn't leak an undrained subscriber on the ProcessStream — the cleanup
    # reattach() already does on a not-found process.
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        captured: list = []
        orig_stream = client.stream

        def _capture(pid):
            stream = orig_stream(pid)
            captured.append(stream)
            return stream

        async def _boom(*args, **kwargs):
            raise ClaustrumError("spawn failed")

        monkeypatch.setattr(client, "stream", _capture)
        monkeypatch.setattr(client, "spawn", _boom)
        with pytest.raises(ClaustrumError):
            await session.start()
        assert captured and not captured[0]._subscribers  # no leaked subscriber
        assert session._stream is None and session._source is None


async def test_reattach_drops_stream_subscription_when_rpc_fails(fake_claustrum, monkeypatch):
    # Same leak guard as start(): if the reattach RPC fails after we've subscribed, reattach() must
    # drop the subscription — reattach_all() discards the session on error, so nothing else would.
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        captured: list = []
        orig_stream = client.stream

        def _capture(pid):
            stream = orig_stream(pid)
            captured.append(stream)
            return stream

        async def _boom(*args, **kwargs):
            raise ClaustrumError("reattach failed")

        monkeypatch.setattr(client, "stream", _capture)
        monkeypatch.setattr(client, "reattach", _boom)
        with pytest.raises(ClaustrumError):
            await session.reattach()
        assert captured and not captured[0]._subscribers  # no leaked subscriber
        assert session._stream is None and session._source is None
        session._drop_subscription()  # idempotent: a second release is a no-op
        assert session._stream is None and session._source is None


async def test_pump_drops_stream_subscription_on_exit(fake_claustrum):
    # When the pump exits on its own (here: a natural agent exit), its `finally` drops the stream
    # subscription immediately rather than leaving it until a later stop()/detach().
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.start()
        stream = session._stream
        assert len(stream._subscribers) == 1  # the pump's own source
        await fake.emit_exit(_PID, 3)
        await wait_until(lambda: session.status == "crashed")
        await wait_until(lambda: not stream._subscribers)  # the finally dropped the subscription
        await session.stop()  # idempotent: no double-unsubscribe


async def test_want_pid_populates_agent_pid(fake_claustrum):
    fake = await fake_claustrum(support_want_pid=True)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.start(want_pid=True)
        assert session.agent_pid == 4242
        assert session.agent_proc_start == 1717000000.0
        await session.stop()


# -- data-frame routing + redaction ---------------------------------------


async def test_data_frame_redacted_and_session_uuid_captured(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        uuid = "11111111-2222-4333-8444-555555555555"
        frame = {
            "type": "system",
            "subtype": "init",
            "session_id": uuid,
            "text": "token ghp_ABCDEFGHIJKLMNOPQRST here",
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        event = await _drain_until(queue, "frame")
        # Raw uuid captured before redaction; delivered copy is masked.
        assert session.claude_session_uuid == uuid
        assert event["frame"]["session_id"] == "<redacted>"
        assert "ghp_ABCDEFGHIJKLMNOPQRST" not in json.dumps(event["frame"])
        assert "<redacted>" in event["frame"]["text"]


async def test_non_json_stdout_forwarded_as_text(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        await fake.emit(_PID, "stdout", b"not json at all\n")
        event = await _drain_until(queue, "text")
        assert "not json" in event["text"]


async def test_non_dict_json_forwarded_as_text(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        await fake.emit(_PID, "stdout", b"[1, 2, 3]\n")  # valid JSON, not an object
        event = await _drain_until(queue, "text")
        assert "[1, 2, 3]" in event["text"]


async def test_deeply_nested_stdout_line_does_not_kill_the_pump(fake_claustrum):
    """A frame too deep for ``json.loads`` degrades to text; the pump keeps running.

    ``json.loads`` raises RecursionError — not a ValueError — on a deeply-nested line on
    every supported interpreter, so without ``_on_line``'s arm it would escape into
    ``_pump``, whose catch-all would then end the whole session as ERROR for one hostile
    line. The scanner's ceiling is version-dependent (~994 on the 3.11 floor), so a
    ~40 KB line reaches it everywhere. The message changed to "Stack overflow" on 3.14+,
    but the type is RecursionError throughout.
    """
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        deep = ("[" * 20_000 + "]" * 20_000).encode()
        await fake.emit(_PID, "stdout", deep + b"\n")
        assert (await _drain_until(queue, "text"))["text"].startswith("[[[")
        # The pump survived: a normal frame after the hostile one still arrives.
        await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": 1}) + "\n").encode())
        assert (await _drain_until(queue, "frame"))["frame"]["n"] == 1


async def test_session_uuid_not_overwritten(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        first = "11111111-2222-4333-8444-555555555555"
        second = "99999999-8888-4777-8666-555555555555"
        await fake.emit(
            _PID, "stdout", (json.dumps({"type": "system", "session_id": first}) + "\n").encode()
        )
        await _drain_until(queue, "frame")
        await fake.emit(
            _PID, "stdout", (json.dumps({"type": "user", "session_id": second}) + "\n").encode()
        )
        await _drain_until(queue, "frame")
        assert session.claude_session_uuid == first


async def test_stderr_emitted_and_redacted(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        await fake.emit(_PID, "stderr", b"warn env_01ABCDEFGHIJKLMNOPQRSTUV\n")
        event = await _drain_until(queue, "stderr")
        assert "env_<redacted>" in event["text"]


async def test_redacts_secret_nested_in_list(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {"type": "assistant", "items": ["leak env_01ABCDEFGHIJKLMNOPQRSTUV"]}
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        event = await _drain_until(queue, "frame")
        assert event["frame"]["items"] == ["leak env_<redacted>"]


async def test_blank_stdout_line_is_ignored(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        await fake.emit(_PID, "stdout", b"   \n")  # whitespace-only → skipped
        await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": 1}) + "\n").encode())
        event = await _drain_until(queue, "frame")
        assert event["frame"]["n"] == 1


async def test_control_request_without_id_is_ignored(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        frame = {"type": "control_request", "request": {"subtype": "initialize"}}  # no request_id
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await asyncio.sleep(0.05)
        assert session.pending_requests == []
        assert _stdin_frames(fake) == []  # not acked, not parked


async def test_unsubscribe_stops_delivery(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        session.unsubscribe(queue)
        await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": 1}) + "\n").encode())
        await asyncio.sleep(0.05)
        assert queue.empty()


async def test_stop_before_start_is_safe(fake_claustrum):
    # A session that never started (status "starting", no stream) must stop cleanly.
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.stop()
        assert "INT" in [k.get("signal") for k in fake.killed]


# -- control plane ---------------------------------------------------------


async def test_initialize_control_request_auto_acked(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "init-1",
            "type": "control_request",
            "request": {"subtype": "initialize"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        # Auto-acked: a control_response success lands on stdin and nothing parks.
        await wait_until(
            lambda: any(
                f.get("type") == "control_response"
                and f["response"]["subtype"] == "success"
                and f["response"]["request_id"] == "init-1"
                for f in _stdin_frames(fake)
            )
        )
        frames = _stdin_frames(fake)
        assert any(
            f.get("type") == "control_response"
            and f["response"]["subtype"] == "success"
            and f["response"]["request_id"] == "init-1"
            for f in frames
        )
        assert session.pending_requests == []


async def test_permission_request_is_parked_not_auto_answered(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo hi"},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        event = await _drain_until(queue, "control_request")
        assert event["request_id"] == "perm-1"
        # Fail-closed: nothing written to stdin, request is parked.
        assert _stdin_frames(fake) == []
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]

        await session.respond_control("perm-1", {"behavior": "allow"})
        await wait_until(
            lambda: [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        )
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert responses and responses[0]["response"]["request_id"] == "perm-1"
        # The CLI requires updatedInput on every allow — defaulted from the parked
        # request's original input ("allow unchanged").
        assert responses[0]["response"]["response"] == {
            "behavior": "allow",
            "updatedInput": {"command": "echo hi"},
        }
        assert session.pending_requests == []
        # A control_resolved event fans out so reconnects see the request is answered.
        resolved = await _drain_until(queue, "control_resolved")
        assert resolved["request_id"] == "perm-1" and resolved["behavior"] == "allow"


# -- permission-needed callback (#432 webhook hook) ------------------------


@asynccontextmanager
async def _session_with_perm_cb(fake_factory, calls, *, stop_grace: float = 0.1):
    """Like ``_session`` but wires an ``on_permission_needed`` callback recording calls."""
    fake = await fake_factory()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(
            client,
            _PID,
            _BIN,
            stop_grace=stop_grace,
            on_permission_needed=lambda pid, subtype: calls.append((pid, subtype)),
        )
        await session.start()
        try:
            yield fake, session
        finally:
            await session.stop()


async def test_parked_permission_fires_on_permission_needed_callback(fake_claustrum):
    calls: list[tuple[str, str]] = []
    async with _session_with_perm_cb(fake_claustrum, calls) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-cb-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")
        # The callback fired once with (process_id, subtype) — never the prompt body.
        assert calls == [(_PID, "can_use_tool")]


async def test_auto_acked_request_does_not_fire_callback(fake_claustrum):
    # An MCP-handshake `initialize` is auto-acked (not parked), so no "come look" signal.
    calls: list[tuple[str, str]] = []
    async with _session_with_perm_cb(fake_claustrum, calls) as (fake, _session):
        frame = {
            "request_id": "init-cb",
            "type": "control_request",
            "request": {"subtype": "initialize"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await wait_until(
            lambda: any(
                f.get("type") == "control_response" and f["response"]["request_id"] == "init-cb"
                for f in _stdin_frames(fake)
            )
        )
        assert calls == []


async def test_permission_callback_error_is_swallowed(fake_claustrum):
    # A throwing callback must never reach the stream pump (fail-open).
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:

        def _boom(_pid, _subtype):
            raise RuntimeError("notify boom")

        session = HostedSession(client, _PID, _BIN, stop_grace=0.1, on_permission_needed=_boom)
        await session.start()
        try:
            queue = session.subscribe()
            frame = {
                "request_id": "perm-boom",
                "type": "control_request",
                "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
            }
            await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
            # The request still parks and fans out despite the callback raising.
            event = await _drain_until(queue, "control_request")
            assert event["request_id"] == "perm-boom"
            assert [r.request_id for r in session.pending_requests] == ["perm-boom"]
        finally:
            await session.stop()


@pytest.mark.parametrize(
    "request_payload",
    [
        {"subtype": "can_use_tool", "tool_name": "Bash"},  # no input at all
        {"subtype": "can_use_tool", "tool_name": "Bash", "input": "bogus"},  # non-dict
    ],
    ids=["missing-input", "non-dict-input"],
)
async def test_allow_without_parked_input_sends_empty_record(fake_claustrum, request_payload):
    # The schema wants a record; a parked request with no (or non-dict) input still
    # needs updatedInput on allow — default to {} rather than omit it.
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": request_payload,
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")
        await session.respond_control("perm-1", {"behavior": "allow"})
        await wait_until(
            lambda: [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        )
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert responses[0]["response"]["response"] == {"behavior": "allow", "updatedInput": {}}


async def test_failed_response_write_leaves_request_parked(fake_claustrum, monkeypatch):
    # The stdin write fails while the session is still running: the error must
    # surface AND the request must stay parked so the operator can retry —
    # never consumed with the agent left waiting unanswered.
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo hi"},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")

        async def _boom(request_id, response):
            raise ClaustrumError("stdin write failed")

        monkeypatch.setattr(session, "_send_control_response", _boom)
        with pytest.raises(ClaustrumError):
            await session.respond_control("perm-1", {"behavior": "allow"})
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]

        # Retry once the transport recovers: the same request answers cleanly.
        monkeypatch.undo()
        await session.respond_control("perm-1", {"behavior": "allow"})
        await wait_until(lambda: not session.pending_requests)
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert responses and responses[-1]["response"]["request_id"] == "perm-1"


async def test_concurrent_responders_answer_a_request_once(fake_claustrum, monkeypatch):
    # Two responders race to answer the same parked request. The claim is atomic
    # (pop before the await), so exactly one control_response is written and the
    # loser fails the existence check instead of writing a duplicate frame.
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo hi"},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")

        original = session._send_control_response

        async def _slow(request_id, response):
            # Yield so both coroutines are in flight across the write boundary.
            await asyncio.sleep(0.01)
            await original(request_id, response)

        monkeypatch.setattr(session, "_send_control_response", _slow)
        results = await asyncio.gather(
            session.respond_control("perm-1", {"behavior": "allow"}),
            session.respond_control("perm-1", {"behavior": "allow"}),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, Exception)]
        assert len(errors) == 1 and isinstance(errors[0], HostedSessionError)
        await wait_until(lambda: not session.pending_requests)
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert len(responses) == 1
        assert session.pending_requests == []


async def test_allow_with_explicit_updated_input_is_preserved(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo hi"},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")
        await session.respond_control(
            "perm-1", {"behavior": "allow", "updatedInput": {"command": "echo edited"}}
        )
        await wait_until(
            lambda: [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        )
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert responses[0]["response"]["response"]["updatedInput"] == {"command": "echo edited"}


async def test_deny_response_is_not_modified(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo hi"},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")
        await session.respond_control("perm-1", {"behavior": "deny", "message": "no"})
        await wait_until(
            lambda: [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        )
        responses = [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert responses[0]["response"]["response"] == {"behavior": "deny", "message": "no"}


async def test_respond_to_unknown_request_raises(fake_claustrum):
    async with _session(fake_claustrum) as (_fake, session):
        with pytest.raises(HostedSessionError):
            await session.respond_control("nope", {})


async def test_respond_after_exit_raises_not_claustrum_error(fake_claustrum):
    # A request parked while running, then the session exits before the operator
    # answers: respond must raise HostedSessionError (API → 409), not let the stdin
    # write throw a bare ClaustrumError (API → 500) with the request consumed.
    async with _session(fake_claustrum) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")
        await fake.emit_exit(_PID, 3)  # session crashes while the request is parked
        await wait_until(lambda: session.status == "crashed")
        with pytest.raises(HostedSessionError):
            await session.respond_control("perm-1", {"behavior": "allow"})
        # Exit clears the parked request (resolved as interrupted), so respond raises at
        # the status guard without consuming anything — and no dead Allow/Deny lingers.
        assert session.pending_requests == []


async def test_exit_resolves_parked_permission_requests(fake_claustrum):
    # A parked permission request can never be answered once the agent exits, so exit
    # clears it and fans out a `control_resolved` (interrupted) — the live UI drops the
    # dead Allow/Deny instead of leaving a button that 409s forever, and a reattach
    # replays it as already-resolved.
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        await fake.emit_exit(_PID, 0)
        resolved = await _drain_until(queue, "control_resolved")
        assert resolved["request_id"] == "perm-1" and resolved["behavior"] == "interrupted"
        assert session.pending_requests == []


async def test_respond_rejected_while_stopping(fake_claustrum):
    # stop() latches _stopping before its SIGINT grace; a respond that races in while
    # the status is still "running" must fail closed rather than write a control_response
    # into a session being torn down.
    async with _session(fake_claustrum, stop_grace=0.2) as (fake, session):
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(session.subscribe(), "control_request")
        stop_task = asyncio.create_task(session.stop())
        await wait_until(lambda: session._stopping)
        assert session.status == "running" and session._stopping
        with pytest.raises(HostedSessionError, match="stopping"):
            await session.respond_control("perm-1", {"behavior": "allow"})
        await stop_task


async def test_exit_resolves_parked_requests_on_daemon_loss(fake_claustrum, monkeypatch):
    # Daemon loss during stop() drives status="error" WITHOUT an exit frame (the pump
    # never calls _on_exit), so the error path must resolve parked requests itself —
    # the same invariant as a clean exit, not a dead Allow/Deny left actionable.
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]

        async def _boom(*_a, **_k):
            raise ClaustrumError("daemon vanished mid-stop")

        monkeypatch.setattr(session._client, "kill", _boom)
        await session.stop()
        assert session.status == "error"
        resolved = await _drain_until(queue, "control_resolved")
        assert resolved["request_id"] == "perm-1" and resolved["behavior"] == "interrupted"
        assert session.pending_requests == []


async def test_parked_control_request_payload_is_redacted(fake_claustrum):
    # Negative control-plane redaction (audit #5): a secret-shaped value embedded in
    # a parked permission control_request payload must be masked before it reaches
    # the ring/fan-out — the raw secret must NOT appear in what subscribers (or a
    # ring-replaying reconnect) see. The control plane gets the same defense-in-depth
    # `_redact_obj` pass as data frames, not a bypass.
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWX"
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": f"curl -H 'auth: {secret}' example.com"},
                "context": {"token": secret},
            },
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        event = await _drain_until(queue, "control_request")
        # The fanned-out event's request payload is masked end-to-end.
        assert secret not in json.dumps(event["request"])
        assert "<redacted>" in event["request"]["context"]["token"]
        assert "<redacted>" in event["request"]["input"]["command"]
        # And the same masked copy is what a ring-replaying reconnect would receive.
        replayed = await _drain_until(session.subscribe(), "control_request")
        assert secret not in json.dumps(replayed)
        # The PARKED request keeps the raw input so an "allow unchanged" replays the
        # real tool input back to the agent (redaction is browser-facing only).
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        parked_raw = json.dumps(session.pending_requests[0].request)
        assert secret in parked_raw  # the unredacted secret survives in the parked copy
        assert (
            session.pending_requests[0].request["input"]["command"]
            == frame["request"]["input"]["command"]
        )


async def test_bare_uuid_in_frame_leaf_is_masked_end_to_end(fake_claustrum):
    # Audit #28: a bare UUID (account/instance identifier) appearing in a data-frame
    # leaf — not just an env_/session_ prefixed id — is masked by `_redact_obj` before
    # fan-out. The capture of session_id for --resume happens on the RAW frame, so the
    # delivered copy can be fully redacted without losing resume.
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        bare = "abcdef01-2345-4678-89ab-cdef01234567"
        frame = {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": f"org {bare} done"}]},
            "nested": {"deep": [{"org_uuid": bare}]},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        event = await _drain_until(queue, "frame")
        assert bare not in json.dumps(event["frame"])  # masked everywhere it appears
        assert event["frame"]["nested"]["deep"][0]["org_uuid"] == "<redacted>"
        assert "<redacted>" in event["frame"]["message"]["content"][0]["text"]


async def test_failed_write_resolves_instead_of_reparking_on_dead_session(
    fake_claustrum, monkeypatch
):
    # A respond whose write fails AFTER a concurrent exit drained _pending must not
    # resurrect the popped request onto a dead session (it would 409 forever with no
    # resolution). The except path resolves it as interrupted instead of re-parking.
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")

        async def _exit_then_fail(request_id, response):
            session.status = "crashed"  # a concurrent exit lands during the write
            raise ClaustrumError("daemon lost mid-write")

        monkeypatch.setattr(session, "_send_control_response", _exit_then_fail)
        with pytest.raises(ClaustrumError):
            await session.respond_control("perm-1", {"behavior": "allow"})
        # Not re-parked onto the dead session — resolved as interrupted instead.
        assert session.pending_requests == []
        resolved = await _drain_until(queue, "control_resolved")
        assert resolved["request_id"] == "perm-1" and resolved["behavior"] == "interrupted"


# -- input + lifecycle -----------------------------------------------------


async def test_send_message_writes_user_frame(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        await session.send_message("hello there")
        await wait_until(lambda: _stdin_frames(fake))
        frames = _stdin_frames(fake)
        assert frames == [{"type": "user", "message": {"role": "user", "content": "hello there"}}]


async def test_send_message_rejected_after_exit(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        await fake.emit_exit(_PID, 0)
        await wait_until(lambda: session.status == "stopped")
        with pytest.raises(HostedSessionError):
            await session.send_message("too late")


async def test_exit_nonzero_is_crashed(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        await fake.emit_exit(_PID, 3)
        event = await _drain_until(queue, "exit")
        assert event["exit_code"] == 3
        assert session.status == "crashed"


async def test_stop_sends_sigint_then_settles(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        # An exit frame arrives within the grace window → no SIGKILL escalation.
        async def _exit_soon():
            await asyncio.sleep(0.02)
            await fake.emit_exit(_PID, 0)

        task = asyncio.create_task(_exit_soon())
        await session.stop()
        await task
        signals = [k.get("signal") for k in fake.killed]
        assert "INT" in signals
        assert "KILL" not in signals
        assert session.status == "stopped"


async def test_stop_latches_status_when_pump_misses_the_exit(fake_claustrum):
    # Live, the stream latches `exited` before the exit event reaches the pump's
    # queue; stop() wakes on the latch and its teardown cancels the pump before it
    # can route the event — the row then stays "running" forever and resume 409s.
    # Simulate the lost race by cancelling the pump outright before the exit lands.
    async with _session(fake_claustrum) as (fake, session):
        session._pump_task.cancel()

        async def _exit_soon():
            await asyncio.sleep(0.02)
            await fake.emit_exit(_PID, 0)

        task = asyncio.create_task(_exit_soon())
        await session.stop()
        await task
        assert session.status == "stopped"
        assert session.exit_code == 0


async def test_stop_escalates_to_sigkill_on_grace_timeout(fake_claustrum):
    async with _session(fake_claustrum, stop_grace=0.05) as (fake, session):
        # No exit frame → grace expires → SIGKILL.
        await session.stop()
        signals = [k.get("signal") for k in fake.killed]
        assert signals[0] == "INT"
        assert "KILL" in signals


async def test_stop_second_grace_expires_when_kill_yields_no_exit(fake_claustrum):
    # Audit #31: after SIGINT times out we SIGKILL and wait a SECOND grace window for
    # the daemon's exit frame. If even that never lands (the daemon never reports the
    # exit), the second `wait_for` times out and stop() falls through cleanly — no
    # hang, no crash, both signals were issued. This drives the second-grace TimeoutError
    # branch (formerly pragma'd) with NO exit frame ever emitted.
    async with _session(fake_claustrum, stop_grace=0.02) as (fake, session):
        await session.stop()
        signals = [k.get("signal") for k in fake.killed]
        assert signals[0] == "INT"
        assert "KILL" in signals
        # The daemon never reported an exit, so there's no terminal code to latch.
        assert session.exit_code is None
        assert session._pump_task is None  # pump torn down regardless


async def test_pump_surfaces_daemon_loss_as_error_and_resolves_parked(fake_claustrum):
    # Audit #32: a daemon-side failure surfacing through the stream reader (a
    # ClaustrumError out of the pump's source.get) must fail closed — status flips to
    # "error", any parked request is resolved (never left as a dead Allow/Deny), and a
    # `lost` event is fanned out (surfaced, not swallowed). Drives the _pump
    # `except ClaustrumError` branch (formerly pragma'd).
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]

        # Inject a daemon-loss fault into the live pump's source: the next get() raises.
        class _BoomSource:
            async def get(self):
                raise ClaustrumError("daemon vanished mid-pump")

        session._source = _BoomSource()
        # Nudge the pump: cancel the current get() so it loops back into _BoomSource.get.
        session._pump_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session._pump_task
        # Re-run the pump body against the boom source to exercise the except branch.
        await session._pump()
        assert session.status == "error"
        assert session.pending_requests == []  # resolved on loss, not stranded
        lost = await _drain_until(queue, "lost")
        assert "daemon vanished" in lost["reason"]
        # The fake daemon is healthy here, so the agent is ended too (#1342).
        assert [(k["id"], k.get("signal")) for k in fake.killed] == [(_PID, "KILL")]
        resolved = await _drain_until(session.subscribe(), "control_resolved")
        assert resolved["request_id"] == "perm-1"


_POISON = (json.dumps({"type": "assistant", "poison": True}) + "\n").encode()


def _poison_redactor(monkeypatch, message: str = "boom") -> None:
    """Make ``_redact_obj`` raise on a frame marked ``poison``: an unanticipated bug.

    It stands for any exception class nobody wrote an arm for. The frame-routing path
    is where one would come from, so the fault is injected there and not on the source.
    """
    real = hosted._redact_obj

    def _redact(obj, _depth=0):
        if isinstance(obj, dict) and obj.get("poison"):
            raise RuntimeError(message)
        return real(obj, _depth)

    monkeypatch.setattr(hosted, "_redact_obj", _redact)


async def test_pump_unexpected_error_fails_visibly_and_never_allows_parked(
    fake_claustrum, monkeypatch, caplog
):
    """An exception the pump has no arm for ends the session visibly, not silently (#1342).

    Before the catch-all the task died, the row stayed "running", and a parked prompt kept
    a live Allow button. Now: status is ERROR, the parked request resolves as interrupted
    with no control_response written (the agent is never sent an allow), a ``lost`` event
    names only the exception class, and the agent is ended. The exception message can
    quote frame content, and the lost event reaches the browser unredacted.
    """
    marker = "frame-content-marker"
    _poison_redactor(monkeypatch, f"bad frame {marker}")
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(_PID, "stdout", (json.dumps(frame) + "\n").encode())
        await _drain_until(queue, "control_request")
        stream = session._stream
        pump = session._pump_task
        with caplog.at_level(logging.ERROR, logger="clauster.hosted"):
            await fake.emit(_PID, "stdout", _POISON)
            lost = await _drain_until(queue, "lost")
            await wait_until(pump.done)

        assert session.status == "error"
        assert lost["reason"] == "internal error (RuntimeError)"
        assert session.pending_requests == []
        resolved = [e for e in session._ring if e["type"] == "control_resolved"]
        assert [(e["request_id"], e["behavior"]) for e in resolved] == [("perm-1", "interrupted")]
        assert not [f for f in _stdin_frames(fake) if f.get("type") == "control_response"]
        assert marker not in json.dumps(list(session._ring))
        # Nothing supervises the agent any more, so it is ended with one SIGKILL.
        assert [(k["id"], k.get("signal")) for k in fake.killed] == [(_PID, "KILL")]
        # The task ended on its own terms (nothing left to "never retrieved") and released
        # the stream subscription it drains.
        assert pump.exception() is None
        assert not stream._subscribers
        # The full traceback reaches the server log.
        assert "pump for process" in caplog.text and "RuntimeError" in caplog.text
        # And the dead session refuses to act, so a late Allow click cannot land.
        with pytest.raises(HostedSessionError):
            await session.respond_control("perm-1", {"behavior": "allow"})
        with pytest.raises(HostedSessionError):
            await session.send_message("hello")


async def test_pump_unexpected_error_survives_a_failing_kill(fake_claustrum, monkeypatch, caplog):
    """A kill the daemon cannot take is logged; the session still ends visibly as ERROR."""
    _poison_redactor(monkeypatch)
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()

        async def _no_kill(*_args, **_kwargs):
            raise DaemonUnreachable("daemon gone")

        monkeypatch.setattr(session._client, "kill", _no_kill)
        pump = session._pump_task
        with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
            await fake.emit(_PID, "stdout", _POISON)
            await _drain_until(queue, "lost")
            await wait_until(pump.done)
        assert session.status == "error"
        assert pump.exception() is None
        assert "could not end agent" in caplog.text


async def test_pump_cancellation_still_propagates_without_a_lost_event(fake_claustrum):
    """The catch-all must not swallow cancellation (#1342).

    ``detach``/``stop`` cancel the pump to tear it down. A catch-all that also caught
    CancelledError would turn every clean clauster shutdown into an ERROR row and a
    ``lost`` event, and would stop the cancel from ending the task.
    """
    async with _session(fake_claustrum) as (_fake, session):
        pump = session._pump_task
        await asyncio.sleep(0)  # let the pump reach its first source.get()
        pump.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pump
        assert session.status == "running"
        assert not [e for e in session._ring if e["type"] == "lost"]


def _rpc_error_on_stdin(monkeypatch, client) -> None:
    """Make every stdin write fail the way a healthy daemon refuses one (an RpcError)."""

    async def _refuse(*_args, **_kwargs):
        raise RpcError(-32602, "Process not running")

    monkeypatch.setattr(client, "stdin", _refuse)


_AUTO_ACK = (
    json.dumps(
        {"type": "control_request", "request_id": "init-1", "request": {"subtype": "initialize"}}
    )
    + "\n"
).encode()


@pytest.mark.parametrize("arm", ["catch_all", "claustrum_error"])
async def test_manager_pump_failure_ends_the_agent_before_resume_can_add_one(
    fake_claustrum, monkeypatch, arm
):
    """The ERROR reaches the row, and the pump's KILL goes out before Resume's own.

    ``_resume_locked`` accepts an ERROR row and only detaches the old session, and
    ``stop()`` treats ERROR as already ended. So both pump failure arms must end the
    agent. ``catch_all`` is an unanticipated exception (#1342). ``claustrum_error`` is an
    RpcError from a healthy daemon on the auto-ack stdin write: the agent is just as alive.
    The Resume is scheduled from inside the failure path, at the moment the status becomes
    ERROR, so it runs at the pump's first suspension after that.

    What the assertions prove: the status is ERROR when the parked requests resolve. The
    fake records two SIGKILLs for the old agent, and both read ``(pid, "KILL")``, so a spy
    on the client's ``kill`` records the task that calls it: the pump called it first and
    Resume second (TASK-635). This enforces the rule in ``_fail_closed`` that no ``await``
    comes between the ERROR assignment and the pump's kill: one ``await asyncio.sleep(0)``
    anywhere there lets Resume call ``kill`` first, and fails this test. That needs Resume
    to reach its own ``kill`` without a suspension, as it does today. An ``await`` added
    there would let a one-step delay pass again. ``kill`` writes its request before it
    first suspends, so the first call is also the first request on the wire. And the old
    agent was stopped when the new one spawned. That last check holds through Resume's own
    kill, which it waits for before it spawns (TASK-461), even with no pump kill.

    What they do not prove: which kill the daemon handled first. Resume does not rely on
    that, because it waits for its own kill.

    The manager has no store, like :func:`_manager`'s. With one, the 2 s wait for the Resume
    also covered the state file's fsync in a worker thread, which once ran past it on a
    Windows runner with a slow disk (TASK-577). Nothing here reads the store.
    """
    fake = await fake_claustrum()
    running_at_spawn: list[dict[str, bool]] = []
    real_spawn = fake._m_process_spawn

    async def _spawn_spy(request_id, params, writer):
        running_at_spawn.append({p: proc.running for p, proc in fake._processes.items()})
        await real_spawn(request_id, params, writer)

    monkeypatch.setattr(fake, "_m_process_spawn", _spawn_spy)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager()
        try:
            pid = (await _spawn(mgr, client)).claustrum_process_id
            uuid = "11111111-2222-4333-8444-555555555555"
            init = {"type": "system", "subtype": "init", "session_id": uuid}
            await fake.emit(pid, "stdout", (json.dumps(init) + "\n").encode())
            await wait_until(lambda: mgr.session(pid).claude_session_uuid == uuid)

            session = mgr.session(pid)
            pump_task = session._pump_task
            kill_callers: list[asyncio.Task | None] = []
            real_kill = client.kill

            async def _kill_spy(*args, **kwargs):
                kill_callers.append(asyncio.current_task())
                return await real_kill(*args, **kwargs)

            monkeypatch.setattr(client, "kill", _kill_spy)
            real_resolve = session._resolve_parked
            status_at_resolve: list[str] = []
            resume_task: list[asyncio.Future] = []

            def _resolve_spy(*args, **kwargs):
                real_resolve(*args, **kwargs)
                status_at_resolve.append(session.status)

            real_setattr = HostedSession.__setattr__

            def _error_then_resume(obj, name, value):
                real_setattr(obj, name, value)
                if obj is not session or name != "status" or value != InstanceStatus.ERROR:
                    return
                if resume_task:
                    return  # schedule exactly one Resume, however often this runs
                # Status is ERROR now, so a Resume may start at the pump's next suspension.
                resume_task.append(
                    asyncio.ensure_future(
                        mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)
                    )
                )

            monkeypatch.setattr(session, "_resolve_parked", _resolve_spy)
            monkeypatch.setattr(HostedSession, "__setattr__", _error_then_resume)
            if arm == "catch_all":
                _poison_redactor(monkeypatch)
                await fake.emit(pid, "stdout", _POISON)
            else:
                _rpc_error_on_stdin(monkeypatch, client)
                await fake.emit(pid, "stdout", _AUTO_ACK)
            await wait_until(lambda: resume_task)
            resumed = await asyncio.wait_for(resume_task[0], timeout=2.0)

            assert status_at_resolve == ["error"]
            assert session.status == "error"
            assert resumed.status is InstanceStatus.RUNNING
            assert resumed.claustrum_process_id != pid
            assert "--resume" in fake.spawned[-1]["args"]
            # The pump's SIGKILL and Resume's own (TASK-461). Both read the same here.
            assert [(k["id"], k.get("signal")) for k in fake.killed] == [(pid, "KILL")] * 2
            # The callers tell them apart: the pump called kill before Resume could.
            assert kill_callers == [pump_task, resume_task[0]]
            # Two spawns: the original, then the resume. The old agent was stopped when the
            # resume spawned, which Resume's own kill ensures because it waits for it.
            assert len(running_at_spawn) == 2
            assert running_at_spawn[1][pid] is False
        finally:
            await mgr.aclose()


async def test_stop_kill_escalation_waits_for_exit_and_latches(fake_claustrum):
    # The exit frame only lands after the KILL — stop() must wait for it (second
    # grace window) and latch the terminal status rather than tear down with the
    # row still "running".
    async with _session(fake_claustrum, stop_grace=0.2) as (fake, session):

        async def _exit_after_kill():
            while not any(k.get("signal") == "KILL" for k in fake.killed):
                await asyncio.sleep(0.01)
            await fake.emit_exit(_PID, 9)

        task = asyncio.create_task(_exit_after_kill())
        await session.stop()
        await task
        assert "KILL" in [k.get("signal") for k in fake.killed]
        assert session.status == "crashed"
        assert session.exit_code == 9


# -- ring replay -----------------------------------------------------------


async def test_subscribe_replays_ring_past_cursor(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        for i in range(3):
            await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": i}) + "\n").encode())
        # Let the pump ring all three before a late subscriber joins.
        first = session.subscribe()
        await _drain_until(first, "frame")  # ensure at least one is ringed

        late = session.subscribe(after_seq=1)
        seqs = []
        for _ in range(2):
            event = await _drain(late)
            if event.get("type") == "frame":
                seqs.append(event["event_seq"])
        assert all(s > 1 for s in seqs)


async def test_subscribe_emits_gap_when_ring_already_evicted(fake_claustrum):
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN, ring_size=2)
        await session.start()
        warm = session.subscribe()
        for i in range(5):
            await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": i}) + "\n").encode())
        for _ in range(5):  # let the pump ring all five (only the last 2 survive)
            await _drain_until(warm, "frame")

        late = session.subscribe(after_seq=0)  # cursor older than the oldest retained event
        marker = await _drain(late)
        assert marker["type"] == "gap"
        assert marker["from_seq"] == 0 and marker["to_seq"] > 1
        await session.stop()


def test_subscriber_overflow_inserts_gap_marker():
    # Unit-level: a full queue drops + counts, then prepends a gap once it drains.
    from clauster.hosted import _Subscriber

    # The hosted channel constructs its subscribers with the "gap" overflow marker
    # (the shared _Subscriber defaults to "overflow" for the claustrum-client path).
    sub = _Subscriber(asyncio.Queue(maxsize=2), overflow_type="gap")
    sub.offer({"event_seq": 1})  # queued
    sub.offer({"event_seq": 2})  # queued (full now)
    sub.offer({"event_seq": 3})  # dropped
    sub.offer({"event_seq": 4})  # dropped (dropped == 2)
    assert sub.dropped == 2
    assert sub.queue.get_nowait() == {"event_seq": 1}
    assert sub.queue.get_nowait() == {"event_seq": 2}
    sub.offer({"event_seq": 5})  # room now → gap marker first, then the event
    assert sub.queue.get_nowait() == {"type": "gap", "dropped": 2}
    assert sub.queue.get_nowait() == {"event_seq": 5}
    assert sub.dropped == 0


async def test_subscribe_replay_keeps_newest_when_ring_exceeds_queue(fake_claustrum):
    # Issue #422, the real scenario: a first-view reconnect (after=0) on a session that
    # produced MORE events than the ring holds. The replay snapshot is a leading "gap"
    # marker (for the evicted prefix) plus every retained event; _Subscriber.offer drops
    # the NEW event on a full queue, so a queue smaller than the snapshot keeps the OLDEST
    # and drops the freshest. The queue is sized to hold the whole snapshot (gap + full
    # ring), so every retained event — the newest included — survives. With queue < ring
    # (and even queue == ring, because the gap marker takes a slot) the newest was dropped.
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN, ring_size=4, queue_maxsize=2)
        await session.start()
        warm = session.subscribe()
        for i in range(6):  # 6 > ring_size(4): the oldest events are evicted from the ring
            await fake.emit(_PID, "stdout", (json.dumps({"type": "user", "n": i}) + "\n").encode())
            await _drain_until(warm, "frame")  # drain as we emit so warm never overflows
        retained = [e["event_seq"] for e in session._ring if e.get("type") == "frame"]

        late = session.subscribe(after_seq=0)  # first-view replay of the whole ring
        saw_gap = False
        replay: list[int] = []
        while not late.empty():
            event = late.get_nowait()
            if event.get("type") == "gap":
                saw_gap = True
            elif event.get("type") == "frame":
                replay.append(event["event_seq"])
        await session.stop()

    assert saw_gap  # the evicted prefix is honestly reported
    assert replay == retained  # every retained frame replayed — the newest NOT dropped
    assert replay[-1] == retained[-1]  # explicitly: the freshest retained event survives


# -- HostedManager ---------------------------------------------------------


@asynccontextmanager
async def _manager(fake_factory):
    fake = await fake_factory()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager()
        try:
            yield fake, client, mgr
        finally:
            await mgr.aclose()


def _connect_to(client, asked=None):
    """The ``connect`` a route passes to stop, kill_orphan and forget, over ``client``.

    ``asked`` collects the transport kinds the manager asks for (TASK-611.4).
    """

    async def _connect(kind):
        if asked is not None:
            asked.append(kind)
        return client

    return _connect


async def _spawn(mgr, client, *, project="proj"):
    return await mgr.spawn(
        client,
        project=project,
        label=f"hosted:{project}",
        cwd=f"/tmp/{project}",
        claude_binary=_BIN,
        permission_mode="acceptEdits",
    )


async def test_spawn_stamps_and_persists_both_halves_of_the_start_identity(
    fake_claustrum, tmp_path, monkeypatch
):
    """The spawn-side stamp is where every later comparison gets its evidence (#1404).

    Without this the whole fix is unreachable in production while every other test stays
    green: the gate would receive the ticks faithfully, and they would always be ``None``
    because nothing ever recorded them. Asserted on the PERSISTED record rather than only
    the in-memory row, because ``_is_orphan`` runs at ``reattach_all`` against what came
    back off disk — a stamp that never reached the store fixes nothing.

    The call count is part of the assertion. Both halves must come from ONE
    ``proc_start_pair`` read: sampling separately puts a suspension point between two
    ``/proc`` reads, and an agent dying in that window can have its pid recycled, leaving a
    pair whose halves describe different processes — which the gate then authenticates,
    matching the ticks exactly and the epoch only coarsely.
    """
    calls: list[int] = []

    def _pair(pid):
        calls.append(pid)
        return 1717000000.0, 770579

    monkeypatch.setattr(procutil, "proc_start_pair", _pair)
    fake = await fake_claustrum(support_want_pid=True)
    store = HostedStateStore(tmp_path)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        try:
            inst = await _spawn(mgr, client)
            assert inst.agent_pid == 4242
            assert inst.agent_proc_start == 1717000000.0
            assert inst.agent_start_ticks == 770579, "the drift-immune half must be stamped"
            assert calls == [4242], "both halves must come from exactly one paired read"
            record = store.load()[inst.claustrum_process_id]
            assert record["agent_proc_start"] == 1717000000.0
            assert record["agent_start_ticks"] == 770579, "the stamp must reach the store"
        finally:
            await mgr.aclose()


async def test_spawn_stamps_neither_half_when_the_daemon_reports_no_pid(
    fake_claustrum, tmp_path, monkeypatch
):
    """A pre-CT-1 daemon reports no pid, so there is nothing to read and nothing to stamp.

    The guard must skip the read entirely rather than call ``proc_start_pair(None)``. Both
    halves stay absent together — a row with ticks but no pid would be evidence about no
    process at all, and ``_is_orphan`` requires the pid before it looks at either.
    """
    calls: list[object] = []
    monkeypatch.setattr(
        procutil, "proc_start_pair", lambda pid: calls.append(pid) or (1717000000.0, 770579)
    )
    fake = await fake_claustrum()  # no want_pid support → agent_pid stays None
    store = HostedStateStore(tmp_path)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        try:
            inst = await _spawn(mgr, client)
            assert inst.agent_pid is None
            assert inst.agent_proc_start is None
            assert inst.agent_start_ticks is None
            assert calls == [], "no pid means no /proc read at all"
            record = store.load()[inst.claustrum_process_id]
            # `None`, not absent: this JSON store filters by field NAME and writes the null
            # through, where the DB store's `_present` drops it. Both read back as "no
            # evidence", which is all the gate asks — asserted on the value so the test does
            # not silently encode one store's representation as the contract.
            assert record["agent_start_ticks"] is None
        finally:
            await mgr.aclose()


async def test_manager_spawn_sends_no_env_so_the_agent_gets_the_daemons(fake_claustrum):
    """A hosted agent's environment is the claustrum daemon's own (issue 1708).

    The spawn RPC carries no ``env``, so the daemon starts the agent with ITS environment,
    and Clauster builds that through ``procutil.child_env`` when it spawns the daemon
    (``test_spawn_strips_the_frozen_binarys_runtime_state``). Together: an agent under a
    daemon this Clauster started is clean. Sending an env here would bypass that.
    """
    async with _manager(fake_claustrum) as (fake, client, mgr):
        await _spawn(mgr, client)
        assert len(fake.spawned) == 1
        assert "env" not in fake.spawned[0]


async def test_manager_spawn_registers_running_instance(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        assert inst.channel == "hosted"
        assert inst.status is InstanceStatus.RUNNING
        pid = inst.claustrum_process_id
        assert pid and len(fake.spawned) == 1 and fake.spawned[0]["id"] == pid
        assert mgr.get_instance(pid).project == "proj"
        assert mgr.session(pid) is not None
        assert [i.claustrum_process_id for i in mgr.list_instances()] == [pid]


async def test_manager_unknown_id_returns_none(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        assert mgr.get_instance("nope") is None
        assert mgr.session("nope") is None


async def test_manager_send_routes_to_session(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        await mgr.send(inst.claustrum_process_id, "hello")
        await wait_until(lambda: _stdin_frames(fake, inst.claustrum_process_id))
        frames = _stdin_frames(fake, inst.claustrum_process_id)
        assert frames == [{"type": "user", "message": {"role": "user", "content": "hello"}}]


async def test_manager_send_unknown_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        with pytest.raises(HostedSessionError):
            await mgr.send("nope", "hi")


async def test_manager_respond_routes_to_session(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        frame = {
            "request_id": "perm-1",
            "type": "control_request",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
        await fake.emit(pid, "stdout", (json.dumps(frame) + "\n").encode())
        await wait_until(lambda: mgr.session(pid) and mgr.session(pid).pending_requests)
        await mgr.respond(pid, "perm-1", {"behavior": "allow"})
        await wait_until(
            lambda: [f for f in _stdin_frames(fake, pid) if f.get("type") == "control_response"]
        )
        responses = [f for f in _stdin_frames(fake, pid) if f.get("type") == "control_response"]
        assert responses and responses[0]["response"]["request_id"] == "perm-1"


async def test_manager_respond_unknown_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        with pytest.raises(HostedSessionError):
            await mgr.respond("nope", "perm-1", {"behavior": "allow"})


async def test_manager_synced_reflects_exit(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit(
            pid, "stdout", (json.dumps({"type": "system", "session_id": "u-1"}) + "\n").encode()
        )
        await fake.emit_exit(pid, 0)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        synced = mgr.get_instance(pid)
        assert synced.status is InstanceStatus.STOPPED
        assert synced.claude_session_uuid == "u-1"
        assert synced.daemon_last_seq > 0


async def test_manager_stop_returns_synced_instance(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)  # exit first so stop() doesn't wait out the grace
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        result = await mgr.stop(pid, connect=None)
        assert result.status is InstanceStatus.STOPPED


async def test_manager_stop_row_popped_mid_grace_raises_not_keyerror(fake_claustrum):
    # A concurrent forget()/resume() can pop the registry row during stop()'s grace
    # window; stop() must surface that as HostedSessionError (caller maps 404), never
    # an unmapped KeyError 500.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)  # exit first so the real stop() returns at once
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        session = mgr.session(pid)
        real_stop = session.stop

        async def _stop_then_evict():
            await real_stop()
            mgr._instances.pop(pid, None)  # a concurrent forget()/resume() wins the row

        session.stop = _stop_then_evict
        with pytest.raises(HostedSessionError):
            await mgr.stop(pid, connect=None)


async def test_manager_forget_drops_stopped_session(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        await mgr.stop(pid, connect=None)
        assert mgr.get_instance(pid) is not None  # a stopped, resumable row

        assert pid in mgr._id_locks  # the lifecycle ops minted a per-id lock
        await mgr.forget(pid, connect=None)
        assert mgr.get_instance(pid) is None
        assert mgr.session(pid) is None
        assert mgr.list_instances() == []
        assert pid not in mgr._id_locks  # forget prunes it so _id_locks stays bounded


async def test_manager_forget_with_no_session_handle(fake_claustrum):
    # A reattached row can carry an instance but no live session handle (its pump
    # already completed / a clauster restart rebuilt the instance only). forget must
    # skip the detach branch and still drop the row.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        await mgr.stop(pid, connect=None)
        mgr._sessions.pop(pid, None)  # drop the session handle, keep the instance
        assert mgr.session(pid) is None

        await mgr.forget(pid, connect=None)
        assert mgr.get_instance(pid) is None


async def test_manager_forget_refuses_running(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        inst = await _spawn(mgr, client)
        with pytest.raises(HostedSessionError, match="still running"):
            await mgr.forget(inst.claustrum_process_id, connect=None)
        assert mgr.get_instance(inst.claustrum_process_id) is not None  # left intact


async def test_manager_forget_refuses_orphan(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        await mgr.stop(pid, connect=None)
        mgr.get_instance(pid).is_orphan = True  # a live survivor — must be Killed, not forgotten
        with pytest.raises(HostedSessionError, match="orphan"):
            await mgr.forget(pid, connect=None)


async def test_manager_forget_unknown_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        with pytest.raises(HostedSessionError):
            await mgr.forget("nope", connect=None)


async def test_manager_aclose_idempotent_over_exited(fake_claustrum):
    # aclose detaches (CL-6: leave running for reattach); over already-exited
    # sessions it's a harmless no-op and their STOPPED status is preserved.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        a = await _spawn(mgr, client, project="a")
        b = await _spawn(mgr, client, project="b")
        for inst in (a, b):
            await fake.emit_exit(inst.claustrum_process_id, 0)
        await wait_until(
            lambda: all(
                mgr.get_instance(i.claustrum_process_id).status is InstanceStatus.STOPPED
                for i in (a, b)
            )
        )
        await mgr.aclose()
        assert all(
            mgr.get_instance(i.claustrum_process_id).status is InstanceStatus.STOPPED
            for i in (a, b)
        )


async def test_manager_synced_tolerates_missing_session(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        mgr._sessions.pop(pid)  # session gone, instance row remains → synced is a no-op
        assert mgr.get_instance(pid) is not None


# -- #834: lifecycle ops resolve the row's instance_id, not just the registry key --
# Hosted rows are keyed internally by ``claustrum_process_id`` but also expose an
# ``instance_id`` (dashed UUID) — the field API clients naturally reach for. Every
# lookup must resolve either id to the same session; an unknown id still misses.


async def test_manager_lookup_by_instance_id(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        inst = await _spawn(mgr, client)
        assert inst.instance_id != inst.claustrum_process_id  # two distinct id fields
        # get_instance + session both resolve via the instance_id, not just the key.
        got = mgr.get_instance(inst.instance_id)
        assert got is not None and got.claustrum_process_id == inst.claustrum_process_id
        assert mgr.session(inst.instance_id) is mgr.session(inst.claustrum_process_id)
        assert mgr.get_instance("no-such-id") is None  # an unknown id still misses


async def test_manager_send_by_instance_id(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        await mgr.send(inst.instance_id, "hello")  # routed by the dashed UUID
        await wait_until(lambda: _stdin_frames(fake, inst.claustrum_process_id))
        frames = _stdin_frames(fake, inst.claustrum_process_id)
        assert frames == [{"type": "user", "message": {"role": "user", "content": "hello"}}]


async def test_manager_stop_by_instance_id_locks_on_canonical_key(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)  # exit first so stop() doesn't wait out the grace
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        result = await mgr.stop(inst.instance_id, connect=None)  # stop by the dashed UUID
        assert result.status is InstanceStatus.STOPPED
        # The per-id lifecycle lock is keyed by the canonical process_id regardless of
        # which id the caller passed — so a mixed-id concurrent pair serializes on one
        # lock rather than each minting its own and both entering the critical section.
        assert pid in mgr._id_locks
        assert inst.instance_id not in mgr._id_locks


async def test_manager_forget_by_instance_id(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 0)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.STOPPED)
        await mgr.stop(pid, connect=None)
        await mgr.forget(inst.instance_id, connect=None)  # forget by the dashed UUID
        assert mgr.get_instance(pid) is None
        assert mgr.list_instances() == []


async def test_manager_resume_by_instance_id(fake_claustrum):
    uuid = "11111111-2222-4333-8444-555555555555"
    async with _manager(fake_claustrum) as (fake, client, mgr):
        old_id = await _crash_with_uuid(fake, mgr, client, uuid)
        old_instance_id = mgr.get_instance(old_id).instance_id
        # Resume addressed by the pre-resume instance_id, not the process_id.
        resumed = await mgr.resume(client, old_instance_id, cwd="/tmp/proj", claude_binary=_BIN)
        assert resumed.status is InstanceStatus.RUNNING
        assert resumed.claustrum_process_id != old_id  # fresh daemon process
        assert resumed.claude_session_uuid == uuid
        assert mgr.get_instance(old_id) is None  # dead row retired
        await mgr.aclose()


async def test_manager_kill_orphan_by_instance_id(monkeypatch):
    killed: list[tuple] = []
    monkeypatch.setattr(
        "clauster.procutil.kill_if_match",
        lambda pid, ps, *, start_ticks, boot_id: killed.append((pid, ps, start_ticks)),
    )
    mgr = HostedManager()
    inst = _orphan_instance()
    mgr._instances[inst.claustrum_process_id] = inst
    result = await mgr.kill_orphan(inst.instance_id, connect=None)  # kill by the dashed UUID
    assert killed == [(4242, 1000.0, 770579)]  # match-gated kill still issued for the survivor
    assert result.status is InstanceStatus.STOPPED


async def test_manager_stop_unknown_raises(fake_claustrum):
    # An unknown id fails the _key_for resolve → 404 before any lock is taken.
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        with pytest.raises(HostedSessionError):
            await mgr.stop("no-such-id", connect=None)


async def test_manager_kill_orphan_row_evicted_after_resolve_raises(monkeypatch):
    # A concurrent forget/resume can pop the row between _key_for() and lock
    # acquisition; kill_orphan must re-check under the lock and raise (caller maps
    # 404), never AttributeError on a None row.
    mgr = HostedManager()
    inst = _orphan_instance()
    mgr._instances[inst.claustrum_process_id] = inst
    real_key_for = mgr._key_for

    def _resolve_then_evict(hid):
        key = real_key_for(hid)
        mgr._instances.pop(inst.claustrum_process_id, None)  # a concurrent op wins the row
        return key

    monkeypatch.setattr(mgr, "_key_for", _resolve_then_evict)
    with pytest.raises(HostedSessionError):
        await mgr.kill_orphan(inst.claustrum_process_id, connect=None)


# -- reattach + persistence (CL-6) -----------------------------------------


async def _spawn_gen1(fake, store):
    """Spawn one hosted session through a first manager generation, then detach.

    Returns the process id. Mirrors a clauster shutdown: ``aclose`` detaches (leaves
    the daemon-owned agent running) and flushes the persisted reattach cursor.
    """
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        inst = await mgr.spawn(
            client,
            project="proj",
            label="hosted:proj",
            cwd="/tmp/proj",
            claude_binary=_BIN,
            permission_mode="acceptEdits",
        )
        pid = inst.claustrum_process_id
        await fake.emit(pid, "stdout", b'{"type":"system","subtype":"init"}\n')
        await wait_until(lambda: mgr.get_instance(pid).daemon_last_seq > 0)
        await mgr.aclose()  # detach (NOT kill) + persist the cursor
    return pid


async def test_session_detach_leaves_remote_running(fake_claustrum):
    # detach() drops the local pump/subscription but never signals the agent.
    async with _session(fake_claustrum) as (fake, session):
        await session.detach()
        assert fake.killed == []  # no process.kill was sent
        assert session.status == "running"  # remote process still alive


async def test_session_reattach_not_found_is_crashed(fake_claustrum):
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, "01UNKNOWNPROCESS000000000", _BIN)
        result = await session.reattach(0)
        assert result["found"] is False
        assert session.status == "crashed"
        assert session._pump_task is None  # nothing to pump for a lost session


async def _emit_frames(fake, process_id, count):
    """Emit ``count`` trivial assistant frames, returning the last assigned seq."""
    seq = 0
    for n in range(count):
        payload = json.dumps({"type": "assistant", "n": n}).encode("utf-8") + b"\n"
        seq = await fake.emit(process_id, "stdout", payload)
    return seq


def _gap_events(session):
    """The `gap` markers currently in a session's ring, in order."""
    return [e for e in session._ring if e["type"] == "gap"]


async def test_reattach_reports_an_evicted_replay_range(fake_claustrum):
    # #1175: the daemon's capped replay buffer evicted frames past our cursor. The
    # range must be announced as a leading gap marker, not skipped.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 5)  # seqs 1..5
    fake.evict_through(_PID, 3)  # only 4 and 5 survive → firstSeq 4
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        result = await session.reattach(1)  # our persisted cursor was seq 1
        assert result["firstSeq"] == 4
        queue = session.subscribe()
        gap = await _drain(queue)
        # The marker LEADS the surviving replay, so a watcher sees the break in
        # position; from_seq/to_seq are the cursors either side of the hole.
        assert gap["type"] == "gap"
        assert (gap["from_seq"], gap["to_seq"]) == (1, 4)
        assert gap["event_seq"] == 1
        survivor = await _drain(queue)
        assert survivor["type"] == "frame" and survivor["frame"]["n"] == 3
        await wait_until(lambda: session.daemon_last_seq == 5)
        await session.detach()


async def test_reattach_with_a_complete_replay_reports_no_gap(fake_claustrum):
    # The overlap direction is unchanged: a fully-retained buffer emits no marker.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 3)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        result = await session.reattach(1)
        assert result["firstSeq"] == 1
        queue = session.subscribe()
        first = await _drain(queue)
        assert first["type"] == "frame"  # no gap marker ahead of the replay
        await session.detach()


async def test_reattach_gap_is_logged_with_its_exact_range(fake_claustrum, caplog):
    # A silent skip was the bug; the log names the lost range and the process.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 5)
    fake.evict_through(_PID, 3)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
            await session.reattach(1)
        assert "evicted frames 2-3" in caplog.text
        assert _PID in caplog.text
        await session.detach()


async def test_reattach_ignores_a_non_int_first_seq(fake_claustrum, monkeypatch):
    # firstSeq is untrusted daemon JSON: a non-int must not be read as a gap.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 2)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        real = client.reattach

        async def _bogus(process_id, from_seq=0):
            return {**(await real(process_id, from_seq)), "firstSeq": "nope"}

        monkeypatch.setattr(client, "reattach", _bogus)
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0)
        assert not _gap_events(session)  # nothing reported
        await session.detach()


async def test_reattach_ignores_a_bool_first_seq(fake_claustrum, monkeypatch):
    # bool subclasses int: a daemon answering `true` must not be read as seq 1.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 2)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        real = client.reattach

        async def _bool_first(process_id, from_seq=0):
            return {**(await real(process_id, from_seq)), "firstSeq": True}

        monkeypatch.setattr(client, "reattach", _bool_first)
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0)
        assert not _gap_events(session)
        await session.detach()


async def test_reattach_to_an_empty_replay_buffer_reports_no_gap(fake_claustrum):
    # An empty buffer puts firstSeq 0 on the wire (claustrum assigns it only when the
    # buffer is non-empty). That is genuinely "nothing was emitted", not a missed gap:
    # eviction only ever happens on append and always keeps the frame just added.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 3)
    fake.evict_through(_PID, 3)  # total eviction — nothing survives
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        result = await session.reattach(3)  # our cursor already covered all three
        assert result["firstSeq"] == 0
        assert not _gap_events(session)
        await session.detach()


async def test_a_reported_gap_advances_the_cursor_synchronously(fake_claustrum):
    # The review catch: the advance must be atomic with the REPORT, not left to the
    # pump's first drained frame — a crash in that window re-reported the same gap
    # and re-replayed the survivors on the next restart. So the cursor is already
    # past the hole the moment reattach() returns, before anything drains.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 5)
    fake.evict_through(_PID, 3)  # firstSeq 4, frames 2..3 evicted
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(1)
        assert len(_gap_events(session)) == 1
        assert session.daemon_last_seq >= 3, "cursor must clear the hole at report time"
        await wait_until(lambda: session.daemon_last_seq == 5)  # survivors still drain
        await session.detach()


async def test_manager_reattach_all_surfaces_an_evicted_range(fake_claustrum, tmp_path):
    # The startup sweep goes through HostedSession.reattach, so it inherits the fix.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)  # persisted cursor = seq 1
    await _emit_frames(fake, pid, 3)  # seqs 2..4 landed while we were down
    fake.evict_through(pid, 3)  # firstSeq 4 → frames 2..3 evicted
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        session = mgr.session(pid)
        assert (await _drain(session.subscribe()))["type"] == "gap"


# -- transcript rehydration on reattach (#1045) ----------------------------


_HISTORY = [
    {"role": "user", "content": "add a changelog", "model": None, "timestamp": "t1"},
    {"role": "assistant", "content": "done", "model": "claude", "timestamp": "t2"},
]


def _frames(session):
    """The `frame` payloads currently in a session's ring, in order."""
    return [e["frame"] for e in session._ring if e["type"] == "frame"]


async def _seed_process(fake, process_id, count):
    """Buffer ``count`` assistant frames on the fake daemon for ``process_id``."""
    for n in range(count):
        payload = json.dumps({"type": "assistant", "n": n}).encode("utf-8") + b"\n"
        await fake.emit(process_id, "stdout", payload)


def _loader(turns):
    """A history_loader returning fixed ``turns`` (the reattach-time transcript read)."""

    async def _load():
        return turns

    return _load


async def test_reattach_rehydrates_prior_conversation(fake_claustrum):
    # #1045: a restart left the reattached view empty. The on-disk transcript is
    # restored into the ring, ahead of anything the daemon replays.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 1)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(_HISTORY))
        frames = _frames(session)
        assert frames[0] == {"type": "system", "subtype": "restored 2 turns from transcript"}
        # Rendered in the same shape the live stream uses, so the browser needs no
        # special case for restored turns.
        user_turn = {"role": "user", "content": "add a changelog"}
        assert frames[1] == {"type": "user", "message": user_turn}
        assert frames[2] == {
            "type": "assistant",
            "message": {"role": "assistant", "content": "done"},
        }
        await session.detach()


async def test_reattach_without_a_history_loader_restores_nothing(fake_claustrum):
    # Rehydration is opt-in: with no loader the replay renders exactly as it always did.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 2)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0)
        assert session._rehydrated_through == 0
        await wait_until(lambda: len(_frames(session)) == 2)  # both replayed frames
        assert all("subtype" not in f for f in _frames(session))  # no restored marker
        await session.detach()


async def test_frames_emitted_during_the_transcript_read_are_not_suppressed(fake_claustrum):
    # The snapshot-order invariant: the transcript is read AFTER the reattach RPC has
    # fixed lastSeq. A frame the agent emits WHILE we're reading therefore lands past
    # that cursor and renders. Reading first (the earlier design) would have snapshotted
    # the transcript without it, then suppressed its frame — shown nowhere, forever.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 2)  # seqs 1..2 → lastSeq is 2 at RPC time
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)

        async def _load_slowly():
            await fake.emit(_PID, "stdout", b'{"type":"assistant","during_read":true}\n')
            return _HISTORY

        await session.reattach(0, history_loader=_load_slowly)
        assert session._rehydrated_through == 2  # the window closed before that frame
        await wait_until(lambda: any(f.get("during_read") for f in _frames(session)))
        await session.detach()


async def test_transcript_read_cannot_overflow_the_bounded_queue(fake_claustrum):
    # The review catch on the loader design: the pre-pump buffer is the CLIENT's
    # bounded stream-subscriber queue, and the transcript read takes real time —
    # frames arriving in that window used to overflow it before the pump existed,
    # dropping output (or a parked control_request, leaving claude waiting on a
    # prompt the dashboard never shows). reattach() now spills the queue into an
    # unbounded backlog while the read runs.
    fake = await fake_claustrum()
    await _emit_frames(fake, _PID, 1)  # seq 1: our persisted cursor
    async with ClaustrumClient(fake.socket_path, fake.token, queue_maxsize=8) as client:
        session = HostedSession(client, _PID, _BIN)

        async def _emits_while_reading():
            # One frame per loop turn, yielding between: the production loader is a
            # to_thread file read (a true suspension), so the read loop and the
            # spill interleave with the arriving frames — the in-process fake's
            # fast-path awaits would otherwise run everything in one task step.
            for _ in range(200):  # seqs 2..201 land mid-"file read"
                await _emit_frames(fake, _PID, 1)
                await asyncio.sleep(0)
            return None

        await session.reattach(1, history_loader=_emits_while_reading)
        await wait_until(lambda: session.daemon_last_seq == 201)
        # Nothing dropped: no overflow marker, and every emitted frame reached the
        # ring — a pre-pump drop would leave holes or a marker instead.
        assert not any(e["type"] == "overflow" for e in session._ring)
        assert len([f for f in _frames(session) if "n" in f]) == 200
        await session.detach()


async def test_rehydration_suppresses_the_replayed_data_frames_it_covers(fake_claustrum):
    # The seam: the daemon still buffers frames for turns the transcript already
    # holds. Restoring AND replaying them would double-render, so the replay's data
    # frames through the daemon's reattach-time lastSeq are dropped.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 4)  # seqs 1..4, all covered by the transcript
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(1, history_loader=_loader(_HISTORY))
        assert session._rehydrated_through == 4
        await wait_until(lambda: session.daemon_last_seq == 4)  # the replay WAS drained
        assert len(_frames(session)) == 3  # marker + 2 restored turns, nothing replayed
        # ...and a LIVE frame past that cursor still renders normally.
        await fake.emit(_PID, "stdout", b'{"type":"assistant","live":true}\n')
        await wait_until(lambda: len(_frames(session)) == 4)
        assert _frames(session)[-1] == {"type": "assistant", "live": True}
        # Passing the window also CLEARS it, so a later in-window seq can't re-suppress.
        assert session._rehydrated_through == 0
        await session.detach()


async def test_rehydration_never_suppresses_a_result_frame(fake_claustrum):
    # A `result` frame has no `message`, so the transcript reader structurally cannot
    # regenerate it — and is_error is how a failed turn reaches the operator.
    # Suppressing it would swallow an error state (invariant 1).
    fake = await fake_claustrum()
    err = json.dumps({"type": "result", "is_error": True, "result": "Not logged in"})
    await fake.emit(_PID, "stdout", err.encode("utf-8") + b"\n")
    await _seed_process(fake, _PID, 1)  # a data frame that IS covered, for contrast
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(_HISTORY))
        assert session._rehydrated_through == 2  # both frames are inside the window
        await wait_until(lambda: any(f.get("type") == "result" for f in _frames(session)))
        # ...while the ordinary data frame beside it stayed suppressed.
        assert not any(f.get("type") == "assistant" and "n" in f for f in _frames(session))
        await session.detach()


async def test_rehydration_rejects_a_bool_last_seq(fake_claustrum, monkeypatch):
    # bool subclasses int: a daemon answering `true` must not bound the window at 1.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 1)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        real = client.reattach

        async def _bool_last_seq(process_id, from_seq=0):
            return {**(await real(process_id, from_seq)), "lastSeq": True}

        monkeypatch.setattr(client, "reattach", _bool_last_seq)
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(_HISTORY))
        assert session._rehydrated_through == 0  # suppress nothing
        await wait_until(lambda: len(_frames(session)) == 4)  # marker + 2 turns + replay
        await session.detach()


async def test_rehydration_only_renders_whitelisted_roles(fake_claustrum):
    # The role becomes the frame `type` the browser dispatches on, so an unexpected
    # role must not be able to render as a control frame.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 1)
    history = [
        {"role": "control_request", "content": "not a real turn"},
        {"role": "assistant", "content": "a real turn"},
    ]
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(history))
        frames = _frames(session)
        assert [f["type"] for f in frames] == ["system", "assistant"]
        await session.detach()


async def test_rehydration_never_suppresses_control_requests_or_stderr(fake_claustrum):
    # Fail-closed: a permission prompt raised while we were down is still unanswered,
    # so it must survive the seam. stderr isn't in the transcript either.
    fake = await fake_claustrum()
    prompt = json.dumps(
        {"type": "control_request", "request_id": "r1", "request": {"subtype": "can_use_tool"}}
    ).encode("utf-8")
    await fake.emit(_PID, "stdout", prompt + b"\n")
    await fake.emit(_PID, "stderr", b"a warning\n")
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(_HISTORY))
        assert session._rehydrated_through == 2  # both frames are inside the window
        await wait_until(lambda: [p.request_id for p in session.pending_requests] == ["r1"])
        types = await wait_until(
            lambda: [e["type"] for e in session._ring if e["type"] != "frame"] or None
        )
        assert types == ["control_request", "stderr"]
        await session.detach()


async def test_rehydration_caps_the_restored_turns(fake_claustrum):
    # An unbounded transcript must not be poured into the bounded ring.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 1)
    history = [{"role": "user", "content": f"turn {n}"} for n in range(250)]
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(history))
        frames = _frames(session)
        assert frames[0]["subtype"] == "restored 200 of 250 turns from transcript"
        assert len(frames) == 1 + hosted._REHYDRATE_MAX_TURNS
        assert frames[1]["message"]["content"] == "turn 50"  # the NEWEST 200, not the oldest
        await session.detach()


async def test_rehydration_skips_unrenderable_turns(fake_claustrum):
    # A malformed/empty transcript record must be skipped, not emitted as a blank bubble.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 1)
    history = [
        {"role": None, "content": "no role"},
        {"role": "user", "content": ""},
        {"role": "user", "content": None},
        {"role": "user", "content": "the only real turn"},
    ]
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(history))
        frames = _frames(session)
        assert len(frames) == 2  # the marker plus one renderable turn
        assert frames[1]["message"]["content"] == "the only real turn"
        await session.detach()


async def test_rehydration_without_a_usable_last_seq_suppresses_nothing(
    fake_claustrum, monkeypatch
):
    # lastSeq is untrusted daemon JSON. On an unusable cursor the safe direction is a
    # possible duplicate, never dropped output — so nothing is suppressed.
    fake = await fake_claustrum()
    await _seed_process(fake, _PID, 2)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        real = client.reattach

        async def _no_last_seq(process_id, from_seq=0):
            return {**(await real(process_id, from_seq)), "lastSeq": None}

        monkeypatch.setattr(client, "reattach", _no_last_seq)
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0, history_loader=_loader(_HISTORY))
        assert session._rehydrated_through == 0
        # marker + 2 restored turns + both replayed frames
        await wait_until(lambda: len(_frames(session)) == 5)
        await session.detach()


async def test_manager_reattach_all_rehydrates_from_the_history_resolver(fake_claustrum, tmp_path):
    # The startup sweep hands each row's transcript to reattach.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    seen: list[str] = []

    def _history_for(instance):
        seen.append(instance.claustrum_process_id)
        return _HISTORY

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client, history_for=_history_for)
        assert seen == [pid]
        session = mgr.session(pid)
        assert [f.get("message", {}).get("content") for f in _frames(session)[1:]] == [
            "add a changelog",
            "done",
        ]
        await mgr.aclose()


async def test_manager_reattach_all_survives_a_failing_history_resolver(
    fake_claustrum, tmp_path, caplog
):
    # Rehydration is a convenience layered on reattach: an unreadable transcript
    # degrades to today's empty view, it never fails the reattach.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)

    def _boom(instance):
        # Not an OSError: this runs in the startup lifespan, so ANY resolver fault —
        # a decode error, a MemoryError on an oversized transcript, a resolver bug —
        # must degrade to "no history" rather than abort startup.
        raise MemoryError("transcript too large to parse")

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
            restored = await mgr.reattach_all(client, history_for=_boom)
        assert [i.claustrum_process_id for i in restored] == [pid]
        assert mgr.get_instance(pid).status is InstanceStatus.RUNNING  # reattach still worked
        assert "could not restore the transcript" in caplog.text
        assert _frames(mgr.session(pid)) == []
        await mgr.aclose()


async def test_manager_reattach_restores_running_session(fake_claustrum, tmp_path):
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    # New generation: fresh manager + client reattaches from the persisted store.
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        restored = await mgr.reattach_all(client)
        assert [i.claustrum_process_id for i in restored] == [pid]
        inst = mgr.get_instance(pid)
        assert inst.status is InstanceStatus.RUNNING
        assert inst.project == "proj"
        assert mgr.session(pid) is not None  # a live, pumping session
        await mgr.aclose()


async def test_manager_reattach_all_survives_a_junk_persisted_cursor(fake_claustrum, tmp_path):
    """A junk ``daemon_last_seq`` on disk must not abort reattach — or the app boot.

    ``reattach_all`` re-derived the cursor from the raw record with a bare ``int()``,
    so a persisted ``"abc"`` raised ValueError. That is not a ClaustrumError, so it
    escaped both the handler here and the lifespan's in ``app.py``: clauster failed to
    start. The cursor now comes from the already-coerced instance (one coercion site),
    degrading to 0 — replay the whole retained window rather than lose the session.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    records = store.load()
    records[pid]["daemon_last_seq"] = "abc"  # e.g. a legacy import that kept it as TEXT
    store.save(records)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        restored = await mgr.reattach_all(client)  # the regression: this used to raise
        assert [i.claustrum_process_id for i in restored] == [pid]
        inst = mgr.get_instance(pid)
        assert inst.status is InstanceStatus.RUNNING
        # Pins the semantics, not just the absence of a raise: the junk cursor coerced
        # to 0, so reattach replayed the WHOLE retained window — generation 1's frame
        # comes back — rather than resuming from a guessed position.
        init = {"type": "system", "subtype": "init"}
        await wait_until(lambda: _frames(mgr.session(pid)) == [init])
        await mgr.aclose()


async def test_reattach_persist_round_trip_keeps_an_off_shape_session_uuid_on_disk(
    fake_claustrum, tmp_path
):
    """#1419: the reattach→persist boot cycle must not erase an off-shape uuid from disk.

    #1392's read-seam nulling combined with `reattach_all`'s closing `_persist` meant a
    daemon-lost row whose uuid was off-shape lost it after ONE boot — the None was written
    back over the only value an operator could have repaired. The bytes must now survive the
    round trip verbatim, so the record still holds something to fix by hand.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    bad = "--dangerously-skip-permissions"
    old_id = "01GONEPROCESS00000000000"
    store.save({old_id: {"project": "proj", "label": "hosted:proj", "claude_session_uuid": bad}})
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)  # daemon-lost → CRASHED, then _persist writes back
        assert mgr.get_instance(old_id).status is InstanceStatus.CRASHED
        await mgr.aclose()
    # The regression: this used to read None. The off-shape bytes are still on disk.
    assert store.load()[old_id]["claude_session_uuid"] == bad


def test_record_projects_instance_id():
    """``_record`` includes ``instance_id`` so a save doesn't drop it (#841)."""
    inst = RemoteControlInstance(
        project="proj", label="hosted:proj", channel="hosted", claustrum_process_id=_PID
    )
    record = HostedManager._record(inst, parked=())
    assert record["instance_id"] == inst.instance_id


def test_instance_from_record_restores_persisted_instance_id():
    """A persisted ``instance_id`` is restored onto the rebuilt row (#841).

    Guards the exact regression: pre-#841, ``_instance_from_record`` never set
    ``instance_id``, so the model's ``default_factory`` minted a fresh one on every
    restart and a client's cached id 404'd.
    """
    persisted_iid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    inst = HostedManager._instance_from_record(
        _PID, {"project": "proj", "label": "hosted:proj", "instance_id": persisted_iid}
    )
    assert inst.instance_id == persisted_iid


def test_instance_from_record_without_instance_id_mints_a_fresh_one():
    """Backward compat: a record with no ``instance_id`` (older save, or a
    pre-migration DB row) still loads — the model's ``default_factory`` mints a
    fresh id exactly as it did before #841, never a crash or a blank id.
    """
    inst = HostedManager._instance_from_record(_PID, {"project": "proj", "label": "hosted:proj"})
    assert inst.instance_id  # minted, non-empty
    assert inst.instance_id != "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


@pytest.mark.parametrize(
    "junk",
    [
        "abc",  # ValueError: invalid literal for int()
        {"x": 1},  # TypeError: int() argument must be a string...
        [1, 2],  # TypeError
        float("nan"),  # ValueError: cannot convert float NaN to integer
        float("inf"),  # OverflowError: cannot convert float infinity to integer
        True,  # bool subclasses int; `true` would read as seq 1 and SKIP frame 1
        -5,  # a negative cursor makes _note_replay_gap report a fabricated eviction
        "-5",
    ],
)
def test_instance_from_record_tolerates_junk_daemon_last_seq(junk):
    """A junk ``daemon_last_seq`` in ``hosted_state.json`` degrades to 0, never raises.

    This covers ``_instance_from_record``'s handling of that ONE field of the on-disk
    record map; its other persisted fields are covered by the ValidationError guard
    exercised below (#1343). Coercing the cursor here rather than leaning on that
    guard is what keeps a junk cursor from costing the row the REST of its metadata.
    The bare ``int(...)`` was not total:
    each value below aborted the whole reattach on restart with a different exception.
    0 means "replay from the start of the retained window" — the fail-visible
    direction, versus the session silently vanishing.
    """
    inst = HostedManager._instance_from_record(
        _PID, {"project": "proj", "label": "hosted:proj", "daemon_last_seq": junk}
    )
    assert inst.daemon_last_seq == 0


def test_instance_from_record_keeps_a_valid_daemon_last_seq():
    # The guard must not flatten a real cursor: an int and its digit-string form both
    # survive, so a legitimate reattach still resumes where it left off.
    for value, expected in ((42, 42), ("42", 42), (None, 0), (0, 0)):
        inst = HostedManager._instance_from_record(
            _PID, {"project": "proj", "label": "hosted:proj", "daemon_last_seq": value}
        )
        assert inst.daemon_last_seq == expected


# -- #1343: a record the model rejects degrades its own row, not the whole boot ----


#: Records whose value is well-formed JSON but the wrong type for the model. Each is a
#: value a hand-edited (or partially-written) ``hosted_state.json`` can hold.
_REJECTED_RECORDS = [
    pytest.param({"project": {}}, id="project-not-a-string"),
    pytest.param({"label": 7}, id="label-not-a-string"),
    pytest.param({"permission_mode": "nope"}, id="permission-mode-not-in-the-literal"),
    # NB agent_pid, agent_proc_start, agent_start_ticks and claude_session_uuid are
    # deliberately NOT here: all four are coerced by the SAME helper on both mapping paths (a
    # junk value → None), so none raises a ValidationError or triggers degradation. Their
    # tolerance is pinned by the four `..._never_reaches_the_model_on_either_path` tests
    # below. claude_session_uuid joined the family in #1380, agent_start_ticks in #1404.
]


def test_a_junk_agent_pid_never_reaches_the_model_on_either_path():
    """``agent_pid`` is coerced identically by both mappings, so they cannot disagree.

    Defense in depth rather than a second guard for its own sake. Pydantic's lax
    coercion accepts ``true`` as pid **1** — init on every POSIX host — and ``"4242"``
    as 4242, while the salvage takes plain ints only. Left asymmetric, a record that
    degraded for an unrelated reason would drop a pid the healthy path would have kept,
    and ``_persist`` would then write that loss to disk — costing ``_is_orphan`` the
    only evidence it has.
    """
    for junk in ("4242", True, 4242.0, {}):
        record = {"project": "proj", "label": "hosted:proj", "agent_pid": junk}
        assert HostedManager._row_from_record(_PID, record).agent_pid is None
        assert HostedManager._degraded_row(_PID, record).agent_pid is None
    kept = {"project": "proj", "label": "hosted:proj", "agent_pid": 4242}
    assert HostedManager._row_from_record(_PID, kept).agent_pid == 4242
    assert HostedManager._degraded_row(_PID, kept).agent_pid == 4242


def test_a_junk_agent_proc_start_never_reaches_the_model_on_either_path():
    """The twin of the pid test — the other half of the orphan-recovery evidence pair.

    Left asymmetric (the healthy path handing the raw value to pydantic, the salvage using
    `_as_proc_start`), a record degrading on an unrelated field would drop a numeric-string
    proc_start that the healthy path would keep as a float — and `_persist` writes that loss
    to disk, costing `_is_orphan` the second input it needs. `true` → `1.0` is the float twin
    of the pid-1 case.
    """
    for junk in ("1234.5", True, {}):
        record = {"project": "proj", "label": "hosted:proj", "agent_proc_start": junk}
        assert HostedManager._row_from_record(_PID, record).agent_proc_start is None
        assert HostedManager._degraded_row(_PID, record).agent_proc_start is None
    kept = {"project": "proj", "label": "hosted:proj", "agent_proc_start": 1234.5}
    assert HostedManager._row_from_record(_PID, kept).agent_proc_start == 1234.5
    assert HostedManager._degraded_row(_PID, kept).agent_proc_start == 1234.5


def test_a_junk_agent_start_ticks_never_reaches_the_model_on_either_path():
    """The fourth of the family — the drift-immune half of the orphan-recovery pair (#1404).

    Same asymmetry hazard as its three siblings: pydantic's lax coercion accepts ``true`` as
    tick count 1 and ``"770579"`` as 770579, while the salvage takes plain non-negative ints
    only. Left asymmetric, a record that degraded for an unrelated reason would drop ticks
    the healthy path kept, ``_persist`` would write that loss, and the row would silently
    fall back to the drifting epoch-only compare this field exists to end.

    A negative count is refused too, which has no ``_as_pid`` equivalent: field 22 of
    ``/proc/<pid>/stat`` counts ticks since boot and cannot be negative, so such a value can
    only be hand-edited. Keeping it would make every future tick compare fail and refuse
    every kill; dropping it lets the row fall back to the epoch it still has.
    """
    for junk in ("770579", True, 770579.0, {}, -1, 2**63, 10**400):
        record = {"project": "proj", "label": "hosted:proj", "agent_start_ticks": junk}
        assert HostedManager._row_from_record(_PID, record).agent_start_ticks is None
        assert HostedManager._degraded_row(_PID, record).agent_start_ticks is None
    kept = {"project": "proj", "label": "hosted:proj", "agent_start_ticks": 770579}
    assert HostedManager._row_from_record(_PID, kept).agent_start_ticks == 770579
    assert HostedManager._degraded_row(_PID, kept).agent_start_ticks == 770579
    # Zero is a legitimate count (a process started in the boot's first tick), so the
    # non-negative test must not be written as truthiness.
    zero = {"project": "proj", "label": "hosted:proj", "agent_start_ticks": 0}
    assert HostedManager._row_from_record(_PID, zero).agent_start_ticks == 0
    assert HostedManager._degraded_row(_PID, zero).agent_start_ticks == 0
    # The top of the range is the INTEGER column's limit, not a guess at a plausible uptime:
    # a tighter cap would discard real counts on a long-uptime host, which is exactly where
    # the drift this field defends against has accumulated most.
    big = {"project": "proj", "label": "hosted:proj", "agent_start_ticks": 2**63 - 1}
    assert HostedManager._row_from_record(_PID, big).agent_start_ticks == 2**63 - 1
    assert HostedManager._degraded_row(_PID, big).agent_start_ticks == 2**63 - 1


def test_an_empty_or_non_string_claude_session_uuid_coerces_to_none_on_either_path():
    """The empty/non-string half of the #1380 symmetry, kept unchanged by #1419.

    The salvage always normalized `""` away while the healthy path handed the raw value to
    pydantic, which accepts `""` for a `str | None` field. An empty uuid is `not None`, so it
    latched `HostedSession._capture_session_uuid` shut and the real id from the replayed init
    frame was discarded for the process lifetime — taking `--resume` with it. Left
    asymmetric, a record degrading on an unrelated field would ALSO drop a uuid the healthy
    path kept, and `_persist` writes that loss to disk (#1380). #1419 KEEPS an off-shape
    *non-empty* string (see the test below), but the empty-string and non-`str` cases must
    still coerce to None on BOTH paths — and a None uuid is not usable.
    """
    for junk in ("", ["not-a-uuid"], 7, True, {}):
        record = {"project": "proj", "label": "hosted:proj", "claude_session_uuid": junk}
        healthy = HostedManager._row_from_record(_PID, record)
        degraded = HostedManager._degraded_row(_PID, record)
        assert healthy.claude_session_uuid is None
        assert degraded.claude_session_uuid is None
        assert healthy.claude_session_uuid_usable is False
        assert degraded.claude_session_uuid_usable is False
    uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    kept = {"project": "proj", "label": "hosted:proj", "claude_session_uuid": uuid}
    assert HostedManager._row_from_record(_PID, kept).claude_session_uuid == uuid
    assert HostedManager._degraded_row(_PID, kept).claude_session_uuid == uuid
    assert HostedManager._row_from_record(_PID, kept).claude_session_uuid_usable is True


def test_an_off_shape_persisted_session_uuid_is_kept_but_not_usable_and_never_reaches_argv():
    """#1419: keep the off-shape bytes on the record; refuse them at the executing seam.

    #1392 dropped every string that failed the shape check at the persisted read, and
    `reattach_all` ends in `_persist`, which wrote the None back — a daemon-lost row lost
    the one thing an operator could repair by hand. #1419 reverses the read-seam nulling:
    the bytes survive in the model (both mapping paths agree, exactly as they do for the
    empty string), `claude_session_uuid_usable` reports them as NOT usable, and
    `build_hosted_argv` still raises rather than putting a flag-shaped token next to
    `--resume` (invariant 2). The record is reachable without code execution (an
    `ops restore` from a tampered backup), which is what makes it an untrusted input.
    """
    for junk in ("--dangerously-skip-permissions", "-p", "--", "a b", "a/b", "x" * 65):
        record = {"project": "proj", "label": "hosted:proj", "claude_session_uuid": junk}
        healthy = HostedManager._row_from_record(_PID, record)
        degraded = HostedManager._degraded_row(_PID, record)
        # Kept verbatim on BOTH paths — the operator has something to repair.
        assert healthy.claude_session_uuid == junk
        assert degraded.claude_session_uuid == junk
        # ...but reported as unusable, so the dashboard hides Resume for it.
        assert healthy.claude_session_uuid_usable is False
        assert degraded.claude_session_uuid_usable is False
        # ...and it can never become an argv token: the executing seam raises.
        with pytest.raises(HostedSessionError, match="unusable resume session id"):
            build_hosted_argv(_BIN, permission_mode="default", resume_uuid=junk)
    # ...and the shape a live session actually carries still round-trips untouched and usable.
    uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    kept = {"project": "proj", "label": "hosted:proj", "claude_session_uuid": uuid}
    assert HostedManager._row_from_record(_PID, kept).claude_session_uuid == uuid
    assert HostedManager._degraded_row(_PID, kept).claude_session_uuid == uuid
    assert HostedManager._row_from_record(_PID, kept).claude_session_uuid_usable is True


def test_a_kept_but_unusable_session_uuid_is_logged_without_its_bytes(caplog) -> None:
    """#1419: keeping the off-shape bytes must not make the read seam silent.

    The dashboard chip is one report; a log-scraping operator needs the other. The line
    names the shape and the length only (`_refused_uuid_shape`), never the value, so the
    trace obeys invariant 4 the same way the refusal branch does. A usable id logs nothing.
    """
    record = {"project": "proj", "label": "hosted:proj"}
    junk = "--dangerously-skip-permissions"
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        row = HostedManager._row_from_record(_PID, {**record, "claude_session_uuid": junk})
    assert row.claude_session_uuid == junk  # still kept
    assert "keeping an unusable claude_session_uuid" in caplog.text
    assert junk not in caplog.text  # shape and length only, never the bytes

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._row_from_record(
            _PID, {**record, "claude_session_uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"}
        )
    assert caplog.text == ""


def test_a_refused_claude_session_uuid_is_named_not_typed_in_the_log(caplog) -> None:
    """`_as_session_uuid` is the one member of the family whose message branches.

    An empty string IS a `str`, so logging a bare type name would read as a type complaint
    about the one shape this helper exists for -- an operator grepping for a non-string uuid
    could not tell the two apart. `_restore_instance_id` draws the same distinction and pins
    it with a test; without one here, a later edit could collapse the branch back to
    `type(value).__name__` and nothing would fail.
    """
    record = {"project": "proj", "label": "hosted:proj"}
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._row_from_record(_PID, {**record, "claude_session_uuid": ""})
    assert "empty string" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._row_from_record(_PID, {**record, "claude_session_uuid": 7})
    # `: int;` not `(int)`: the shape follows a colon, because this helper's answer for a
    # string carries its own comma and would otherwise nest a parenthesis inside one.
    assert ": int;" in caplog.text and "empty string" not in caplog.text

    # An off-shape NON-EMPTY string is now KEPT at the read seam (#1419). The read still
    # logs one line so the server holds a trace, but that line describes the value by SHAPE
    # AND LENGTH only, exactly as the argv-seam refusal in `build_hosted_argv` does, and
    # never by its bytes (#1392, CodeQL "clear-text logging of sensitive information"). A
    # session id is exactly the class `redact.py` masks, and the day this refusal fires on a
    # real id is the day claude changed its format -- so a sanitized or truncated copy would
    # not be a redaction, only a shorter leak. The length is safe and is what tells the
    # operator whether the record holds a truncated id or something else entirely.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        kept = HostedManager._row_from_record(_PID, {**record, "claude_session_uuid": "--rm\n-rf"})
    assert kept.claude_session_uuid == "--rm\n-rf"  # kept, not dropped
    assert "keeping an unusable claude_session_uuid" in caplog.text  # ...with a trace...
    assert "malformed, 8 chars" in caplog.text  # ...that names the shape and length...
    assert "--rm" not in caplog.text and "\\n-rf" not in caplog.text  # ...never the bytes
    with pytest.raises(HostedSessionError, match="unusable resume session id") as exc:
        build_hosted_argv(_BIN, permission_mode="default", resume_uuid="--rm\n-rf")
    assert "malformed, 8 chars" in str(exc.value)
    assert "--rm" not in str(exc.value)  # not verbatim...
    assert "\\n-rf" not in str(exc.value)  # ...and not repr-escaped either

    # Same for a secret-shaped value, which must not appear even in its MASKED form: the
    # mask is applied by `sanitize_line`, which strips ANSI and masks ids it recognises --
    # it is not a promise about a token whose format has just changed.
    secret = "-ghp_" + "a" * 36  # leading dash: fails the shape, so it IS described
    with pytest.raises(HostedSessionError, match="unusable resume session id") as exc:
        build_hosted_argv(_BIN, permission_mode="default", resume_uuid=secret)
    assert f"malformed, {len(secret)} chars" in str(exc.value)
    assert secret not in str(exc.value)
    assert "ghp_" not in str(exc.value)
    assert "<redacted>" not in str(exc.value)  # nothing to redact -- nothing was copied

    # ...and a legitimate (real-shape) uuid says nothing at all.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._row_from_record(
            _PID, {**record, "claude_session_uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"}
        )
    assert "claude_session_uuid" not in caplog.text


def test_unique_instance_id_keeps_the_first_and_mints_for_a_duplicate(caplog) -> None:
    """`_restore_instance_id` type-checks an id but cannot check uniqueness (#1381).

    It sees one record at a time; uniqueness is a property of the whole file. Two records
    sharing an `instance_id` both restored it, and `_key_for` returns the FIRST scan match --
    so a client that cached the id could be handed the wrong session, and every lifecycle
    call keyed by it (stop, kill, resume, input) would land there. Silently, since "first" is
    the insertion order of a file the operator hand-edited.
    """
    shared = "11111111-2222-4333-8444-555555555555"
    first = HostedManager._row_from_record("pid-a", {"instance_id": shared})
    second = HostedManager._row_from_record("pid-b", {"instance_id": shared})
    assert first.instance_id == second.instance_id  # the collision the file really holds

    seen: set[str] = set()
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._unique_instance_id(first, seen)
        HostedManager._unique_instance_id(second, seen)

    assert first.instance_id == shared  # keep-first: a cached client handle still resolves
    assert second.instance_id != shared
    assert second.instance_id  # ...and it is a real id, not blank
    assert "already in use" in caplog.text
    assert shared not in caplog.text  # the hand-edited value is never echoed


def test_unique_instance_id_covers_the_process_id_namespace_too() -> None:
    # `_key_for` tries the registry KEYS first and only then scans instance_ids, so an
    # instance_id equal to ANOTHER row's claustrum_process_id misroutes exactly like a
    # duplicate instance_id -- checking ids against ids alone leaves that half open.
    keys = ["pid-a", "pid-b"]
    row = HostedManager._row_from_record("pid-b", {"instance_id": "pid-a"})
    HostedManager._unique_instance_id(row, set(), keys)
    assert row.instance_id != "pid-a"

    # ...but a row whose instance_id is its OWN key is harmless -- `_key_for` returns that
    # same row either way -- so it must be left alone rather than churned on every boot.
    same = HostedManager._row_from_record("pid-a", {"instance_id": "pid-a"})
    HostedManager._unique_instance_id(same, set(), keys)
    assert same.instance_id == "pid-a"


async def test_reattach_all_breaks_an_instance_id_collision(fake_claustrum, tmp_path) -> None:
    # End to end: the collision must not survive into the registry, because that is where
    # `_key_for` reads it. Both rows still reattach -- reattach binds by
    # claustrum_process_id, so only the cached handle is lost, never the session.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    shared = "11111111-2222-4333-8444-555555555555"
    # Both sessions in ONE generation: `aclose` persists the manager's whole registry, so two
    # separate generations would leave only the second row on disk.
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        for _ in range(2):
            inst = await mgr.spawn(
                client,
                project="proj",
                label="hosted:proj",
                cwd="/tmp/proj",
                claude_binary=_BIN,
                permission_mode="acceptEdits",
            )
            pid = inst.claustrum_process_id
            await fake.emit(pid, "stdout", b'{"type":"system","subtype":"init"}\n')
            await wait_until(lambda p=pid: mgr.get_instance(p).daemon_last_seq > 0)
        await mgr.aclose()

    records = store.load()
    assert len(records) == 2
    first_pid = next(iter(records))
    for fields in records.values():
        fields["instance_id"] = shared
    store.save(records)

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        instances = await mgr.reattach_all(client)
        ids = [inst.instance_id for inst in instances]
        assert len(ids) == 2
        assert len(set(ids)) == 2  # no duplicate reached the registry
        # Keep-FIRST specifically, not just "one of them kept it": the earlier record is the
        # one a client may already have cached, so it is the one that must still resolve.
        assert mgr._key_for(shared) == first_pid
        await mgr.aclose()

    # ...and the repair is durable. `reattach_all` ends in a `_persist`, so the next boot
    # does not have to redo it -- and would not warn again.
    assert len({fields["instance_id"] for fields in store.load().values()}) == 2


async def test_reattach_all_twice_does_not_churn_instance_ids(fake_claustrum, tmp_path) -> None:
    # `seen_instance_ids` is seeded from the live registry so a second pass cannot mint an id
    # belonging to a row it is not touching -- but it must EXCLUDE the rows these records are
    # about to replace. Seeded naively, a re-run finds every row's own id already in `seen`,
    # re-mints all of them, warns a false collision each time, and persists the churn --
    # destroying exactly the cached client handles the keep-first rule exists to protect.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    await _spawn_gen1(fake, store)

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        first = [inst.instance_id for inst in await mgr.reattach_all(client)]
        second = [inst.instance_id for inst in await mgr.reattach_all(client)]
        await mgr.aclose()

    assert first == second  # stable across passes, not re-minted


@pytest.mark.parametrize("junk", _REJECTED_RECORDS)
def test_instance_from_record_tolerates_a_record_the_model_rejects(junk):
    """A persisted value pydantic refuses degrades the row instead of raising (#1343).

    ``ValidationError`` is not a ``ClaustrumError``, so pre-fix it escaped both
    ``reattach_all``'s per-session handler and the lifespan's in ``app.py`` — one
    corrupt record failed clauster's whole boot. The first assertion is the
    reproducer: it pins that the raw mapping really does still reject the value, so
    the second assertion cannot pass vacuously if the fixture stops being junk.
    """
    record = {"project": "proj", "label": "hosted:proj", **junk}
    with pytest.raises(ValidationError):
        HostedManager._row_from_record(_PID, record)

    inst = HostedManager._instance_from_record(_PID, record)
    assert inst.claustrum_process_id == _PID  # still reattachable — that is the point
    assert inst.channel == "hosted"


#: A record where every field is usable except ``project``. Low-entropy placeholder
#: values throughout — a fixture is scanned by gitleaks like any other committed line.
_ONE_BAD_FIELD = {
    "project": {},  # the only value the model rejects
    "label": "hosted:proj",
    "permission_mode": "acceptEdits",
    "claude_session_uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
    "daemon_last_seq": 12,
    "hosted_log_path": "/tmp/proj/hosted.log",
    "agent_pid": 4242,
    "agent_proc_start": 1234.5,
    "agent_start_ticks": 770579,
    "started_at": "2026-08-30T10:00:00",
    "intentional_stop": True,
    "instance_id": "11111111-2222-4333-8444-555555555555",
}


def test_degraded_row_salvages_every_field_the_model_did_not_reject():
    """Only the rejected value is reset; the other eleven survive.

    Not cosmetic. ``reattach_all`` ends in a ``_persist`` that rewrites the record from
    this row, so a wholesale default would DESTROY the recoverable fields on the first
    boot after corruption — turning a repairable state file into an unrepairable one,
    the opposite of fail-visible. ``agent_pid``/``agent_proc_start``/``agent_start_ticks``
    matter twice over: they are the only evidence ``_is_orphan`` has (see the CL-8 test
    below), and without the ticks the other two drift (#1404).
    """
    inst = HostedManager._instance_from_record(_PID, _ONE_BAD_FIELD)
    assert inst.project == ""  # the rejected field, and only it, falls back
    assert inst.label == "hosted:proj"
    assert inst.permission_mode == "acceptEdits"
    assert inst.claude_session_uuid == "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    assert inst.daemon_last_seq == 12
    assert inst.hosted_log_path == Path("/tmp/proj/hosted.log")
    assert inst.agent_pid == 4242
    assert inst.agent_proc_start == 1234.5
    assert inst.agent_start_ticks == 770579
    assert inst.started_at == datetime(2026, 8, 30, 10, 0)
    assert inst.intentional_stop is True
    assert inst.instance_id == "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize(
    ("field", "junk", "expected"),
    [
        ("agent_pid", True, None),  # bool subclasses int — a persisted `true` is not pid 1
        ("agent_pid", 1.5, None),
        ("agent_proc_start", True, None),
        ("agent_proc_start", 10**400, None),  # int too large for a float
        ("agent_start_ticks", True, None),  # bool subclasses int, as for agent_pid
        ("agent_start_ticks", -1, None),  # ticks since boot are never negative
        ("agent_start_ticks", 2**63, None),  # past the INTEGER column: OverflowError on write
        ("claude_session_uuid", ["not-a-uuid"], None),
        ("hosted_log_path", 7, None),
        ("permission_mode", "nope", "default"),
        ("permission_mode", {}, "default"),  # unhashable: `in frozenset` would raise
        ("started_at", "not-a-date", None),
        ("instance_id", "", None),  # falsy: a fresh id is minted instead
    ],
)
def test_degraded_row_drops_a_value_it_cannot_type_check(field, junk, expected):
    # The salvage is a type test per field, never a pass-through: a second junk value
    # alongside the rejecting one is dropped rather than smuggled onto the model by
    # an unvalidated assignment. Each expected value is the field's own model default,
    # spelled out per case so a regression cannot hide behind a disjunction.
    inst = HostedManager._instance_from_record(_PID, {**_ONE_BAD_FIELD, field: junk})
    if field == "instance_id":
        assert isinstance(inst.instance_id, str) and inst.instance_id
        assert inst.instance_id != _ONE_BAD_FIELD["instance_id"]
        return
    assert getattr(inst, field) == expected


@pytest.mark.parametrize(
    "record",
    [
        pytest.param({"permission_mode": {}}, id="unhashable-permission-mode"),
        pytest.param({"permission_mode": ["acceptEdits"]}, id="unhashable-mode-list"),
        pytest.param({"agent_proc_start": 10**400}, id="proc-start-overflows-a-float"),
        pytest.param({"agent_proc_start": -(10**400)}, id="proc-start-underflows-a-float"),
    ],
)
def test_degraded_row_cannot_raise_on_the_values_that_bypass_validation_error(record):
    """The salvage must not reopen the escape it exists to close.

    Two coercions in the salvage are not ``isinstance`` tests and can raise on a value
    pydantic would merely reject: ``value in frozenset`` HASHES its operand
    (``TypeError: unhashable type``) and ``float()`` overflows on a large int
    (``OverflowError``). Neither is a ``ValidationError``, so neither is caught by
    ``_instance_from_record``, ``reattach_all`` or the lifespan — a record holding one
    would fail clauster's boot exactly as #1343 describes.
    """
    inst = HostedManager._instance_from_record(_PID, {**_ONE_BAD_FIELD, **record})
    assert inst.claustrum_process_id == _PID


def test_degraded_row_defaults_unusable_display_strings():
    # Both required strings are junk, so both fall back — the label to the same
    # `hosted:<pid prefix>` default the healthy mapping uses.
    inst = HostedManager._instance_from_record(_PID, {"project": {}, "label": 7})
    assert inst.project == ""
    assert inst.label == f"hosted:{_PID[:8]}"


def test_degraded_row_carries_the_reason_on_the_row():
    # The journal warning is for whoever tails logs; error_detail is the same fact for
    # whoever is looking at the dashboard. Degrading has to be visible on both.
    inst = HostedManager._instance_from_record(_PID, {"project": {}, "label": "hosted:proj"})
    assert "unreadable" in (inst.error_detail or "")


def test_instance_from_record_logs_the_degradation(caplog):
    """Degrading must be visible, never silent (invariant 1).

    The warning names the process id and the offending field so an operator can find
    the row, and carries pydantic's error CODE rather than the rejected value — a log
    file is not a redacted surface, so the value must not travel into it.
    """
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        HostedManager._instance_from_record(
            _PID, {"project": {"placeholder-key": "placeholder-value"}, "label": "hosted:proj"}
        )
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert _PID in message
    assert "project" in message
    assert "unreadable" in message
    assert "placeholder-value" not in message  # the rejected value never reaches the log


def test_instance_from_record_ignores_a_non_string_instance_id(caplog):
    """A non-string ``instance_id`` is dropped — and said out loud, not dropped silently.

    The mapper sets this one AFTER construction, so pydantic never sees it (the model
    does not enable ``validate_assignment``) — the ValidationError guard cannot catch it
    and a hand-edited record would otherwise put a non-string key in the registry.
    Dropping it costs a client its cached id (#841), so it warrants a warning of its own.
    """
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        inst = HostedManager._instance_from_record(
            _PID, {"project": "proj", "label": "hosted:proj", "instance_id": {"x": 1}}
        )
    assert isinstance(inst.instance_id, str) and inst.instance_id
    message = caplog.records[0].getMessage()
    assert _PID in message
    assert "dict" in message  # the TYPE, never the value


async def test_manager_reattach_survives_one_unreadable_record(fake_claustrum, tmp_path):
    """A corrupt record must not orphan the live session it belongs to, nor its peers.

    The end-to-end shape of #1343: generation 1 spawns a real session, the persisted
    record is then hand-corrupted, and generation 2 still reattaches it — pre-fix
    ``reattach_all`` raised ``ValidationError`` out of the loop, so neither this
    session nor any other was reattached and the daemon-owned agent was orphaned.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    records = store.load()
    persisted_iid = records[pid]["instance_id"]
    records[pid]["label"] = 7  # what a hand-edited state file can hold
    records["01GONEPROCESS00000000000"] = {"project": "proj", "label": "hosted:b"}
    store.save(records)

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.session(pid) is not None  # reattached despite the corrupt field
        assert mgr.get_instance(pid).status is not InstanceStatus.CRASHED
        # The healthy neighbour was processed too — one bad record is not global.
        assert mgr.get_instance("01GONEPROCESS00000000000") is not None
        await mgr.aclose()

    # `reattach_all` persists, so the file is rewritten from the degraded row. Only
    # the field that was junk may have changed — anything else being reset here would
    # mean the first boot after corruption destroyed a recoverable value.
    rewritten = store.load()[pid]
    assert rewritten["label"] == f"hosted:{pid[:8]}"  # the junk one, reset to its default
    assert rewritten["project"] == "proj"
    assert rewritten["permission_mode"] == "acceptEdits"
    assert rewritten["instance_id"] == persisted_iid
    assert rewritten["daemon_last_seq"] >= 1  # the replay cursor survived intact


async def test_manager_reattach_degraded_row_can_still_be_an_orphan(
    fake_claustrum, tmp_path, monkeypatch
):
    """A degraded row keeps the CL-8 orphan evidence, so Kill stays reachable.

    ``_is_orphan`` has only ``agent_pid`` + ``agent_proc_start`` to go on. If the
    salvage dropped them, a survivor of a daemon restart would be filed as "session
    lost" and ``forget`` — which refuses only for ``is_orphan`` rows — would then throw
    away clauster's last record of a live ``claude`` process.

    This row is BOTH an orphan and project-less: the per-field salvage keeps the pid
    evidence while a model-rejected ``project`` falls back to empty. It used to be told
    "Resume to recover", which #1381 showed was a promise nothing could keep — the
    dashboard does not render Resume for such a row and the route answers 409. The detail
    now names only the action that works, so the assertion below is the corrected one.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    monkeypatch.setattr(
        hosted.procutil, "is_killable_hosted", lambda pid, start, *, start_ticks, boot_id: True
    )
    store.save(
        {
            "01GONEPROCESS00000000000": {
                "project": {},  # rejected by the model → degraded row
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1234.5,
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance("01GONEPROCESS00000000000")
        assert inst.status is InstanceStatus.CRASHED  # the daemon doesn't know it
        assert inst.is_orphan is True  # ...but the pid evidence survived the degrade
        assert inst.project == ""  # the shape: orphan AND project-less at once
        assert "Kill to clean up" in (inst.error_detail or "")
        assert "Resume" not in (inst.error_detail or "")  # never offered where it cannot work


async def test_manager_reattach_orphan_without_a_usable_uuid_does_not_offer_resume(
    fake_claustrum, tmp_path, monkeypatch
):
    """The twin of the test above, for the OTHER half of the dashboard's Resume gate.

    The dashboard renders Resume on ``claude_session_uuid_usable && project`` (dashboard.html),
    but the orphan detail tested only ``project`` -- so a row that kept its project and
    carries an unusable uuid was told "Resume to recover" beside a button that is not rendered
    and an endpoint that answers 409. #1381 fixed exactly that mismatch for the project half;
    #1419 keeps an off-shape uuid on the record (rather than #1392's drop) and gates the
    detail on SHAPE via ``is_session_uuid``, which is what makes the remaining half worth
    closing: the bytes survive for repair, but the orphan detail names only Kill.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    monkeypatch.setattr(
        hosted.procutil, "is_killable_hosted", lambda pid, start, *, start_ticks, boot_id: True
    )
    store.save(
        {
            "01GONEPROCESS00000000000": {
                "project": "proj",  # kept -- this row degrades on the uuid instead
                "label": "hosted:proj",
                "claude_session_uuid": "--dangerously-skip-permissions",
                "agent_pid": 4242,
                "agent_proc_start": 1234.5,
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance("01GONEPROCESS00000000000")
        assert inst.is_orphan is True
        assert inst.project == "proj"  # the half that survived
        # The uuid is KEPT for repair (#1419), not dropped...
        assert inst.claude_session_uuid == "--dangerously-skip-permissions"
        assert inst.claude_session_uuid_usable is False  # ...but it is not usable...
        # ...so the orphan detail names only Kill, never Resume.
        assert "Kill to clean up" in (inst.error_detail or "")
        assert "Resume" not in (inst.error_detail or "")


async def test_manager_reattach_heals_a_boot_id_less_orphan(fake_claustrum, tmp_path, monkeypatch):
    # #1401: a pre-#1401 orphan row (agent ticks, no boot id) that reattach judges a live orphan
    # in THIS boot gets its boot id stamped — the hosted twin of the bridge poll's self-heal — so
    # it gains the cross-boot defense across the next restart. A row that already carries a boot
    # id is left untouched. Gated on the ticks and drift-prone (Linux) inside reattach_all.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    monkeypatch.setattr(
        hosted.procutil, "is_killable_hosted", lambda pid, start, *, start_ticks, boot_id: True
    )
    monkeypatch.setattr(hosted.procutil, "start_time_is_drift_prone", lambda: True)
    monkeypatch.setattr(hosted.procutil, "proc_boot_id", lambda: "live-boot")
    store.save(
        {
            "01LEGACYPROCESS000000000": {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1234.5,
                "agent_start_ticks": 770579,
                # no agent_boot_id — a pre-#1401 row
            },
            "01STAMPEDPROCESS00000000": {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4343,
                "agent_proc_start": 2345.6,
                "agent_start_ticks": 880680,
                "agent_boot_id": "recorded-boot",  # already stamped -> preserved, not re-healed
            },
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.get_instance("01LEGACYPROCESS000000000").agent_boot_id == "live-boot"
        assert mgr.get_instance("01STAMPEDPROCESS00000000").agent_boot_id == "recorded-boot"
    # The heal is persisted, so the next restart carries the cross-boot defense.
    reloaded = store.load()
    assert reloaded["01LEGACYPROCESS000000000"]["agent_boot_id"] == "live-boot"
    assert reloaded["01STAMPEDPROCESS00000000"]["agent_boot_id"] == "recorded-boot"


async def test_manager_reattach_does_not_stamp_a_boot_id_on_an_empty_live_read(
    fake_claustrum, tmp_path, monkeypatch
):
    # hosted.py 1508->1523: the heal reads the live boot id off /proc, but a transient empty
    # read (`proc_boot_id()` -> "") must leave `agent_boot_id` None rather than stamping a falsy
    # id — the row keeps its ticks-plus-coarse-epoch defense until a real read heals it. The
    # falsy arm of the `if healed := ...` walrus, paired with the stamping test above.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    monkeypatch.setattr(
        hosted.procutil, "is_killable_hosted", lambda pid, start, *, start_ticks, boot_id: True
    )
    monkeypatch.setattr(hosted.procutil, "start_time_is_drift_prone", lambda: True)
    boot_reads: list[int] = []

    def _empty_boot_read() -> str:
        # Record the call so the assertion below can tell the target world (the walrus at
        # hosted.py:1508 evaluated and returned falsy) from a heal gate that never ran at all.
        boot_reads.append(1)
        return ""

    monkeypatch.setattr(hosted.procutil, "proc_boot_id", _empty_boot_read)  # transient empty read
    store.save(
        {
            "01LEGACYPROCESS000000000": {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1234.5,
                "agent_start_ticks": 770579,
                # no agent_boot_id — a pre-#1401 row the heal would stamp on a real read
            },
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance("01LEGACYPROCESS000000000")
        assert inst.is_orphan is True  # a live orphan — the heal gate was reached
        assert boot_reads  # the walrus at 1508 read the live boot id (the target branch ran)
        assert inst.agent_boot_id is None  # ...but an empty read never stamped a falsy id
    # And the non-stamp is durable: the row still carries no boot id after the closing persist.
    assert store.load()["01LEGACYPROCESS000000000"].get("agent_boot_id") is None


@pytest.mark.parametrize(
    "bad_uuid",
    ["", ["not-a-uuid"], "--dangerously-skip-permissions"],
    ids=["empty-string", "not-a-string", "flag-shaped"],
)
async def test_manager_reattach_never_takes_the_session_uuid_from_the_raw_record(
    fake_claustrum, tmp_path, bad_uuid
):
    """A junk or off-shape persisted uuid must not latch the live session shut.

    ``reattach_all`` used to read ``claude_session_uuid`` straight out of the record,
    bypassing the mapper's type check and the model alike (assignments are
    unvalidated). A truthy non-string then latched ``_capture_session_uuid`` shut — the
    real id from the replayed init frame was discarded for the process lifetime — and
    reached ``build_hosted_argv``'s ``--resume``, i.e. a rejected persisted value in
    spawn argv. The seam now pre-sets the session uuid only when the persisted value is a
    usable session id (``is_session_uuid``), so for every shape below the latch stays OPEN
    and a found-daemon row re-latches the real id from its replayed init frame.

    Parametrized over the empty string too (#1380): mechanically all three now traverse
    identical code, but ``""`` is the shape that ACTUALLY latched the healthy path shut
    (pydantic accepts it for a ``str | None`` field, so it never degraded the row), and this
    is the only end-to-end pin of the whole pipeline — record, reattach, latch, init frame,
    persist.

    ``--dangerously-skip-permissions`` is the #1392 shape: a *string*, so #1380's type check
    let it through, and flag-shaped, so ``claude``'s optional-valued ``--resume`` would read
    it as a fresh flag instead of as the session id. #1419 KEEPS that value on the record for
    an operator to repair, but leaves it off the live session, so this found-daemon row still
    recovers the real id — the bytes-kept behaviour is pinned in the coercion + round-trip
    tests above.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    records = store.load()
    records[pid]["claude_session_uuid"] = bad_uuid
    store.save(records)

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.session(pid).claude_session_uuid is None  # dropped, not smuggled
        # ...so the latch is open and a replayed init frame still supplies the real id.
        await fake.emit(pid, "stdout", b'{"type":"system","subtype":"init","session_id":"s-1"}\n')
        await wait_until(lambda: mgr.session(pid).claude_session_uuid == "s-1")
        await mgr.aclose()
    assert store.load()[pid]["claude_session_uuid"] == "s-1"


async def test_manager_reattach_restores_persisted_instance_id(fake_claustrum, tmp_path):
    """A hosted session's ``instance_id`` survives a persist → reattach cycle.

    Regression guard for #841: pre-fix, ``reattach_all`` re-minted a fresh
    ``instance_id`` on every restart even though the JSON store round-tripped it,
    because ``_instance_from_record`` silently dropped the field. A client that
    resolved the row via its (now stale) cached instance_id would 404 after a
    restart despite the underlying session having reattached successfully.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    persisted_iid = store.load()[pid]["instance_id"]
    assert persisted_iid  # the JSON store round-tripped it (generation 1 already closed)

    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance(pid)
        assert inst.instance_id == persisted_iid
        # The lifecycle lookup by instance_id (#834/#840) still resolves post-restart.
        assert mgr.get_instance(persisted_iid) is not None
        assert mgr.get_instance(persisted_iid).claustrum_process_id == pid
        await mgr.aclose()


async def test_manager_reattach_intentional_stop_not_reattached(fake_claustrum, tmp_path):
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    # Generation 1: spawn then STOP (records intentional_stop).
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        inst = await mgr.spawn(
            client,
            project="proj",
            label="hosted:proj",
            cwd="/tmp/proj",
            claude_binary=_BIN,
            permission_mode="acceptEdits",
        )
        pid = inst.claustrum_process_id
        await mgr.stop(pid, connect=None)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.get_instance(pid).status is InstanceStatus.STOPPED
        assert mgr.session(pid) is None  # not reattached — it was stopped on purpose


async def test_manager_reattach_unknown_process_is_crashed(fake_claustrum, tmp_path):
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    # Persisted records the daemon no longer knows (session lost while we were
    # down). Two records exercise both started_at paths in _instance_from_record:
    # a bad ISO string (parse → None) and a missing one (skip parse → None).
    store.save(
        {
            "01GONEPROCESS00000000000": {
                "project": "proj",
                "label": "hosted:proj",
                "started_at": "not-a-date",  # unparseable → None
            },
            "01GONEPROCESS00000000001": {"project": "proj", "label": "hosted:b"},  # no started_at
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        for pid in ("01GONEPROCESS00000000000", "01GONEPROCESS00000000001"):
            inst = mgr.get_instance(pid)
            assert inst.status is InstanceStatus.CRASHED
            assert "session lost" in (inst.error_detail or "")
            assert inst.started_at is None


async def test_session_reattach_already_started_rejected(fake_claustrum):
    async with _session(fake_claustrum) as (_fake, session):
        with pytest.raises(HostedSessionError):
            await session.reattach(0)  # already pumping from start()


async def test_pump_tolerates_event_without_seq(fake_claustrum):
    # An event with no/invalid seq (e.g. an overflow marker) must not advance — or
    # crash — the reattach cursor; the seq latch simply skips it.
    async with _session(fake_claustrum) as (_fake, session):
        before = session.daemon_last_seq
        session._source.put_nowait({"type": "line", "stream": "stdout", "line": "no-seq\n"})
        await asyncio.sleep(0.05)
        assert session.daemon_last_seq == before


async def test_pump_overflow_event_emits_gap(fake_claustrum):
    # An "overflow" event on the source stream (the daemon dropped N frames for a slow
    # client) is surfaced to watchers as a {"type": "gap", "dropped": N} marker, not
    # swallowed, so the UI can flag the discontinuity.
    async with _session(fake_claustrum) as (_fake, session):
        queue = session.subscribe()
        session._source.put_nowait({"type": "overflow", "dropped": 3})
        gap = await _drain_until(queue, "gap")
        assert gap["type"] == "gap"
        assert gap["dropped"] == 3


async def test_pump_ignores_unknown_event_type(fake_claustrum):
    # An event whose type is neither line/exit/overflow falls through the dispatch and is
    # skipped without crashing; the pump keeps draining, so a following overflow still
    # surfaces its gap. Covers the elif-chain fall-through arc.
    async with _session(fake_claustrum) as (_fake, session):
        queue = session.subscribe()
        session._source.put_nowait({"type": "heartbeat", "seq": 1})
        session._source.put_nowait({"type": "overflow", "dropped": 2})
        gap = await _drain_until(queue, "gap")
        assert gap["dropped"] == 2


async def test_manager_public_persist_invokes_store(fake_claustrum, tmp_path):
    store = HostedStateStore(tmp_path)
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        mgr._store = store
        inst = await _spawn(mgr, client)
        # Isolate the public path: drop the file + the diff-check cache so persist()
        # can't early-return, then assert the public call itself rewrote the record.
        (tmp_path / "hosted_state.json").unlink()
        mgr._last_saved = None
        await mgr.persist()  # public entry (the dashboard-poll path)
        assert inst.claustrum_process_id in store.load()


class _BoomReattachClient:
    """A stub daemon client whose reattach raises — isolates the error path."""

    kind = "claustrum"
    lost = False  # the connection itself is fine; only the reattach fails
    is_open = True

    def stream(self, process_id):
        class _Stream:
            def subscribe(self):
                return asyncio.Queue()

            def unsubscribe(self, queue):
                pass

        return _Stream()

    async def reattach(self, process_id, from_seq=0):
        raise DaemonUnreachable("daemon gone")


async def test_manager_reattach_daemon_error_is_recorded(fake_claustrum, tmp_path):
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    # A daemon error on reattach is recorded per-session as ERROR, never crashing
    # reattach_all / startup.
    mgr = HostedManager(store)
    await mgr.reattach_all(_BoomReattachClient())
    inst = mgr.get_instance(pid)
    assert inst.status is InstanceStatus.ERROR
    assert "reattach failed" in (inst.error_detail or "")


async def test_manager_reattach_error_text_is_redacted(
    fake_claustrum, tmp_path, monkeypatch, caplog
):
    # The error text reaches the browser in the instance record, so it is redacted like every
    # other error_detail (#1621): here a known id welded into the exception text.
    from clauster import redact

    known = "env_01Xk3PqR8sTvW2yZ4bNc6dFg"
    redact.remember_known_values("iid-1", known)
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    client = _BoomReattachClient()

    async def _boom(process_id, from_seq=0):
        raise DaemonUnreachable(f"daemon gone at xyz{known}")

    monkeypatch.setattr(client, "reattach", _boom)
    mgr = HostedManager(store)
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        await mgr.reattach_all(client)
    detail = mgr.get_instance(pid).error_detail or ""
    assert "reattach failed" in detail and known[6:] not in detail
    # The warning line is redacted too: a log handler need not be the redacting one.
    assert "reattach of" in caplog.text and known[6:] not in caplog.text


async def test_concurrent_persist_serializes_writes_no_lost_update(fake_claustrum, tmp_path):
    # Audit #30: spawn/stop/aclose/poll can all call _persist concurrently. The persist
    # lock must serialize snapshot→save→_last_saved so a slower writer carrying an OLDER
    # snapshot can't finish last and overwrite a newer file (a lost update / regressed
    # cursor). Race many persists against a deliberately slow, interleaving store and
    # assert the final on-disk state matches the final in-memory registry exactly.
    saved_snapshots: list[dict] = []

    class _SlowStore:
        """Records every save and yields mid-write so writers interleave."""

        def __init__(self) -> None:
            self._last: dict | None = None

        def load(self) -> dict:
            return {}

        def load_strict(self) -> dict:
            return {}

        def save(self, sessions: dict) -> None:
            # Snapshot the payload, then yield the event loop *inside* the critical
            # section the lock is meant to protect — if the lock were missing, a
            # second writer would clobber `self._last` here.
            import time

            saved_snapshots.append(dict(sessions))
            time.sleep(0)  # cooperative point is the to_thread hop itself
            self._last = dict(sessions)

    async with _manager(fake_claustrum) as (fake, client, mgr):
        store = _SlowStore()
        mgr._store = store
        # Register several instances, mutating the registry between persists so each
        # snapshot legitimately differs (the diff-check can't early-return them all).
        insts = [await _spawn(mgr, client, project=f"p{i}") for i in range(4)]
        # Fire many persists concurrently; each takes the lock in turn.
        await asyncio.gather(*(mgr.persist() for _ in range(12)))
        # The final saved snapshot must equal the final registry projection — no writer
        # regressed it to an older view.
        final = {
            pid: mgr._record(mgr._synced(i), parked=mgr._parked_for(pid))
            for pid, i in mgr._instances.items()
        }
        assert store._last == final
        assert mgr._last_saved == final
        # Every pid is present and intact in the last write (no dropped/corrupt entry).
        assert set(store._last) == {i.claustrum_process_id for i in insts}


async def test_manager_persist_tolerates_write_failure(fake_claustrum, caplog):
    # A non-authoritative store: a save OSError must not break spawn or the poll —
    # it degrades to a stale cursor with a logged warning.
    class _BoomStore:
        def load(self):
            return {}

        def load_strict(self):
            return {}

        def save(self, sessions):
            raise OSError("disk full")

    async with _manager(fake_claustrum) as (_fake, client, mgr):
        mgr._store = _BoomStore()
        mgr._last_saved = None
        with caplog.at_level("WARNING"):
            inst = await _spawn(mgr, client)  # spawn → _persist → save raises → swallowed
        assert inst.status is InstanceStatus.RUNNING  # spawn still succeeded
        assert any("could not persist" in r.message for r in caplog.records)
        assert mgr._last_saved is None  # not marked saved → retried next time


# -- resume (CL-7) ---------------------------------------------------------


async def _crash_with_uuid(fake, mgr, client, uuid):
    """Spawn a session, capture a session uuid, then crash it — returns its id."""
    inst = await _spawn(mgr, client)
    pid = inst.claustrum_process_id
    await fake.emit(
        pid, "stdout", (json.dumps({"type": "system", "session_id": uuid}) + "\n").encode()
    )
    await fake.emit_exit(pid, 1)  # nonzero → crashed
    await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.CRASHED)
    return pid


async def test_manager_resume_respawns_with_uuid(fake_claustrum):
    uuid = "11111111-2222-4333-8444-555555555555"
    async with _manager(fake_claustrum) as (fake, client, mgr):
        old_id = await _crash_with_uuid(fake, mgr, client, uuid)
        assert mgr.get_instance(old_id).status is InstanceStatus.CRASHED
        assert mgr.get_instance(old_id).claude_session_uuid == uuid

        resumed = await mgr.resume(client, old_id, cwd="/tmp/proj", claude_binary=_BIN)
        assert resumed.status is InstanceStatus.RUNNING
        assert resumed.claustrum_process_id != old_id  # fresh daemon process
        assert resumed.claude_session_uuid == uuid
        assert mgr.get_instance(old_id) is None  # dead row retired
        assert old_id not in mgr._id_locks  # resume prunes the retired id's lock
        # The fresh spawn carried --resume <uuid>.
        args = fake.spawned[-1]["args"]
        assert args[args.index("--resume") + 1] == uuid
        await mgr.aclose()


async def test_manager_resume_persists_only_resumed_row(fake_claustrum, tmp_path):
    # The retire-then-persist contract: after a resume, hosted_state.json holds ONLY
    # the resumed row (never both → no duplicate card if a restart reattaches).
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    uuid = "11111111-2222-4333-8444-555555555555"
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        inst = await mgr.spawn(
            client,
            project="proj",
            label="hosted:proj",
            cwd=str(tmp_path),
            claude_binary=_BIN,
            permission_mode="acceptEdits",
        )
        old_id = inst.claustrum_process_id
        await fake.emit(
            old_id, "stdout", (json.dumps({"type": "system", "session_id": uuid}) + "\n").encode()
        )
        await fake.emit_exit(old_id, 1)
        await wait_until(lambda: mgr.get_instance(old_id).status is InstanceStatus.CRASHED)
        resumed = await mgr.resume(client, old_id, cwd=str(tmp_path), claude_binary=_BIN)
        new_id = resumed.claustrum_process_id

        persisted = store.load()
        assert new_id in persisted and old_id not in persisted  # only the resumed row
        assert persisted[new_id]["claude_session_uuid"] == uuid
        await mgr.aclose()


async def test_manager_resume_after_reattach_loss(fake_claustrum, tmp_path):
    # An instance restored as CRASHED on startup (daemon lost it → no live session)
    # is still resumable from its persisted uuid — exercises the no-old-session path.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    uuid = "11111111-2222-4333-8444-555555555555"
    old_id = "01GONEPROCESS00000000000"
    store.save({old_id: {"project": "proj", "label": "hosted:proj", "claude_session_uuid": uuid}})
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)  # not-found → CRASHED row, no session
        assert mgr.get_instance(old_id).status is InstanceStatus.CRASHED
        assert mgr.session(old_id) is None

        resumed = await mgr.resume(client, old_id, cwd=str(tmp_path), claude_binary=_BIN)
        assert resumed.status is InstanceStatus.RUNNING
        assert resumed.claude_session_uuid == uuid
        assert mgr.get_instance(old_id) is None  # dead row retired
        await mgr.aclose()


async def test_manager_resume_never_puts_a_flag_shaped_persisted_uuid_on_the_argv(
    fake_claustrum, tmp_path
):
    """#1392/#1419, end to end: the token reaches neither `--resume` nor the daemon at all.

    Same setup as `test_manager_resume_after_reattach_loss` — a record the daemon has lost,
    resumable purely from its persisted uuid — with the one field an `ops restore` from a
    tampered backup could carry. #1419 KEEPS the off-shape bytes on the row (so an operator
    can repair them), but the executing seam is unchanged: `build_hosted_argv` refuses the
    off-shape `--resume` slot, so the resume fails closed with "unusable resume session id"
    and nothing is spawned. The empty-argv assertion is what would catch a future path that
    skipped that seam.
    """
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    bad = "--dangerously-skip-permissions"
    old_id = "01GONEPROCESS00000000000"
    store.save({old_id: {"project": "proj", "label": "hosted:proj", "claude_session_uuid": bad}})
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        row = mgr.get_instance(old_id)
        assert row.claude_session_uuid == bad  # kept for repair, not dropped
        assert row.claude_session_uuid_usable is False  # ...but not usable
        with pytest.raises(HostedSessionError, match="unusable resume session id"):
            await mgr.resume(client, old_id, cwd=str(tmp_path), claude_binary=_BIN)
        await mgr.aclose()
    # Nothing was spawned at all, so the token reached no argv. Asserted as the empty list
    # rather than as "not in any argv", which would pass vacuously either way.
    assert fake.spawned == []


async def test_manager_resume_unknown_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        with pytest.raises(HostedSessionError):
            await mgr.resume(client, "nope", cwd="/tmp/x", claude_binary=_BIN)


async def test_manager_resume_running_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        inst = await _spawn(mgr, client)
        with pytest.raises(HostedSessionError):  # still live → not resumable
            await mgr.resume(
                client, inst.claustrum_process_id, cwd="/tmp/proj", claude_binary=_BIN
            )


async def test_manager_resume_without_uuid_raises(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit_exit(pid, 1)  # crashed, but no session_id was ever seen
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.CRASHED)
        with pytest.raises(HostedSessionError):
            await mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)


async def test_manager_resume_without_a_project_raises_and_says_why(fake_claustrum):
    # #1381: a record that degraded on `project` gets `project=""`. It still reattaches --
    # that binds by claustrum_process_id -- but it can never respawn, because the caller
    # resolves the spawn cwd from the project name. Without this guard an empty name reached
    # project resolution and came back as a 404, which reads as "that project is gone" and
    # sends the operator looking in the wrong place. Kill still works, and the dashboard
    # hides Resume for such a row on the same condition.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        await fake.emit(pid, "stdout", b'{"type":"system","subtype":"init","session_id":"s-1"}\n')
        await wait_until(lambda: mgr.get_instance(pid).claude_session_uuid == "s-1")
        await fake.emit_exit(pid, 1)
        await wait_until(lambda: mgr.get_instance(pid).status is InstanceStatus.CRASHED)
        mgr.get_instance(pid).project = ""  # what `_degraded_row` leaves behind

        spawned_before = len(fake.spawned)
        with pytest.raises(HostedSessionError, match="project is unknown"):
            await mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)
        # ...and it refused BEFORE spawning, so there is no orphan process to clean up.
        assert len(fake.spawned) == spawned_before


async def test_manager_aclose_detaches_without_killing(fake_claustrum, tmp_path):
    # aclose must leave sessions running for reattach (detach, not kill) — so a fresh
    # generation can reattach the same process afterward.
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    assert fake.killed == []  # aclose sent no process.kill
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.get_instance(pid).status is InstanceStatus.RUNNING
        await mgr.aclose()


# -- orphan detection + recovery (CL-8) ------------------------------------


def _orphan_instance(pid=4242, uuid="11111111-2222-4333-8444-555555555555"):
    """A crashed hosted row that survived a daemon restart (live pid, no session).

    Carries BOTH halves of the start identity. The tick count is what keeps the kill
    reachable on a host whose clock has been corrected (#1404), so the tests that assert on
    the recorded kill argv assert on it too — a call site that dropped it would still kill,
    just against the drifting epoch alone, which is the regression.
    """
    return RemoteControlInstance(
        project="proj",
        label="hosted:proj",
        channel="hosted",
        claustrum_process_id="01ORPHAN0000000000000000",
        agent_pid=pid,
        agent_proc_start=1000.0,
        agent_start_ticks=770579,
        agent_boot_id="boot-orphan",
        claude_session_uuid=uuid,
        status=InstanceStatus.CRASHED,
        is_orphan=True,
    )


async def test_manager_reattach_marks_live_survivor_as_orphan(
    fake_claustrum, tmp_path, monkeypatch
):
    monkeypatch.setattr("clauster.procutil.is_live_process", lambda *a, **k: True)
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = "01GONEPROCESS00000000000"
    store.save(
        {
            pid: {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1000.0,
                "claude_session_uuid": "u-1",
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)  # daemon doesn't know it → not-found
        inst = mgr.get_instance(pid)
        assert inst.status is InstanceStatus.CRASHED
        assert inst.is_orphan is True
        assert "could not reattach it" in (inst.error_detail or "")


def _drifted_agent(monkeypatch, *, epoch_now, ticks_now=770579):
    """Patch procutil so pid 4242 looks like a live hosted agent at ``epoch_now``.

    ``epoch_now`` is what a fresh ``create_time()`` returns *now*; the persisted row was
    stamped at 1000.0. Their difference IS the clock correction, driven directly rather
    than waited for — which is the only way to test #1404 deterministically.
    """

    class _Proc:
        def __init__(self, pid):
            pass

        def status(self):
            return psutil.STATUS_RUNNING

        def cmdline(self):
            return ["claude", "--output-format", "stream-json"]

        def create_time(self):
            return epoch_now

    monkeypatch.setattr(procutil.psutil, "Process", _Proc)
    monkeypatch.setattr(procutil, "proc_start_ticks", lambda pid: ticks_now)


async def _reattach_row(fake_claustrum, tmp_path, extra):
    """Persist one hosted row the daemon will not know, reattach, and return it."""
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = "01GONEPROCESS00000000000"
    store.save(
        {
            pid: {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1000.0,
                "claude_session_uuid": "11111111-2222-4333-8444-555555555555",
                **extra,
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)  # daemon doesn't know it → not-found
        return mgr, mgr.get_instance(pid)


async def test_clock_drift_no_longer_reads_a_survived_hosted_agent_as_lost(
    fake_claustrum, tmp_path, monkeypatch
):
    """THE #1404 regression, end to end through the store and ``reattach_all``.

    The agent survived our restart and never moved, but psutil re-derives its create_time
    from a ``/proc/stat`` btime that NTP has since shifted by 4 seconds — measured on the
    dogfood host, against the 0.05s bound ``is_killable_hosted`` compares with. With the
    boot-relative half persisted, the row is still an orphan: Kill and Resume stay
    reachable, and the operator does not end up with a second agent on the conversation.

    The control below is the point of the pair — the SAME drift, the same row, minus the
    ticks — so this test cannot pass by accident of the fake looking alive.
    """
    _drifted_agent(monkeypatch, epoch_now=1004.0)
    mgr, inst = await _reattach_row(fake_claustrum, tmp_path, {"agent_start_ticks": 770579})
    assert inst.status is InstanceStatus.CRASHED  # the daemon doesn't know it either way
    assert inst.is_orphan is True
    assert "could not reattach it" in (inst.error_detail or "")
    assert "Resume to recover, or Kill" in (inst.error_detail or "")
    # And the row it re-persisted carries the ticks forward, so the NEXT restart is covered
    # too — a stamp that only lived in memory would fix one boot and lose the next.
    assert mgr._record(inst, parked=())["agent_start_ticks"] == 770579


async def test_clock_drift_still_loses_a_row_that_predates_the_ticks_column(
    fake_claustrum, tmp_path, monkeypatch
):
    """The positive control for the test above, and the documented pre-#1404 behaviour.

    A row written by an older build has no ``agent_start_ticks``, so the epoch is the only
    evidence and the same 4-second drift still reads the survivor as lost. Stated as a test
    rather than left implicit: it is what makes the assertion above meaningful, and it pins
    the honest bound of the fix — such a row heals on its session's next spawn, not here.
    """
    _drifted_agent(monkeypatch, epoch_now=1004.0)
    _mgr, inst = await _reattach_row(fake_claustrum, tmp_path, {})
    assert inst.is_orphan is False
    assert "session lost" in (inst.error_detail or "")


async def test_a_recycled_pid_is_not_an_orphan_even_with_an_undrifted_epoch(
    fake_claustrum, tmp_path, monkeypatch
):
    """The PID-reuse defence must get STRICTER, not laxer, for taking the ticks conjunct.

    The replacement process started 10ms later — inside the 0.05s epoch bound that used to
    be the whole gate, but a whole tick away from the recorded count. It must not be
    classified as our survivor, because that offers a Kill aimed at a stranger.
    """
    _drifted_agent(monkeypatch, epoch_now=1000.01, ticks_now=770580)
    _mgr, inst = await _reattach_row(fake_claustrum, tmp_path, {"agent_start_ticks": 770579})
    assert inst.is_orphan is False
    assert "session lost" in (inst.error_detail or "")


async def test_manager_reattach_lost_when_no_survivor(fake_claustrum, tmp_path, monkeypatch):
    monkeypatch.setattr("clauster.procutil.is_live_process", lambda *a, **k: False)
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = "01GONEPROCESS00000000000"
    store.save(
        {
            pid: {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                "agent_proc_start": 1000.0,
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance(pid)
        assert inst.status is InstanceStatus.CRASHED
        assert inst.is_orphan is False
        assert "session lost" in (inst.error_detail or "")


async def test_manager_reattach_lost_when_survivor_not_killable(
    fake_claustrum, tmp_path, monkeypatch
):
    # A pre-CL-8 row has no agent_proc_start, so we have no create-time evidence to
    # safely kill the survivor. Even though the pid is alive, it must be classified
    # LOST — never a recoverable orphan — so kill_orphan/resume can't report a clean
    # stop while the process keeps running.
    monkeypatch.setattr("clauster.procutil.is_live_process", lambda *a, **k: True)
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = "01GONEPROCESS00000000000"
    store.save(
        {
            pid: {
                "project": "proj",
                "label": "hosted:proj",
                "agent_pid": 4242,
                # no agent_proc_start → uncomparable → not killable
            }
        }
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        inst = mgr.get_instance(pid)
        assert inst.status is InstanceStatus.CRASHED
        assert inst.is_orphan is False  # unkillable survivor is lost, not orphan
        assert "session lost" in (inst.error_detail or "")


async def test_manager_kill_orphan_terminates_and_stops(monkeypatch):
    killed: list[tuple] = []
    monkeypatch.setattr(
        "clauster.procutil.kill_if_match",
        lambda pid, ps, *, start_ticks, boot_id: killed.append((pid, ps, start_ticks)),
    )
    mgr = HostedManager()
    inst = _orphan_instance()
    inst.error_detail = "Resume to recover, or Kill"  # stale orphan recovery prompt
    mgr._instances[inst.claustrum_process_id] = inst
    result = await mgr.kill_orphan(inst.claustrum_process_id, connect=None)
    assert killed == [(4242, 1000.0, 770579)]  # match-gated kill issued for the survivor
    assert result.status is InstanceStatus.STOPPED
    assert result.intentional_stop is True
    assert result.is_orphan is False
    assert result.error_detail is None  # stale recovery prompt cleared on clean stop


async def test_manager_kill_orphan_without_pid_skips_kill(monkeypatch):
    # A row with no agent_pid (no survivor to terminate) still stops cleanly and never
    # issues a kill — covers the pid-absent branch of kill_orphan.
    killed: list[tuple] = []
    monkeypatch.setattr(
        "clauster.procutil.kill_if_match",
        lambda pid, ps, *, start_ticks, boot_id: killed.append((pid, ps, start_ticks)),
    )
    mgr = HostedManager()
    inst = _orphan_instance(pid=None)
    mgr._instances[inst.claustrum_process_id] = inst
    result = await mgr.kill_orphan(inst.claustrum_process_id, connect=None)
    assert killed == []  # no pid → no kill attempted
    assert result.status is InstanceStatus.STOPPED
    assert result.is_orphan is False


async def test_recheck_marks_an_orphan_lost_once_its_agent_exits(
    fake_claustrum, tmp_path, monkeypatch
):
    """TASK-556: the agent exits after a reattach judged the row an orphan.

    The row said "still running" for as long as nothing acted on it. The recheck probes the
    agent again, so the row turns into a lost row: no orphan badge, no "still running"
    text, and Resume still on offer (the row keeps its project and uuid).
    """
    monkeypatch.setattr("clauster.procutil.is_live_process", lambda *a, **k: True)
    gone = False
    probes: list[tuple] = []

    def _gone(pid, proc_start, *, start_ticks):
        probes.append((pid, proc_start, start_ticks))
        return gone

    monkeypatch.setattr("clauster.procutil.hosted_agent_gone", _gone)
    mgr, inst = await _reattach_row(fake_claustrum, tmp_path, {"agent_start_ticks": 770579})
    assert inst.is_orphan is True
    await mgr.recheck_orphans()  # still alive: nothing changes
    assert inst.is_orphan is True and "still running" in (inst.error_detail or "")
    assert probes == [(4242, 1000.0, 770579)]  # both halves of the identity reach the probe
    gone = True
    await mgr.recheck_orphans()
    assert inst.is_orphan is False
    assert inst.status is InstanceStatus.CRASHED
    assert inst.error_detail == hosted._ORPHAN_EXITED_DETAIL
    assert inst.project and inst.claude_session_uuid  # what the Resume gate reads


async def test_recheck_names_and_drops_the_prompts_stored_for_an_exited_orphan(
    tmp_path, monkeypatch
):
    """An exited agent waits on nothing, so its stored prompts go, named once (TASK-537)."""
    monkeypatch.setattr(HostedManager, "_agent_gone", staticmethod(_always_gone))
    store = HostedStateStore(tmp_path)
    mgr = HostedManager(store)
    mgr._restored = True
    inst = _orphan_instance()
    key = inst.claustrum_process_id
    mgr._instances[key] = inst
    request = hosted._ControlRequest("perm-1", "can_use_tool", {"tool_name": "Bash"})
    mgr._unrestored[key] = (request,)
    await mgr.persist()
    assert store.load()[key]["parked_requests"]  # kept while the agent may wait on it
    await mgr.recheck_orphans()
    assert key not in mgr._unrestored
    assert inst.error_detail.startswith(hosted._ORPHAN_EXITED_DETAIL)
    assert "Bash (request perm-1)" in inst.error_detail
    assert store.load()[key]["parked_requests"] is None  # and the recheck persisted the drop


async def test_recheck_keeps_the_retry_entry_but_drops_its_prompts(tmp_path, monkeypatch):
    """A later connection may still reattach the row (TASK-526), but no prompt is kept.

    The retry entry is what ``_parked_for`` persists for a row lost to the connection, so
    keeping its prompts would write the tool input back to the store on every persist.
    """
    monkeypatch.setattr(HostedManager, "_agent_gone", staticmethod(_always_gone))
    store = HostedStateStore(tmp_path)
    mgr = HostedManager(store)
    mgr._restored = True
    inst = _orphan_instance()
    key = inst.claustrum_process_id
    mgr._instances[key] = inst
    request = hosted._ControlRequest("perm-2", "can_use_tool", {"tool_name": "Edit"})
    client = object()
    mgr._reattach_retry[key] = hosted._LostRow(client, (request,), 7)
    await mgr.persist()
    assert store.load()[key]["parked_requests"]
    await mgr.recheck_orphans()
    entry = mgr._reattach_retry[key]
    assert (entry.client, entry.requests, entry.event_seq) == (client, (), 7)
    assert inst.is_orphan is False
    assert "Edit (request perm-2)" in (inst.error_detail or "")
    assert store.load()[key]["parked_requests"] is None


async def test_recheck_keeps_an_orphan_without_proof_its_agent_ended(monkeypatch):
    """An unreadable process is not a gone one: the row keeps Kill (TASK-526's hazard)."""
    monkeypatch.setattr("clauster.procutil.hosted_agent_gone", lambda *a, **k: False)
    mgr = HostedManager()
    inst = _orphan_instance()
    mgr._instances[inst.claustrum_process_id] = inst
    await mgr.recheck_orphans()
    assert inst.is_orphan is True


@pytest.mark.parametrize("case", ["no-pid", "closing"])
async def test_recheck_never_probes_a_row_with_no_pid_or_while_closing(monkeypatch, case):
    """With no pid there is nothing to probe, and a closing manager changes no row."""
    probed: list[object] = []

    async def _probe(instance):
        probed.append(instance)
        return True

    monkeypatch.setattr(HostedManager, "_agent_gone", staticmethod(_probe))
    mgr = HostedManager()
    inst = _orphan_instance(pid=None) if case == "no-pid" else _orphan_instance()
    mgr._instances[inst.claustrum_process_id] = inst
    mgr._closing = case == "closing"
    await mgr.recheck_orphans()
    assert probed == []
    assert inst.is_orphan is True


async def test_recheck_never_waits_for_a_row_a_lifecycle_op_owns(monkeypatch):
    """The poll must not wait behind a Resume or Kill, held or queued for the lock."""
    monkeypatch.setattr(HostedManager, "_agent_gone", staticmethod(_always_gone))
    mgr = HostedManager()
    inst = _orphan_instance()
    key = inst.claustrum_process_id
    mgr._instances[key] = inst
    lock = mgr._lock_for(key)
    async with lock:
        # Bounded: a recheck that waited for the lock would hang the dashboard's poll.
        await asyncio.wait_for(mgr.recheck_orphans(), timeout=5)
        assert inst.is_orphan is True  # owned: judged on a later poll
        waiter = asyncio.create_task(lock.acquire())
        await asyncio.sleep(0)
    # The lock is free but the queued waiter has not run yet: still no wait. A timeout
    # scope, not wait_for: on Python 3.11 wait_for runs the call in a new task, so the
    # queued waiter takes the lock first and the recheck rightly skips the owned row.
    async with asyncio.timeout(5):
        await mgr.recheck_orphans()
    await waiter
    lock.release()
    assert inst.is_orphan is False
    assert set(mgr._id_locks) == {key}  # no lock minted for the poll


async def test_recheck_skips_rows_retired_or_reattached_during_the_probe(monkeypatch):
    """A Resume, a reattach or a Kill that lands during the probe wins over it."""
    mgr = HostedManager()
    rows = [_orphan_instance() for _ in range(4)]
    resumed, revived, killed, closed = rows
    for n, inst in enumerate(rows):
        inst.claustrum_process_id = f"01ORPHAN{n:016d}"
        mgr._instances[inst.claustrum_process_id] = inst

    async def _probe(instance):
        if instance is resumed:
            mgr._instances.pop(instance.claustrum_process_id)
        elif instance is revived:
            mgr._sessions[instance.claustrum_process_id] = object()
        elif instance is killed:
            # kill_orphan changes the same object in place, and its lock is free again.
            instance.is_orphan = False
            instance.status = InstanceStatus.STOPPED
            instance.error_detail = None
        else:
            mgr._closing = True
        return True

    monkeypatch.setattr(HostedManager, "_agent_gone", staticmethod(_probe))
    await mgr.recheck_orphans()
    assert resumed.is_orphan and revived.is_orphan and closed.is_orphan
    # A clean stop stays one: not rewritten as "the agent exited ... session lost".
    assert (killed.status, killed.error_detail) == (InstanceStatus.STOPPED, None)
    assert mgr._id_locks == {}


async def test_agent_gone_needs_a_pid():
    inst = _orphan_instance(pid=None)
    assert await HostedManager._agent_gone(inst) is False


async def _always_gone(instance):
    return True


async def test_manager_kill_orphan_unknown_raises():
    mgr = HostedManager()
    with pytest.raises(HostedSessionError):
        await mgr.kill_orphan("nope", connect=None)


async def test_manager_resume_kills_orphan_survivor(fake_claustrum, monkeypatch):
    killed: list[tuple] = []
    monkeypatch.setattr(
        "clauster.procutil.kill_if_match",
        lambda pid, ps, *, start_ticks, boot_id: killed.append((pid, ps, start_ticks)),
    )
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = _orphan_instance()
        mgr._instances[inst.claustrum_process_id] = inst  # orphan: no live session
        resumed = await mgr.resume(
            client, inst.claustrum_process_id, cwd="/tmp/proj", claude_binary=_BIN
        )
        assert killed == [(4242, 1000.0, 770579)]  # survivor killed as part of the resume
        assert resumed.status is InstanceStatus.RUNNING
        assert resumed.claude_session_uuid == inst.claude_session_uuid
        assert mgr.get_instance("01ORPHAN0000000000000000") is None  # dead row retired
        await mgr.aclose()


# -- per-id lifecycle serialization (#734) ---------------------------------


async def test_manager_concurrent_resume_yields_one_process(fake_claustrum, monkeypatch):
    # The #715-shaped race, structurally: two concurrent resume(id) must NOT both pass
    # the running-check and both _spawn_session (two live processes for one
    # conversation). The per-id lock serializes them — the first resumes, retires the
    # row; the second blocks at the lock, then sees the row gone and 409s. Exactly one
    # fresh spawn results.
    uuid = "11111111-2222-4333-8444-555555555555"
    async with _manager(fake_claustrum) as (fake, client, mgr):
        old_id = await _crash_with_uuid(fake, mgr, client, uuid)
        spawns_before = len(fake.spawned)

        # Gate the first resume INSIDE its critical section so the second resume is
        # provably racing it at the lock, not merely running after it finished.
        entered = asyncio.Event()
        release = asyncio.Event()
        real_spawn = mgr._spawn_session

        async def gated_spawn(*args, **kwargs):
            entered.set()
            await release.wait()
            return await real_spawn(*args, **kwargs)

        monkeypatch.setattr(mgr, "_spawn_session", gated_spawn)

        first = asyncio.create_task(
            mgr.resume(client, old_id, cwd="/tmp/proj", claude_binary=_BIN)
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)  # first holds the lock + is spawning
        second = asyncio.create_task(
            mgr.resume(client, old_id, cwd="/tmp/proj", claude_binary=_BIN)
        )
        # The second is blocked at the per-id lock: it has not (and must not) start a
        # second spawn while the first holds the section.
        await asyncio.sleep(0.05)
        assert not second.done()
        assert len(fake.spawned) == spawns_before  # neither spawn completed yet

        release.set()
        resumed = await asyncio.wait_for(first, timeout=1.0)
        with pytest.raises(HostedSessionError):  # row already retired → no double-spawn
            await asyncio.wait_for(second, timeout=1.0)

        assert len(fake.spawned) == spawns_before + 1  # exactly ONE fresh process
        assert mgr.get_instance(resumed.claustrum_process_id) is not None
        assert mgr.get_instance(old_id) is None
        await mgr.aclose()


async def test_manager_forget_then_resume_serialize(fake_claustrum, monkeypatch):
    # forget+resume on the same id is the cross-method shape of the same race: the
    # registry-pop and the spawn must not interleave. Whichever wins the lock runs to
    # completion; the loser sees the post-mutation state. Exactly one outcome, never a
    # spawned process left orphaned behind a forgotten row.
    uuid = "11111111-2222-4333-8444-555555555555"
    async with _manager(fake_claustrum) as (fake, client, mgr):
        old_id = await _crash_with_uuid(fake, mgr, client, uuid)
        spawns_before = len(fake.spawned)

        entered = asyncio.Event()
        release = asyncio.Event()
        real_spawn = mgr._spawn_session

        async def gated_spawn(*args, **kwargs):
            entered.set()
            await release.wait()
            return await real_spawn(*args, **kwargs)

        monkeypatch.setattr(mgr, "_spawn_session", gated_spawn)

        resume_task = asyncio.create_task(
            mgr.resume(client, old_id, cwd="/tmp/proj", claude_binary=_BIN)
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)  # resume holds the lock
        forget_task = asyncio.create_task(mgr.forget(old_id, connect=None))
        await asyncio.sleep(0.05)
        assert not forget_task.done()  # forget waits behind the lock, can't pop mid-resume

        release.set()
        resumed = await asyncio.wait_for(resume_task, timeout=1.0)
        # forget now runs against the retired old row → unknown id → raises (the resumed
        # row lives under a NEW id, so it is never forgotten out from under its process).
        with pytest.raises(HostedSessionError):
            await asyncio.wait_for(forget_task, timeout=1.0)

        assert len(fake.spawned) == spawns_before + 1
        assert mgr.get_instance(resumed.claustrum_process_id) is not None
        await mgr.aclose()


def test_lock_for_returns_same_lock_per_id():
    # The get-or-create is synchronous (no await between .get and the assignment), so two
    # callers for the same id always observe the SAME lock object — the lock-creation race
    # that would let two coroutines each mint a private lock can't happen.
    mgr = HostedManager()
    a = mgr._lock_for("id-1")
    b = mgr._lock_for("id-1")
    c = mgr._lock_for("id-2")
    assert a is b
    assert a is not c


def test_redact_obj_sanitizes_nested_string_leaves():
    # Direct coverage for the structured-frame redactor (#549): every string leaf at any
    # depth is sanitized; non-string scalars pass through with type + value intact.
    frame = {
        "type": "assistant",
        "text": "worker cse_01XYZABCDEFGHIJ started",
        "meta": {"session": "session_01ZZZZZZZZZZZZZZZZZZZZZZ", "n": 3, "ok": True},
        "items": ["env_01BCDEFGHIJKLMNOPQRSTUVWX", 42, None],
    }
    out = _redact_obj(frame)
    assert "cse_01" not in out["text"]
    assert "session_01" not in out["meta"]["session"]
    assert "env_01" not in out["items"][0]
    # Non-string scalars are returned unchanged (type preserved).
    assert out["meta"]["n"] == 3
    assert out["meta"]["ok"] is True
    assert out["items"][1] == 42
    assert out["items"][2] is None


def test_redact_obj_passes_through_bare_scalars():
    # Only string leaves are sanitized; a bare non-str scalar is returned as-is, and a bare
    # secret string is still masked.
    assert _redact_obj(7) == 7
    assert _redact_obj(True) is True
    assert _redact_obj(None) is None
    assert "sk-" not in _redact_obj("token sk-ABCDEFGHIJKLMNOPQRST rest")


def test_redact_obj_truncates_past_the_depth_cap_instead_of_raising():
    """A frame nested past the cap is truncated, never a RecursionError.

    ``json.loads`` in ``_on_line`` parses frames nested far deeper than this recursive
    walker could descend, so a deeply-nested frame raised RecursionError inside
    ``_pump`` — which then caught only ``CancelledError``/``ClaustrumError``. The pump task
    died and the session went dark with **no** ``lost`` event: a fail-silent, which
    invariant 1 forbids. The redactor must still return a value (invariant 4: nothing
    unredacted may reach a subscriber), so the over-deep subtree is replaced wholesale.
    """
    frame: dict = {}
    cursor = frame
    for _ in range(5_000):  # far past both the cap and CPython's recursion limit
        cursor["next"] = {"leak": "session_01ZZZZZZZZZZZZZZZZZZZZZZ"}
        cursor = cursor["next"]

    out = _redact_obj(frame)  # the regression: this used to raise RecursionError

    # Walk down to the cap: every level within it is a real dict whose leaf is masked.
    cursor = out
    for _ in range(hosted._REDACT_MAX_DEPTH - 1):
        cursor = cursor["next"]
        assert "session_01" not in cursor["leak"]
    # One level further is the constant marker — no input bytes survive past the cap.
    assert cursor["next"] == hosted._REDACT_TOO_DEEP


def test_redact_obj_leaves_a_realistic_frame_untruncated():
    # The cap sits orders of magnitude above real stream-json nesting, so a normal
    # frame is redacted in full and the marker never appears.
    frame = {
        "type": "assistant",
        "message": {"content": [{"text": "env_01BCDEFGHIJKLMNOPQRSTUVWX"}]},
    }
    out = _redact_obj(frame)
    assert hosted._REDACT_TOO_DEEP not in json.dumps(out)
    assert "env_01" not in out["message"]["content"][0]["text"]


# ----- partial-message delta frames carry no text (#1621) ------------------------------------

_KNOWN_ID = "env_01Xk3PqR8sTvW2yZ4bNc6dFg"


def _leaks_known(seen: str) -> bool:
    """Whether a reader of ``seen`` can read 7 characters in a row of the known id's body."""
    import re

    squeezed = re.sub(r"[^A-Za-z0-9_-]+", "", seen)
    body = _KNOWN_ID[len("env_") :]
    return any(body[i : i + 7] in squeezed for i in range(len(body) - 6))


def _delta_texts(frames: list[dict]) -> str:
    """The text a client builds from the delta frames, in order: what it reassembles."""
    out = []
    for frame in frames:
        delta = (
            (frame.get("event") or {}).get("delta")
            if frame.get("type") == "stream_event"
            else None
        )
        if isinstance(delta, dict):
            out += [v for k, v in delta.items() if k != "type" and isinstance(v, str)]
    return "".join(out)


def _delta(index: int, delta: dict) -> dict:
    event = {"type": "content_block_delta", "index": index, "delta": delta}
    return {"type": "stream_event", "event": event, "session_id": "s", "uuid": "u"}


async def test_delta_frames_reach_no_subscriber_with_their_text(fake_claustrum):
    """A known id split across partial-message deltas must not reach socket, ring or replay."""
    from clauster import redact

    redact.remember_known_values("iid-1", _KNOWN_ID)
    pieces = [_KNOWN_ID[i : i + 5] for i in range(0, len(_KNOWN_ID), 5)]
    lines = [_delta(0, {"type": "text_delta", "text": p}) for p in pieces]
    lines.append(_delta(1, {"type": "input_json_delta", "partial_json": f'{{"a": "{_KNOWN_ID}'}))
    lines.append(_delta(2, {"type": "thinking_delta", "thinking": _KNOWN_ID[:9]}))
    lines.append(_delta(2, {"type": "signature_delta", "signature": _KNOWN_ID[9:]}))
    whole = {"type": "assistant", "message": {"content": [{"type": "text", "text": _KNOWN_ID}]}}
    lines.append(whole)
    # Positive control: the delta frames, read in order, hold the id; no single one does.
    assert _leaks_known(_delta_texts(lines))
    assert not any(_leaks_known(json.dumps(line)) for line in lines[: len(pieces)])
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.start()
        live = session.subscribe()
        for line in lines:
            await fake.emit(_PID, "stdout", (json.dumps(line) + "\n").encode())
        sent = [(await _drain_until(live, "frame"))["frame"] for _ in lines]
        replay = session.subscribe(after_seq=0)
        replayed = []
        while not replay.empty():
            event = replay.get_nowait()
            if event.get("type") == "frame":
                replayed.append(event["frame"])
        for view in (sent, _frames(session), replayed):
            assert len(view) == len(lines)
            # What a client reassembles (the delta text in order), and each frame alone.
            assert not _leaks_known(_delta_texts(view))
            assert not any(_leaks_known(json.dumps(frame)) for frame in view)
        # The shape stays: event type, index, delta type and keys, and the other fields.
        first = sent[0]
        assert first["type"] == "stream_event" and first["uuid"] == "u"
        assert first["event"] == {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": ""},
        }
        json_delta = sent[len(pieces)]["event"]["delta"]
        assert json_delta == {"type": "input_json_delta", "partial_json": ""}
        thinking, signature = (sent[len(pieces) + k]["event"]["delta"] for k in (1, 2))
        assert thinking == {"type": "thinking_delta", "thinking": ""}
        assert signature == {"type": "signature_delta", "signature": ""}
        # The whole-message frame keeps its text, masked as before.
        final = sent[-1]["message"]["content"][0]["text"]
        assert final and "<redacted>" in final


def test_drop_delta_text_leaves_other_frames_alone():
    stop_event = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
    stop = {"type": "stream_event", "event": stop_event}
    assert hosted._drop_delta_text(stop) is stop  # not a content delta: stop reason kept
    plain = {"type": "assistant", "message": {"content": []}}
    assert hosted._drop_delta_text(plain) is plain
    odd = {"type": "stream_event", "event": "not a dict"}
    assert hosted._drop_delta_text(odd) is odd
    no_delta = {"type": "stream_event", "event": {"type": "content_block_delta"}}
    assert hosted._drop_delta_text(no_delta) is no_delta
    nested = _delta(0, {"type": "citations_delta", "citation": {"type": "x", "cited_text": "t"}})
    out = hosted._drop_delta_text(nested)["event"]["delta"]
    assert out == {"type": "citations_delta", "citation": {"type": "x", "cited_text": ""}}
    listed = hosted._drop_delta_text(_delta(0, {"type": "t", "parts": ["a", 1, {"type": 3}]}))
    assert listed["event"]["delta"] == {"type": "t", "parts": ["", 1, {"type": 3}]}
    deep: dict = {"type": "text_delta"}
    node = deep
    for _ in range(hosted._REDACT_MAX_DEPTH + 5):
        node["x"] = {}
        node = node["x"]
    assert hosted._REDACT_TOO_DEEP in json.dumps(hosted._drop_delta_text(_delta(0, deep)))


@pytest.mark.parametrize(
    ("odd", "emptied"),
    [(_KNOWN_ID, ""), ([_KNOWN_ID[:9], _KNOWN_ID[9:]], []), (12345, None), (None, None)],
)
def test_drop_delta_text_empties_a_delta_that_is_not_an_object(odd, emptied):
    """A future or broken CLI shape fails closed: the whole delta goes, never passed on."""
    frame = {"type": "stream_event", "event": {"type": "content_block_delta", "delta": odd}}
    if isinstance(odd, str | list):
        assert _leaks_known(json.dumps(odd).replace('", "', ""))  # positive control
    out = hosted._drop_delta_text(frame)
    assert out["event"] == {"type": "content_block_delta", "delta": emptied}


def test_drop_delta_text_does_not_change_its_input():
    import copy

    frame = _delta(0, {"type": "text_delta", "text": _KNOWN_ID, "extra": [{"k": "v"}]})
    before = copy.deepcopy(frame)
    out = hosted._drop_delta_text(frame)
    assert frame == before  # the parsed frame other code may still hold is untouched
    assert out["event"]["delta"] == {"type": "text_delta", "text": "", "extra": [{"k": ""}]}


async def test_delta_frames_from_the_reattach_backlog_carry_no_text(fake_claustrum):
    """Deltas the daemon buffered while Clauster was away arrive through reattach: emptied too."""
    from clauster import redact

    redact.remember_known_values("iid-1", _KNOWN_ID)
    pieces = [_KNOWN_ID[i : i + 5] for i in range(0, len(_KNOWN_ID), 5)]
    lines = [_delta(0, {"type": "text_delta", "text": p}) for p in pieces]
    assert _leaks_known(_delta_texts(lines))  # positive control
    fake = await fake_claustrum()
    for line in lines:  # buffered on the daemon before any session attaches
        await fake.emit(_PID, "stdout", (json.dumps(line) + "\n").encode())
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        session = HostedSession(client, _PID, _BIN)
        await session.reattach(0)
        await wait_until(lambda: len(_frames(session)) >= len(lines) or None)
        frames = _frames(session)
    assert len(frames) == len(lines)
    assert not _leaks_known(_delta_texts(frames))
    assert all(f["event"]["delta"] == {"type": "text_delta", "text": ""} for f in frames)


# -- reconnect: rebind running sessions over a new connection (TASK-518) -----


def _json_line(frame: dict) -> bytes:
    return (json.dumps(frame) + "\n").encode()


@asynccontextmanager
async def _dropped(fake, client):
    """Drop every daemon connection, then yield a fresh connected client."""
    fake.disconnect_all()
    await asyncio.wait_for(client.wait_lost(), timeout=2.0)
    async with ClaustrumClient(fake.socket_path, fake.token) as fresh:
        yield fresh


async def test_live_session_keeps_streaming_across_a_connection_drop(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        queue = session.subscribe()
        await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 1}))
        assert (await _drain_until(queue, "frame"))["frame"]["n"] == 1
        # A prompt parked before the drop, and a line cut in half by it.
        prompt = {
            "type": "control_request",
            "request_id": "perm-1",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
        }
        await fake.emit(pid, "stdout", _json_line(prompt))
        await _drain_until(queue, "control_request")
        half = await fake.emit(pid, "stdout", b'{"type": "assistant", ')
        await wait_until(lambda: client.stream(pid).last_seq == half)

        async with _dropped(fake, client) as fresh:
            await fake.emit(pid, "stdout", b'"n": 2}\n')  # while nobody is attached
            await mgr.rebind_all(fresh)
            assert session.client is fresh
            assert mgr.session(pid) is session  # moved in place, not rebuilt
            assert (await _drain_until(queue, "frame"))["frame"]["n"] == 2
            await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 3}))
            assert (await _drain_until(queue, "frame"))["frame"]["n"] == 3
            assert mgr.get_instance(pid).status is InstanceStatus.RUNNING
            # The prompt that waited through the drop is still answerable.
            await mgr.respond(pid, "perm-1", {"behavior": "deny", "message": "no"})
            await wait_until(
                lambda: [f for f in _stdin_frames(fake, pid) if f["type"] == "control_response"]
            )
            assert fake.calls.count("process.reattach") == 1
            await mgr.stop(pid, connect=None)


async def test_rebind_skips_sessions_already_on_the_client_or_ended(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        await mgr.rebind_all(client)  # same client: nothing to move
        assert "process.reattach" not in fake.calls
        await fake.emit_exit(inst.claustrum_process_id, 0)
        await wait_until(lambda: mgr.session(inst.claustrum_process_id).status == "stopped")
        async with _dropped(fake, client) as fresh:
            await mgr.rebind_all(fresh)
        assert "process.reattach" not in fake.calls


async def test_failed_reattach_after_a_drop_is_a_visible_error(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        queue = mgr.session(pid).subscribe()
        async with _dropped(fake, client) as fresh:
            fake.forget(pid)  # the daemon no longer has the process
            await mgr.rebind_all(fresh)
        lost = await _drain_until(queue, "lost")
        assert "no longer has this session" in lost["reason"]
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.ERROR  # never a silent "running" row
        assert "no longer has this session" in (row.error_detail or "")
        assert mgr.session(pid) is None  # retired, so Resume starts clean


async def test_failed_reattach_of_a_live_orphan_offers_kill(fake_claustrum, monkeypatch):
    async def _orphan(_instance):
        return True

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        async with _dropped(fake, client) as fresh:
            fake.forget(pid)
            await mgr.rebind_all(fresh)
        row = mgr.get_instance(pid)
        assert row.is_orphan and row.status is InstanceStatus.CRASHED
        assert "Kill" in (row.error_detail or "")


async def test_rebind_rpc_failure_is_a_visible_error(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        queue = mgr.session(pid).subscribe()
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            fresh._request_timeout = 0.05
            await mgr.rebind_all(fresh)
        assert (await _drain_until(queue, "lost"))["reason"].startswith(
            "claustrum connection lost; reattach failed"
        )
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.ERROR
        assert "reattach failed" in (row.error_detail or "")
        assert mgr.session(pid) is None
        # The new connection still works, so the agent is ended over it: an ERROR row
        # that Resume accepts must not have a live agent behind it.
        assert {"id": pid, "signal": "KILL"} in fake.killed


async def test_cancelled_rebind_latches_an_error(fake_claustrum):
    # The reconnect hook can be cancelled (shutdown). The session must not be left
    # "running" with no pump and no stream.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        session = mgr.session(inst.claustrum_process_id)
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            task = asyncio.create_task(session.rebind(fresh))
            await wait_until(lambda: "process.reattach" in fake.calls)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert session.status is InstanceStatus.ERROR
        assert session._pump_task is None


async def test_rebind_after_aclose_does_nothing(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        async with _dropped(fake, client) as fresh:
            await mgr.aclose()
            await mgr.rebind_all(fresh)
            await mgr.fail_unreachable("late")
        assert "process.reattach" not in fake.calls
        assert mgr.session(inst.claustrum_process_id).status is InstanceStatus.RUNNING


async def test_rebind_onto_a_client_that_is_already_lost_does_nothing(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        await _spawn(mgr, client)
        async with _dropped(fake, client) as fresh:
            await fresh.ping()  # a round trip, so the fake has registered it
            fake.disconnect_all()
            await asyncio.wait_for(fresh.wait_lost(), timeout=2.0)
            await mgr.rebind_all(fresh)
        assert "process.reattach" not in fake.calls


async def test_a_retried_restore_also_rebinds_sessions_left_on_the_dead_connection(
    fake_claustrum,
):
    # A pass that stopped on a dropped connection leaves the store unrestored but can
    # already have attached sessions to that connection. The retry skips them, so the
    # hook must rebind them too, or they stay "running" on the dead client (Greptile).
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        mgr._restored = False  # the state such a stopped pass leaves behind
        async with _dropped(fake, client) as fresh:
            await fresh.ping()
            await mgr.on_connected(fresh, history_for=None)
            assert mgr.session(pid).client is fresh
        assert "process.reattach" in fake.calls


async def test_rebind_onto_a_client_that_was_closed_does_nothing(fake_claustrum):
    # A queued hook can run after a newer ensure() closed this connection; close() does
    # not mark it lost, so the guard must read is_open (Greptile on PR 1834).
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        async with _dropped(fake, client) as fresh:
            await fresh.ping()
            await fresh.close()
            assert not fresh.lost
            await mgr.rebind_all(fresh)
        assert "process.reattach" not in fake.calls
        assert mgr.session(inst.claustrum_process_id) is not None


async def test_a_partial_line_before_a_replay_gap_is_dropped(fake_claustrum):
    # A held line head must not be glued onto the first bytes after evicted frames:
    # here that would turn a permission prompt into text nobody can answer.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        queue = session.subscribe()
        head = await fake.emit(pid, "stdout", b'{"type": "assist')
        await wait_until(lambda: client.stream(pid).last_seq == head)
        async with _dropped(fake, client) as fresh:
            await fake.emit(pid, "stdout", b'ant"}\n')  # evicted below
            prompt = {
                "type": "control_request",
                "request_id": "perm-9",
                "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
            }
            await fake.emit(pid, "stdout", _json_line(prompt))
            fake.evict_through(pid, head + 1)
            await mgr.rebind_all(fresh)
            event = await _drain_until(queue, "control_request")
        assert event["request_id"] == "perm-9"
        assert [r.request_id for r in session.pending_requests] == ["perm-9"]


def _freeze_pump(session) -> None:
    """Stop the pump so stream events stay queued, as if it had fallen behind."""
    session._pump_task.cancel()
    session._pump_task = asyncio.create_task(asyncio.sleep(3600))
    session._source = session._stream.subscribe()


async def test_replay_gap_after_a_drop_is_shown_in_order(fake_claustrum):
    # The marker must sit between what the old connection delivered and the replay,
    # even when the pump had not routed the old event yet at the drop.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        await asyncio.sleep(0)
        _freeze_pump(session)
        await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 1}))
        await wait_until(lambda: not session._source.empty())
        async with _dropped(fake, client) as fresh:
            await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 2}))
            await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 3}))
            fake.evict_through(pid, 2)  # seq 2 is gone: firstSeq 3 > last seq 1 + 1
            await mgr.rebind_all(fresh)
            await wait_until(lambda: session.daemon_last_seq == 3)
            queue = session.subscribe()
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
        kinds = [
            (e["type"], e.get("frame", {}).get("n"), e.get("from_seq"), e.get("to_seq"))
            for e in events
            if e["type"] in ("frame", "gap")
        ]
        assert kinds == [
            ("frame", 1, None, None),
            ("gap", None, 1, 3),
            ("frame", 3, None, None),
        ]


async def test_rebind_routes_events_the_old_connection_left_undrained(fake_claustrum):
    # A frame the old reader queued but the pump never routed must come out first.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        await asyncio.sleep(0)
        _freeze_pump(session)
        await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 1}))
        await wait_until(lambda: not session._source.empty())
        async with _dropped(fake, client) as fresh:
            await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 2}))
            await mgr.rebind_all(fresh)
            await wait_until(lambda: session.daemon_last_seq == 2)
            queue = session.subscribe()
            frames = []
            while not queue.empty():
                event = queue.get_nowait()
                if event["type"] == "frame":
                    frames.append(event["frame"]["n"])
        assert frames == [1, 2]


async def test_rebind_refuses_a_session_that_is_not_running(fake_claustrum):
    async with _session(fake_claustrum) as (fake, session):
        await fake.emit_exit(_PID, 0)
        await wait_until(lambda: session.status == "stopped")
        with pytest.raises(HostedSessionError, match="cannot rebind"):
            await session.rebind(session.client)


async def test_fail_unreachable_marks_running_sessions_as_errors(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        live = await _spawn(mgr, client)
        ended = await _spawn(mgr, client, project="other")
        await fake.emit_exit(ended.claustrum_process_id, 0)
        await wait_until(lambda: mgr.session(ended.claustrum_process_id).status == "stopped")
        queue = mgr.session(live.claustrum_process_id).subscribe()
        await client.close()  # the daemon manager dropped the connection that ended
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert "reconnect failed" in (await _drain_until(queue, "lost"))["reason"]
        row = mgr.get_instance(live.claustrum_process_id)
        assert row.status is InstanceStatus.ERROR and "reconnect failed" in row.error_detail
        assert mgr.get_instance(ended.claustrum_process_id).status is InstanceStatus.STOPPED


async def test_rebind_logs_a_kill_that_also_fails(fake_claustrum, caplog):
    caplog.set_level(logging.WARNING, logger="clauster.hosted")
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.update({"process.reattach", "process.kill"})
            fresh._request_timeout = 0.05
            await mgr.rebind_all(fresh)
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR
        assert "could not end agent" in caplog.text


async def test_rebind_cut_by_another_drop_sends_no_kill(fake_claustrum):
    # The new connection died during the reattach: no kill can reach the agent over it,
    # and the row still fails visibly.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            task = asyncio.create_task(mgr.rebind_all(fresh))
            await wait_until(lambda: "process.reattach" in fake.calls)
            fake.disconnect_all()
            await asyncio.wait_for(task, timeout=2.0)
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR
        assert fake.killed == []


async def test_rebind_all_survives_a_non_daemon_fault_in_one_session(fake_claustrum, monkeypatch):
    # One session failing with something other than a daemon error must not leave the
    # rest of the loop on the dead client, and must still be killed and retired.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        bad = await _spawn(mgr, client)
        good = await _spawn(mgr, client, project="other")
        bad_pid, good_pid = bad.claustrum_process_id, good.claustrum_process_id
        async with _dropped(fake, client) as fresh:
            real_adopt = fresh.adopt_stream

            def adopt(stream):
                if stream.process_id == bad_pid:
                    raise RuntimeError("bug")
                real_adopt(stream)

            monkeypatch.setattr(fresh, "adopt_stream", adopt)
            await mgr.rebind_all(fresh)
            assert mgr.get_instance(bad_pid).status is InstanceStatus.ERROR
            assert "RuntimeError" in (mgr.get_instance(bad_pid).error_detail or "")
            assert mgr.session(bad_pid) is None
            assert {"id": bad_pid, "signal": "KILL"} in fake.killed
            assert mgr.session(good_pid).client is fresh
            assert mgr.get_instance(good_pid).status is InstanceStatus.RUNNING
            await mgr.stop(good_pid, connect=None)


async def test_rebind_finishing_after_aclose_detaches_again(fake_claustrum, monkeypatch):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        session = mgr.session(inst.claustrum_process_id)
        real_rebind = session.rebind

        async def rebind_then_close(new_client):
            result = await real_rebind(new_client)
            mgr._closing = True  # aclose() ran while the reattach was in flight
            return result

        monkeypatch.setattr(session, "rebind", rebind_then_close)
        async with _dropped(fake, client) as fresh:
            await mgr.rebind_all(fresh)
        assert session._pump_task is None  # no pump outlives the shutdown


async def test_rebind_honours_a_cancel_during_its_teardown(fake_claustrum):
    # _teardown() swallows CancelledError; a cancel aimed at the rebind itself (a
    # shutdown) during that await must still stop it, and the session fails closed.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        session = mgr.session(inst.claustrum_process_id)
        await asyncio.sleep(0)
        started = asyncio.Event()

        async def stubborn():
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)  # slow to stop, so the cancel lands meanwhile

        session._pump_task.cancel()
        session._pump_task = asyncio.create_task(stubborn())
        await started.wait()
        async with _dropped(fake, client) as fresh:
            task = asyncio.create_task(session.rebind(fresh))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert session.status is InstanceStatus.ERROR
        assert "process.reattach" not in fake.calls


async def test_persist_before_reattach_keeps_rows_it_never_loaded(fake_claustrum, tmp_path):
    # The store's save() prunes absent rows. A spawn on the first connection after a
    # failed startup connect must not delete the sessions reattach_all never loaded.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save({"old-session": {"project": "proj", "label": "hosted:proj"}})
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        assert mgr.restored is False
        inst = await _spawn(mgr, client)
        assert set(store.load()) == {"old-session", inst.claustrum_process_id}
        await fake.emit_exit(inst.claustrum_process_id, 0)
        await wait_until(lambda: mgr.session(inst.claustrum_process_id).status == "stopped")
        await mgr.forget(inst.claustrum_process_id, connect=None)
        assert set(store.load()) == {"old-session"}  # forget still prunes our own row
        await mgr.aclose()
        assert set(store.load()) == {"old-session"}

        # Once reattach_all has loaded the store, the registry is the whole truth.
        mgr2 = HostedManager(store)
        await mgr2.reattach_all(client)
        assert mgr2.restored is True
        await mgr2.forget("old-session", connect=None)
        assert store.load() == {}


async def test_rows_are_complete_only_after_a_restore_that_read_the_store(
    fake_claustrum, tmp_path, caplog
):
    # TASK-611.5: stream keeper retention trusts the list only when it holds every
    # stored session. A store that cannot be read gives no rows, which is not the same
    # as a store with no rows.
    class _Unreadable:
        def load(self):
            return {}

        def load_strict(self):
            raise OSError("hosted-state load failed: boom")

        def save(self, records):
            pass

    corrupt = HostedStateStore(tmp_path / "corrupt")
    (tmp_path / "corrupt").mkdir()
    (tmp_path / "corrupt" / HostedStateStore.FILENAME).write_bytes(b"{not json")
    readable = HostedStateStore(tmp_path / "ok")
    readable.save({"old-session": {"project": "proj", "label": "hosted:proj"}})
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        for store, complete in (
            (readable, True),
            (None, True),
            (_Unreadable(), False),
            (corrupt, False),
        ):
            mgr = HostedManager(store)
            assert mgr.rows_complete is False  # nothing restored yet
            with caplog.at_level("WARNING", logger="clauster.hosted"):
                await mgr.reattach_all(client)
            assert mgr.restored is True
            assert mgr.rows_complete is complete, store
            await mgr.aclose()
    assert "hosted-state load failed, degrading to empty" in caplog.text


_STOPPED_ROW = {"project": "proj", "label": "hosted:proj", "intentional_stop": True}


@pytest.mark.parametrize("db_locked", [True, False], ids=["db-locked", "read-only-fails"])
async def test_a_failed_startup_load_never_deletes_the_stored_rows(
    fake_claustrum, tmp_path, db_locked
):
    # TASK-624: the restore pass could not read the store, so the registry is empty. The
    # store's save() deletes every row absent from what it is given, so a later save of
    # that registry, once the database is writable again, wiped every stored row.
    from sqlalchemy.exc import SQLAlchemyError

    from clauster.db.persistence import Persistence

    persistence = Persistence(tmp_path)
    try:
        store = persistence.hosted_state_store()
        store.save({"old-a": _STOPPED_ROW, "old-b": _STOPPED_ROW})
        fake = await fake_claustrum()
        async with ClaustrumClient(fake.socket_path, fake.token) as client:
            mgr = HostedManager(store)
            if db_locked:  # a short lock: every read and write fails, then it lifts
                fails = mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("lock"))
            else:  # only the reads fail: the old restore pass saved {} here, now it skips
                fails = mock.patch.object(store, "load_strict", side_effect=OSError("boom"))
            with fails:
                await mgr.reattach_all(client)
            assert mgr.restored is True and mgr.rows_complete is False
            await mgr._persist()
            await mgr.aclose()
        assert set(store.load()) == {"old-a", "old-b"}
    finally:
        persistence.dispose()


async def test_a_persist_before_restore_never_reads_a_failed_load_as_no_rows(
    fake_claustrum, tmp_path
):
    # TASK-624, the same shape before any restore pass: the persist read the stored rows
    # with load(), which degrades a failed read to {}, and the save then deleted them all.
    store = HostedStateStore(tmp_path)
    store.save({"old": _STOPPED_ROW})
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        with (
            mock.patch.object(store, "load", return_value={}),
            mock.patch.object(store, "load_strict", side_effect=OSError("boom")),
        ):
            inst = await _spawn(mgr, client)
        assert set(store.load()) == {"old"}
        await mgr._persist()  # the store is readable again
        assert set(store.load()) == {"old", inst.claustrum_process_id}
        await mgr.aclose()


async def test_a_new_session_after_a_failed_startup_load_is_saved_with_the_stored_rows(
    fake_claustrum, tmp_path, caplog
):
    # TASK-624: after a failed startup load, a new session's row is saved beside the
    # stored rows, never instead of them. While the store stays unreadable the save is
    # skipped with a warning, and the next persist saves both. A later restore that
    # reads the store lists every row again and saves normally.
    from sqlalchemy.exc import SQLAlchemyError

    from clauster.db.persistence import Persistence

    persistence = Persistence(tmp_path)
    try:
        store = persistence.hosted_state_store()
        store.save({"old": _STOPPED_ROW})
        fake = await fake_claustrum()
        async with ClaustrumClient(fake.socket_path, fake.token) as client:
            mgr = HostedManager(store)
            with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("lock")):
                with caplog.at_level("WARNING", logger="clauster.hosted"):
                    await mgr.reattach_all(client)
                    inst = await _spawn(mgr, client)  # the store is still unreadable
            new = inst.claustrum_process_id
            assert "save skipped to keep them" in caplog.text
            assert set(store.load()) == {"old"}  # not saved yet, and nothing deleted
            await mgr._persist()  # the lock lifted: the next persist saves both
            assert set(store.load()) == {"old", new}
            await fake.emit_exit(new, 0)
            await wait_until(lambda: mgr.session(new).status == "stopped")
            await mgr.forget(new, connect=None)
            assert set(store.load()) == {"old"}  # forget still prunes our own row
            await mgr.aclose()
            assert set(store.load()) == {"old"}

            # A restore that reads the store lists every row, so the registry is the
            # whole truth again and a forget prunes a stored row.
            mgr2 = HostedManager(store)
            await mgr2.reattach_all(client)
            assert mgr2.rows_complete is True
            await mgr2.forget("old", connect=None)
            assert store.load() == {}
            await mgr2.aclose()
    finally:
        persistence.dispose()


async def test_on_connected_restores_first_then_rebinds(fake_claustrum, monkeypatch):
    calls: list[str] = []
    async with _manager(fake_claustrum) as (_fake, client, mgr):

        async def rebind_all(_client):
            calls.append("rebind_all")

        monkeypatch.setattr(mgr, "rebind_all", rebind_all)
        await mgr.on_connected(client, history_for=None)  # nothing restored yet
        # The restore runs first, then the rebind (a no-op for the sessions the pass
        # just attached to this client).
        assert mgr.restored is True and calls == ["rebind_all"]
        await mgr.on_connected(client, history_for=None)
        assert calls == ["rebind_all", "rebind_all"]


async def test_a_hook_during_the_startup_restore_waits_and_rebinds(fake_claustrum, monkeypatch):
    # The connection dropped while the startup reattach_all was still running: the hook
    # must not start a second restore pass over the same rows.
    async with _manager(fake_claustrum) as (_fake, client, mgr):
        gate = asyncio.Event()
        real = mgr._reattach_all_locked
        passes: list[str] = []

        async def slow_restore(c, *, history_for=None):
            passes.append("restore")
            await gate.wait()
            return await real(c, history_for=history_for)

        async def rebind_all(_client):
            passes.append("rebind")

        monkeypatch.setattr(mgr, "_reattach_all_locked", slow_restore)
        monkeypatch.setattr(mgr, "rebind_all", rebind_all)
        startup = asyncio.create_task(mgr.reattach_all(client))
        await wait_until(lambda: passes)
        hook = asyncio.create_task(mgr.on_connected(client, history_for=None))
        await asyncio.sleep(0.05)
        assert passes == ["restore"]  # the hook waits for the lock
        gate.set()
        await asyncio.wait_for(asyncio.gather(startup, hook), timeout=2.0)
        assert passes == ["restore", "rebind"]


async def test_restore_skips_a_session_that_is_already_attached(fake_claustrum, tmp_path):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        await mgr.reattach_all(client)  # the stored row is this live session
        assert mgr.session(pid) is session
        assert "process.reattach" not in fake.calls
        await mgr.aclose()


async def test_resume_refuses_a_row_a_restore_is_still_reattaching(fake_claustrum):
    async with _manager(fake_claustrum) as (_fake, _client, mgr):
        row = RemoteControlInstance(
            project="proj",
            label="hosted:proj",
            channel="hosted",
            claustrum_process_id="restoring",
            claude_session_uuid="0b0c4f5e-1d2a-4b3c-8d9e-0f1a2b3c4d5e",
            status=InstanceStatus.STARTING,
        )
        mgr._instances["restoring"] = row
        with pytest.raises(HostedSessionError, match="still running"):
            await mgr.resume(_client, "restoring", cwd="/tmp/proj", claude_binary=_BIN)


async def test_spawn_registers_before_the_proc_reads(fake_claustrum, monkeypatch):
    # A drop during the /proc hops must find the new session in the registry.
    seen: list[bool] = []
    async with _manager(fake_claustrum) as (fake, client, mgr):

        def pair(pid):
            seen.append(any(s.agent_pid == pid for s in mgr._sessions.values()))
            return (None, None)

        monkeypatch.setattr(procutil, "proc_start_pair", pair)
        fake.support_want_pid = True  # the fake answers pid 4242, so the hops run
        await _spawn(mgr, client)
        assert seen == [True]


async def test_restore_finishing_after_aclose_detaches(fake_claustrum, tmp_path, monkeypatch):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        first = HostedManager(store)
        inst = await _spawn(first, client)
        pid = inst.claustrum_process_id
        await first.aclose()
        mgr = HostedManager(store)
        real_reattach = HostedSession.reattach

        async def reattach_then_close(self, from_seq=0, *, history_loader=None):
            result = await real_reattach(self, from_seq, history_loader=history_loader)
            mgr._closing = True  # aclose() ran while this pass was in flight
            return result

        monkeypatch.setattr(HostedSession, "reattach", reattach_then_close)
        await mgr.reattach_all(client)
        assert mgr.session(pid)._pump_task is None  # no pump outlives the shutdown


async def test_restore_stops_at_aclose(fake_claustrum, tmp_path):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save({"old": {"project": "proj", "label": "hosted:proj"}})
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.aclose()
        await mgr.reattach_all(client)
        assert "process.reattach" not in fake.calls
        assert set(store.load()) == {"old"}  # the unreached row is not pruned
        assert mgr.restored is False


async def test_no_orphan_probe_after_an_accepted_kill(fake_claustrum, monkeypatch):
    # The agent was just killed, so it must not be offered as a surviving orphan.
    async def _orphan(_instance):
        return True

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            fresh._request_timeout = 0.05
            await mgr.rebind_all(fresh)
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.ERROR and not row.is_orphan


async def test_no_kill_during_shutdown(fake_claustrum, monkeypatch):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        session = mgr.session(inst.claustrum_process_id)
        real_rebind = session.rebind

        async def close_then_fail(new_client):
            mgr._closing = True
            return await real_rebind(new_client)

        monkeypatch.setattr(session, "rebind", close_then_fail)
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            fresh._request_timeout = 0.05
            await mgr.rebind_all(fresh)
        assert fake.killed == []  # the agent survives the restart


async def test_lost_reasons_are_redacted(fake_claustrum, monkeypatch):
    # The `lost` event goes to the browser and error_detail to disk: both pass through
    # redact_for_disk, because a daemon error text can quote anything.
    secret = "sk-ant-api03-" + "A" * 40
    async with _manager(fake_claustrum) as (fake, client, mgr):
        a = await _spawn(mgr, client)
        queue = mgr.session(a.claustrum_process_id).subscribe()
        async with _dropped(fake, client) as fresh:

            def adopt(_stream):
                raise ClaustrumError(f"boom {secret}")

            monkeypatch.setattr(fresh, "adopt_stream", adopt)
            await mgr.rebind_all(fresh)
        lost = await _drain_until(queue, "lost")
        assert secret not in lost["reason"]
        assert secret not in (mgr.get_instance(a.claustrum_process_id).error_detail or "")
    # fail_unreachable's reason too.
    async with _manager(fake_claustrum) as (_fake2, client2, mgr2):
        c = await _spawn(mgr2, client2)
        await client2.close()  # the daemon manager dropped the connection that ended
        await mgr2.fail_unreachable(f"reconnect failed: {secret}")
        detail = mgr2.get_instance(c.claustrum_process_id).error_detail or ""
        assert "reconnect failed" in detail and secret not in detail


async def test_restore_pass_on_a_dropped_connection_leaves_the_rows_for_the_next_one(
    fake_claustrum, tmp_path, monkeypatch
):
    # A queued hook can hand the restore pass a connection that already dropped or was
    # closed for a newer one. The pass must not mark the stored rows lost over it: it
    # stops, leaves the store unrestored, and the next connection's hook reattaches them.
    async def _orphan(_instance):  # pragma: no cover - must not be reached
        raise AssertionError("no row is classified over a dead connection")

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save({"old": {"project": "proj", "label": "hosted:proj", "agent_pid": 4242}})
    fake = await fake_claustrum()
    for close_it in (False, True):
        client = ClaustrumClient(fake.socket_path, fake.token)
        await client.connect()
        await client.ping()
        if close_it:
            await client.close()
            assert not client.lost
        else:
            fake.disconnect_all()
            await asyncio.wait_for(client.wait_lost(), timeout=2.0)
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        assert mgr.get_instance("old") is None
        assert not mgr.restored
        assert "old" in store.load()
        await client.close()


async def test_reattach_write_failure_before_eof_probes_for_an_orphan(
    fake_claustrum, tmp_path, monkeypatch
):
    # The write of process.reattach can fail before the reader sees the EOF, so the client
    # is not yet marked lost. That is still a dropped connection: probe for a survivor.
    async def _orphan(_instance):
        return True

    async def _write_fails(self, *_args, **_kwargs):
        raise DaemonUnreachable("claustrum write failed for process.reattach")

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    monkeypatch.setattr(HostedSession, "reattach", _write_fails)
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save({"old": {"project": "proj", "label": "hosted:proj", "agent_pid": 4242}})
    fake = await fake_claustrum()
    client = ClaustrumClient(fake.socket_path, fake.token)
    await client.connect()
    assert not client.lost
    mgr = HostedManager(store)
    await mgr.reattach_all(client)
    row = mgr.get_instance("old")
    assert row.is_orphan and row.status is InstanceStatus.CRASHED
    await client.close()


async def test_fail_unreachable_spares_a_session_on_a_newer_connection(fake_claustrum):
    # The hook runs queued behind earlier ones: a later ensure() may have connected and
    # spawned in the meantime. Only sessions on the dead connection are retired.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        old = await _spawn(mgr, client)
        async with _dropped(fake, client) as fresh:
            await client.close()  # the daemon manager dropped the dead client
            new = await _spawn(mgr, fresh, project="other")
            await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
            assert mgr.get_instance(old.claustrum_process_id).status is InstanceStatus.ERROR
            assert mgr.get_instance(new.claustrum_process_id).status is InstanceStatus.RUNNING
            assert mgr.session(new.claustrum_process_id) is not None
            await fake.emit_exit(new.claustrum_process_id, 0)
            await wait_until(lambda: mgr.session(new.claustrum_process_id).status == "stopped")


async def test_a_retired_row_keeps_the_session_uuid_captured_since_the_last_sync(
    fake_claustrum,
):
    # The init frame's session id lives only on the session until a poll syncs it; the
    # retire must copy it before the session leaves, or the error row loses Resume.
    sid = "0b0c4f5e-1d2a-4b3c-8d9e-0f1a2b3c4d5e"
    async with _manager(fake_claustrum) as (fake, client, mgr):
        inst = await _spawn(mgr, client)
        pid = inst.claustrum_process_id
        session = mgr.session(pid)
        await fake.emit(
            pid, "stdout", _json_line({"type": "system", "subtype": "init", "session_id": sid})
        )
        await wait_until(lambda: session.claude_session_uuid == sid)
        assert mgr._instances[pid].claude_session_uuid is None  # not synced yet
        async with _dropped(fake, client) as fresh:
            fake.forget(pid)
            await mgr.rebind_all(fresh)
        row = mgr.get_instance(pid)
        assert mgr.session(pid) is None and row.status is InstanceStatus.ERROR
        assert row.claude_session_uuid == sid and row.claude_session_uuid_usable


async def test_forget_before_the_unloaded_snapshot_still_removes_the_row(tmp_path):
    # A row a late restore pass loaded is forgotten before any persist read the store:
    # that forget's own persist must not keep the old record as an unloaded row.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fields = {"project": "proj", "label": "hosted:proj", "intentional_stop": True}
    store.save({"old": fields})
    mgr = HostedManager(store)
    row = mgr._instance_from_record("old", fields)
    row.status = InstanceStatus.STOPPED
    mgr._instances["old"] = row  # what a restore pass that is still running leaves
    assert mgr._unloaded is None and mgr.restored is False
    await mgr.forget("old", connect=None)
    assert "old" not in store.load()
    await mgr.aclose()
    assert "old" not in store.load()  # nor at shutdown


class _RefusingReattachClient(_BoomReattachClient):
    """A healthy connection whose daemon refuses the reattach with an RPC error."""

    async def reattach(self, process_id, from_seq=0):
        raise RpcError(-32602, "Invalid params")


async def test_manager_reattach_rpc_error_on_a_healthy_connection_is_a_plain_error(
    fake_claustrum, tmp_path, monkeypatch
):
    # The daemon answered, so the connection is fine: no orphan probe, a plain ERROR row.
    async def _orphan(_instance):  # pragma: no cover - must not be reached
        raise AssertionError("no orphan probe for a refused reattach")

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    fake = await fake_claustrum()
    store = HostedStateStore(tmp_path)
    pid = await _spawn_gen1(fake, store)
    mgr = HostedManager(store)
    await mgr.reattach_all(_RefusingReattachClient())
    inst = mgr.get_instance(pid)
    assert inst.status is InstanceStatus.ERROR and not inst.is_orphan
    assert "reattach failed" in (inst.error_detail or "")
    assert "Invalid params" in inst.error_detail


async def test_a_restore_pass_skips_a_row_forgotten_while_it_ran(tmp_path):
    # The pass reads the store once. A row the operator forgot (or resumed) after that
    # read must not come back from the stale record (review catch on PR 1834).
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save(
        {
            "a": {"project": "proj", "label": "hosted:proj"},
            "b": {"project": "proj", "label": "hosted:proj"},
        }
    )
    mgr = HostedManager(store)
    mgr._removed.add("b")  # what forget() leaves behind
    await mgr.reattach_all(_BoomReattachClient())
    assert mgr.get_instance("a") is not None
    assert mgr.get_instance("b") is None
    assert "b" not in store.load()


async def test_reattach_all_after_a_hook_restored_does_not_run_a_second_pass(tmp_path):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save({"a": {"project": "proj", "label": "hosted:proj"}})
    mgr = HostedManager(store)
    client = _BoomReattachClient()
    await mgr.reattach_all(client)
    first = mgr.get_instance("a")
    store.save({"a": {"project": "proj", "label": "hosted:proj"}, "c": {"project": "proj"}})
    await mgr.reattach_all(client)
    assert mgr.get_instance("c") is None
    assert mgr.get_instance("a") is first


# -- a fault in the pump's failure path (TASK-460) ----------------------------


def _break_emit(monkeypatch, session) -> None:
    """Make every ``_emit`` raise, so the pump's failure path faults too (a double fault)."""

    def _emit(_payload):
        raise RuntimeError("emit broke")

    monkeypatch.setattr(session, "_emit", _emit)


async def _double_fault(fake, mgr, monkeypatch, pid) -> HostedSession:
    """Fault ``pid``'s pump inside its own failure path; return the session."""
    session = mgr.session(pid)
    pump = session._pump_task
    _break_emit(monkeypatch, session)
    await fake.emit(pid, "stdout", _json_line({"type": "assistant", "n": 1}))
    await wait_until(pump.done)
    assert isinstance(pump.exception(), RuntimeError)  # the fault ended the pump task
    return session


@pytest.mark.parametrize("op", ["stop", "detach"])
async def test_a_fault_in_the_pump_failure_path_does_not_escape(
    fake_claustrum, monkeypatch, caplog, op
):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        session = await _double_fault(fake, mgr, monkeypatch, pid)
        # The failure path latched ERROR and sent its kill before the fault.
        assert session.status == "error"
        assert {"id": pid, "signal": "KILL"} in fake.killed
        with caplog.at_level(logging.ERROR, logger="clauster.hosted"):
            if op == "stop":
                # An ERROR row: the Stop ends its agent through the daemon first (TASK-539).
                row = await mgr.stop(pid, connect=_connect_to(client))
                assert row.status is InstanceStatus.ERROR
                # The kill was accepted, so the reason is the fault alone.
                assert row.error_detail == "internal error (RuntimeError)"
            else:
                await session.detach()
        assert session._pump_task is None
        assert "failed in its failure path" in caplog.text


async def test_aclose_persists_every_session_after_a_pump_double_fault(
    fake_claustrum, tmp_path, monkeypatch
):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        bad = (await _spawn(mgr, client)).claustrum_process_id
        good = (await _spawn(mgr, client, project="other")).claustrum_process_id
        await _double_fault(fake, mgr, monkeypatch, bad)
        seq = await fake.emit(good, "stdout", _json_line({"type": "assistant", "n": 2}))
        await wait_until(lambda: mgr.session(good).daemon_last_seq == seq)
        # The faulted session is detached first; the fault must not skip the rest.
        await mgr.aclose()
        assert store.load()[good]["daemon_last_seq"] == seq
        assert mgr.session(good)._pump_task is None


# -- an ERROR row that may still own a live agent (TASK-461) ------------------

_RESUME_UUID = "11111111-2222-4333-8444-555555555555"


async def _with_uuid(fake, mgr, pid) -> None:
    init = {"type": "system", "subtype": "init", "session_id": _RESUME_UUID}
    await fake.emit(pid, "stdout", _json_line(init))
    await wait_until(lambda: mgr.session(pid).claude_session_uuid == _RESUME_UUID)


async def test_a_failed_kill_after_a_pump_failure_is_on_the_row_and_blocks_resume(
    fake_claustrum, monkeypatch
):
    fake = await fake_claustrum()
    running_at_spawn: list[dict[str, bool]] = []
    real_spawn = fake._m_process_spawn

    async def _spawn_spy(request_id, params, writer):
        running_at_spawn.append({p: proc.running for p, proc in fake._processes.items()})
        await real_spawn(request_id, params, writer)

    monkeypatch.setattr(fake, "_m_process_spawn", _spawn_spy)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager()
        try:
            pid = (await _spawn(mgr, client)).claustrum_process_id
            await _with_uuid(fake, mgr, pid)
            real_kill = client.kill

            async def _no_kill(*_args, **_kwargs):
                raise RpcError(-32603, "operation not permitted")

            monkeypatch.setattr(client, "kill", _no_kill)
            _poison_redactor(monkeypatch)
            await fake.emit(pid, "stdout", _POISON)
            await wait_until(lambda: mgr.session(pid).status == "error")
            await wait_until(mgr.session(pid)._pump_task.done)
            row = mgr.get_instance(pid)
            assert row.status is InstanceStatus.ERROR
            # Visible on the row, not only in the log.
            assert "internal error (RuntimeError)" in (row.error_detail or "")
            assert "could not end the agent" in (row.error_detail or "")
            # The agent may live, and the daemon will not end it: Resume refuses.
            with pytest.raises(HostedSessionError, match="may still be running"):
                await mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)
            assert len(fake.spawned) == 1  # no second agent
            assert mgr.get_instance(pid) is not None  # the row stays, retryable
            # Once the daemon takes the kill, Resume ends the old agent first, then spawns.
            monkeypatch.setattr(client, "kill", real_kill)
            resumed = await mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)
            assert resumed.status is InstanceStatus.RUNNING
            assert {"id": pid, "signal": "KILL"} in fake.killed
            assert running_at_spawn[-1][pid] is False
        finally:
            await mgr.aclose()


async def test_resume_of_an_error_row_with_no_session_kills_by_id_first(
    fake_claustrum, tmp_path, monkeypatch
):
    # A reattach the daemon refused leaves an ERROR row whose agent may still run.
    async def _refuse(self, *_args, **_kwargs):
        raise RpcError(-32602, "Invalid params")

    store = HostedStateStore(tmp_path / "hosted_state.json")
    store.save(
        {"old": {"project": "proj", "label": "hosted:proj", "claude_session_uuid": _RESUME_UUID}}
    )
    fake = await fake_claustrum()
    answered: list[str] = []
    answered_at_spawn: list[list[str]] = []
    real_spawn = fake._m_process_spawn

    async def _spawn_spy(request_id, params, writer):
        answered_at_spawn.append(list(answered))
        await real_spawn(request_id, params, writer)

    monkeypatch.setattr(fake, "_m_process_spawn", _spawn_spy)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        real_kill = client.kill

        async def _late_kill(process_id, **kwargs):
            # The fake handles a connection's requests in order; a real daemon does not.
            # A reply that reaches Clauster late models that: a Resume that only wrote
            # the kill would send its spawn before this returns.
            result = await real_kill(process_id, **kwargs)
            await asyncio.sleep(0.05)
            answered.append(process_id)
            return result

        monkeypatch.setattr(client, "kill", _late_kill)
        mgr = HostedManager(store)
        with monkeypatch.context() as patch:
            patch.setattr(HostedSession, "reattach", _refuse)
            await mgr.reattach_all(client)
        assert mgr.get_instance("old").status is InstanceStatus.ERROR
        resumed = await mgr.resume(client, "old", cwd="/tmp/proj", claude_binary=_BIN)
        assert fake.killed == [{"id": "old", "signal": "KILL"}]
        assert answered_at_spawn == [["old"]]  # the answer came before the spawn
        await mgr.stop(resumed.claustrum_process_id, connect=None)
        await mgr.aclose()


# -- rows lost to the connection are reattached on the next one (TASK-526) -----


async def _three_stored_sessions(fake, store) -> list[str]:
    """Spawn three sessions through a first manager generation, then detach them."""
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        first = HostedManager(store)
        pids = [
            (await _spawn(first, client, project=f"p{n}")).claustrum_process_id for n in range(3)
        ]
        await first.aclose()
    return pids


@pytest.mark.parametrize("how", ["hang", "drop"])
async def test_a_restore_pass_cut_partway_reattaches_the_rest_on_the_next_connection(
    fake_claustrum, tmp_path, how
):
    # "hang": the 2nd and 3rd reattach time out on a connection that still looks open,
    # so the pass ends and marks the store restored. "drop": the daemon ends the
    # connection on the 2nd reattach, so the pass stops early. Either way the rows the
    # pass did not reattach come back on the next connection. Only "hang" needs the
    # retry set: for "drop" the unrestored store already makes the next hook run the
    # pass again (TASK-518), so that case guards against a regression.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pids = await _three_stored_sessions(fake, store)  # sends no process.reattach
    fake.fail_after["process.reattach"] = (1, how)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        client._request_timeout = 1.0
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        rows = [mgr.get_instance(p) for p in pids]
        assert [r.status for r in rows if r is not None].count(InstanceStatus.RUNNING) == 1
        assert mgr.restored is (how == "hang")
        # A hook over the same slow connection does not wait out the timeouts again.
        reattaches = fake.calls.count("process.reattach")
        await mgr.on_connected(client, history_for=None)
        assert fake.calls.count("process.reattach") == reattaches
        fake.fail_after.clear()
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            for pid in pids:
                row = mgr.get_instance(pid)
                assert row.status is InstanceStatus.RUNNING and not row.is_orphan
                assert row.error_detail is None
                assert mgr.session(pid).client is again
            assert mgr.restored
            assert set(store.load()) == set(pids)
            for pid in pids:
                await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_a_rebind_cut_by_another_drop_reattaches_on_the_next_connection(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        async with _dropped(fake, client) as fresh:
            fake.hang_methods.add("process.reattach")
            task = asyncio.create_task(mgr.rebind_all(fresh))
            await wait_until(lambda: "process.reattach" in fake.calls)
            fake.disconnect_all()
            await asyncio.wait_for(task, timeout=2.0)
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR
        assert fake.killed == []
        fake.hang_methods.clear()
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            assert mgr.get_instance(pid).status is InstanceStatus.RUNNING
            assert mgr.session(pid).client is again
            await mgr.stop(pid, connect=None)


async def test_a_session_the_failed_reconnect_lost_comes_back_on_a_later_connection(
    fake_claustrum,
):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR
        detail = mgr.get_instance(pid).error_detail
        # A hook handed a connection that is already closed retries nothing yet, and
        # keeps the row and its retry entry for the next one.
        await mgr.on_connected(client, history_for=None)
        assert "process.reattach" not in fake.calls
        assert set(mgr._reattach_retry) == {pid}
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.ERROR and row.error_detail == detail
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            assert mgr.get_instance(pid).status is InstanceStatus.RUNNING
            await mgr.stop(pid, connect=None)


async def test_the_retry_skips_rows_forgotten_or_killed_meanwhile(fake_claustrum, monkeypatch):
    async def _orphan(_instance):
        return True

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        forgotten = (await _spawn(mgr, client)).claustrum_process_id
        killed = (await _spawn(mgr, client, project="other")).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert mgr.get_instance(killed).is_orphan
        mgr.get_instance(forgotten).is_orphan = False  # an ERROR row Forget accepts
        await mgr.forget(forgotten, connect=None)
        await mgr.kill_orphan(killed, connect=None)
        assert mgr._reattach_retry == {}  # each one takes its row out of the retry set
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
        assert "process.reattach" not in fake.calls
        assert mgr.get_instance(forgotten) is None
        assert mgr.get_instance(killed).status is InstanceStatus.STOPPED


async def test_the_retry_skips_rows_forgotten_or_killed_while_it_runs(fake_claustrum, monkeypatch):
    # The loop walks a snapshot of the retry set: a row the operator forgot or killed
    # while an earlier row reattached must not be reattached after that.
    async def _orphan(_instance):
        return True

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pids = [
            (await _spawn(mgr, client, project=f"p{n}")).claustrum_process_id for n in range(3)
        ]
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        first, forgotten, killed = list(mgr._reattach_retry)
        assert sorted((first, forgotten, killed)) == sorted(pids)
        mgr.get_instance(forgotten).is_orphan = False  # an ERROR row Forget accepts
        real_reattach = HostedSession.reattach

        async def _reattach(self, from_seq=0, *, history_loader=None):
            if self.process_id == first:  # the operator acts while this one reattaches
                await mgr.forget(forgotten, connect=None)
                await mgr.kill_orphan(killed, connect=None)
            return await real_reattach(self, from_seq, history_loader=history_loader)

        monkeypatch.setattr(HostedSession, "reattach", _reattach)
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            assert fake.calls.count("process.reattach") == 1
            assert mgr.get_instance(forgotten) is None
            assert mgr.get_instance(killed).status is InstanceStatus.STOPPED
            assert mgr.get_instance(first).status is InstanceStatus.RUNNING
            await mgr.stop(first, connect=None)


async def test_a_retry_lost_again_on_a_slow_connection_leaves_the_rest_for_later(
    fake_claustrum,
):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pids = [
            (await _spawn(mgr, client, project=f"p{n}")).claustrum_process_id for n in range(2)
        ]
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        fake.fail_after["process.reattach"] = (0, "hang")
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            again._request_timeout = 0.3
            await mgr.on_connected(again, history_for=None)
            # The first one timed out: the second is not made to wait out the same one.
            assert fake.calls.count("process.reattach") == 1
            assert set(mgr._reattach_retry) == set(pids)


def _parked_prompt(request_id: str) -> bytes:
    return _json_line(
        {
            "type": "control_request",
            "request_id": request_id,
            "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
        }
    )


async def test_a_retried_session_parks_its_waiting_prompt_again(fake_claustrum):
    # The loss resolved the prompt locally, but no answer reached the agent, which still
    # waits on it. The replay starts past it, so the retry must park it again, or the
    # row reads "running" with a prompt that nobody can see or answer.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        old = mgr.session(pid)
        queue = old.subscribe()
        await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
        await _drain_until(queue, "control_request")
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert old.pending_requests == []  # resolved locally as interrupted
        last_seen = old.event_seq
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            new = mgr.session(pid)
            assert new is not old and new.status == "running"
            assert [r.request_id for r in new.pending_requests] == ["perm-1"]
            seq = new.event_seq
            new.repark(old.lost_requests)  # a prompt that is parked already stays as it is
            assert new.event_seq == seq and len(new.pending_requests) == 1
            # A new viewer (a page reload sends after=0) gets no false "output lost" for
            # the numbers that belonged to the retired session.
            fresh = new.subscribe()
            first = fresh.get_nowait()
            assert first["type"] == "control_request"
            # Numbered after the retired session's events, so a browser that reopens
            # the view with ?after=<its last seq> still gets the prompt.
            events = []
            reopened = new.subscribe(after_seq=last_seen)
            while not reopened.empty():
                events.append(reopened.get_nowait())
            assert [e["request_id"] for e in events if e["type"] == "control_request"] == [
                "perm-1"
            ]
            await mgr.respond(pid, "perm-1", {"behavior": "deny", "message": "no"})
            await wait_until(
                lambda: [f for f in _stdin_frames(fake, pid) if f["type"] == "control_response"]
            )
            await mgr.stop(pid, connect=None)


async def test_a_retry_through_an_unrestored_store_still_parks_the_prompt_again(
    fake_claustrum, tmp_path
):
    # Before the store is restored, the next hook runs the restore pass, which rebuilds
    # the retired row from its record. That pass must carry the retry entry too.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)  # the startup restore never ran
        try:
            pid = (await _spawn(mgr, client)).claustrum_process_id
            queue = mgr.session(pid).subscribe()
            await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
            await _drain_until(queue, "control_request")
            await mgr.persist()  # the stored cursor is past the prompt now
            await client.close()
            await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
            assert not mgr.restored
            async with ClaustrumClient(fake.socket_path, fake.token) as again:
                await mgr.on_connected(again, history_for=None)
                assert mgr.restored
                new = mgr.session(pid)
                assert new.status == "running"
                assert [r.request_id for r in new.pending_requests] == ["perm-1"]
                await mgr.stop(pid, connect=None)
        finally:
            await mgr.aclose()


async def test_a_retried_orphan_that_is_gone_now_is_no_longer_an_orphan(
    fake_claustrum, monkeypatch
):
    verdicts = iter([True, False])  # live at the loss, gone at the retry

    async def _orphan(_instance):
        return next(verdicts)

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert mgr.get_instance(pid).is_orphan
        fake.forget(pid)  # the daemon no longer has it either
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
        row = mgr.get_instance(pid)
        assert not row.is_orphan and row.status is InstanceStatus.CRASHED
        assert "no longer has this session" in (row.error_detail or "")


async def test_a_redactor_fault_in_the_failure_path_still_sends_the_kill(
    fake_claustrum, monkeypatch
):
    def _broken_redact(_text):
        raise RuntimeError("redactor broke")

    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        pump = mgr.session(pid)._pump_task
        _poison_redactor(monkeypatch)
        monkeypatch.setattr(hosted, "redact_for_disk", _broken_redact)
        await fake.emit(pid, "stdout", _POISON)
        await wait_until(pump.done)
        assert mgr.session(pid).status == "error"
        assert {"id": pid, "signal": "KILL"} in fake.killed


async def test_a_retried_session_that_ended_meanwhile_parks_nothing(fake_claustrum):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        queue = mgr.session(pid).subscribe()
        await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
        await _drain_until(queue, "control_request")
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        await fake.emit_exit(pid, 0)  # the agent ended while nobody was attached
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            new = mgr.session(pid)
            await wait_until(lambda: new.status == "stopped")
            assert new.pending_requests == []
            assert mgr.get_instance(pid).status is InstanceStatus.STOPPED


async def test_a_retry_that_hits_a_bug_keeps_the_row_and_goes_on(fake_claustrum, monkeypatch):
    # Not a daemon error: the row must not be left half-updated or dropped from the
    # retry set, and the next row is still retried.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        bad = (await _spawn(mgr, client)).claustrum_process_id
        good = (await _spawn(mgr, client, project="other")).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        before = mgr.get_instance(bad).model_copy()
        real_reattach = HostedSession.reattach

        async def _reattach(self, from_seq=0, *, history_loader=None):
            if self.process_id == bad:
                raise RuntimeError("bug")
            return await real_reattach(self, from_seq, history_loader=history_loader)

        monkeypatch.setattr(HostedSession, "reattach", _reattach)
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            row = mgr.get_instance(bad)
            assert (row.status, row.error_detail, row.is_orphan) == (
                before.status,
                before.error_detail,
                before.is_orphan,
            )
            assert bad in mgr._reattach_retry
            assert mgr.get_instance(good).status is InstanceStatus.RUNNING
            await mgr.stop(good, connect=None)


async def test_a_retry_the_daemon_refuses_keeps_the_orphan_offer(fake_claustrum, monkeypatch):
    # The orphan state is the evidence that makes Resume use the pid-gated kill. A retry
    # whose reattach is refused must not drop it before it knows the outcome.
    async def _orphan(_instance):
        return True

    async def _refuse(self, *_args, **_kwargs):
        raise RpcError(-32602, "Invalid params")

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert mgr.get_instance(pid).is_orphan
        monkeypatch.setattr(HostedSession, "reattach", _refuse)
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
        row = mgr.get_instance(pid)
        assert row.is_orphan and "Invalid params" in (row.error_detail or "")
        assert pid not in mgr._reattach_retry  # the daemon answered: not a connection loss


async def test_a_stop_that_loses_the_daemon_says_why_on_the_row(fake_claustrum, monkeypatch):
    async def _gone(*_args, **_kwargs):
        raise DaemonUnreachable("daemon gone")

    async with _session(fake_claustrum) as (_fake, session):
        monkeypatch.setattr(session._client, "kill", _gone)
        await session.stop()
        assert session.status == "error"
        assert session.error_detail == "stop failed: daemon gone"


async def test_a_stop_that_ends_in_error_is_not_saved_as_an_intentional_stop(
    fake_claustrum, monkeypatch
):
    # The agent may still run. A row saved as intentionally stopped would come back
    # STOPPED after a restart, skip the reattach, and let Resume skip its kill.
    async def _gone(*_args, **_kwargs):
        raise DaemonUnreachable("daemon gone")

    async with _manager(fake_claustrum) as (_fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        real_kill = client.kill
        monkeypatch.setattr(client, "kill", _gone)
        row = await mgr.stop(pid, connect=None)
        assert row.status is InstanceStatus.ERROR and not row.intentional_stop
        monkeypatch.setattr(client, "kill", real_kill)


async def test_lost_reasons_from_a_stop_and_a_pump_failure_are_redacted(
    fake_claustrum, monkeypatch
):
    # The `lost` event goes to the browser as it is, so its reason is redacted the same
    # way as the row's error_detail: a daemon error's text can quote anything.
    secret = "sk-ant-api03-" + "B" * 40

    async def _leaky(*_args, **_kwargs):
        raise DaemonUnreachable(f"boom {secret}")

    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()
        monkeypatch.setattr(session._client, "kill", _leaky)
        await session.stop()
        lost = await _drain_until(queue, "lost")
        assert lost["reason"].startswith("stop failed: boom") and secret not in lost["reason"]
    async with _session(fake_claustrum) as (fake, session):
        queue = session.subscribe()

        async def _refuse(*_args, **_kwargs):
            raise RpcError(-32602, f"refused {secret}")

        monkeypatch.setattr(session._client, "stdin", _refuse)
        await fake.emit(_PID, "stdout", _AUTO_ACK)  # the auto-ack's stdin write fails
        lost = await _drain_until(queue, "lost")
        assert "refused" in lost["reason"] and secret not in lost["reason"]
        assert secret not in (session.error_detail or "")


async def test_a_pump_that_dies_before_its_failure_path_latches_is_an_error(
    fake_claustrum, monkeypatch
):
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        session = mgr.session(pid)

        async def _broken(_reason):
            raise RuntimeError("failure path broke")

        monkeypatch.setattr(session, "_fail_closed", _broken)
        _poison_redactor(monkeypatch)
        pump = session._pump_task
        await fake.emit(pid, "stdout", _POISON)
        await wait_until(pump.done)
        assert session.status == "running"  # nothing latched it
        await session.detach()
        assert session.status == "error"  # no pump: never a silent "running" row
        assert mgr.get_instance(pid).error_detail == "internal error (RuntimeError)"


async def test_a_retried_orphan_that_reattaches_reads_running_again(fake_claustrum, monkeypatch):
    async def _orphan(_instance):
        return True

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_orphan))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert mgr.get_instance(pid).is_orphan
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            row = mgr.get_instance(pid)
            # Not an orphan any more: no Kill on a running card, and Forget's guard holds.
            assert row.status is InstanceStatus.RUNNING
            assert not row.is_orphan and row.error_detail is None
            await mgr.stop(pid, connect=None)


async def test_an_open_view_of_a_lost_session_is_told_to_reconnect(fake_claustrum):
    # The browser's socket reads the retired session's queue, and the `lost` event ended
    # the view (Greptile on PR 1854). When a retry brings the agent back, that queue gets
    # one `reattached` event so the view reconnects to the new session. Here the row is
    # lost twice: the first retry times out on a slow connection, and the entry must
    # still carry the prompt, the numbering and the viewers to the third connection.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        old = mgr.session(pid)
        view = old.subscribe()  # what ws_hosted holds for an open View
        await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
        await _drain_until(view, "control_request")
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        lost = await _drain_until(view, "lost")
        last_seen = old.event_seq
        assert lost["event_seq"] == last_seen  # what the browser holds as lastSeq
        fake.fail_after["process.reattach"] = (0, "hang")
        async with ClaustrumClient(fake.socket_path, fake.token) as slow:
            slow._request_timeout = 0.3
            await mgr.on_connected(slow, history_for=None)
        assert view.empty()  # nothing came back yet, so no reconnect is asked for
        assert mgr.get_instance(pid).status is not InstanceStatus.RUNNING
        fake.fail_after.clear()
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            event = await asyncio.wait_for(view.get(), timeout=1.0)
            assert event == {"type": "reattached"}  # no event_seq: the cursor stays put
            new = mgr.session(pid)
            assert new is not old and new.status == "running"
            # The view reconnects with ?after=<its last seq> and finds the prompt.
            reopened = new.subscribe(after_seq=last_seen)
            replayed = []
            while not reopened.empty():
                replayed.append(reopened.get_nowait())
            # Exactly from the next number: nothing skipped, and no false gap marker.
            assert replayed[0]["event_seq"] == last_seen + 1
            assert all(e["type"] != "gap" for e in replayed)
            requests = [e["request_id"] for e in replayed if e["type"] == "control_request"]
            assert requests == ["perm-1"]
            # A viewer that saw only part of the retired numbering did miss the rest.
            partial = new.subscribe(after_seq=1).get_nowait()
            assert (partial["type"], partial["from_seq"]) == ("gap", 1)
            await mgr.stop(pid, connect=None)


# -- Stop, Kill and Forget of an ERROR row end its agent first (TASK-539) ------


async def _refused_reattach_row(fake, store, client, monkeypatch) -> HostedManager:
    """Restore one stored row whose reattach the daemon refuses: ERROR, with no session."""

    async def _refuse(self, *_args, **_kwargs):
        raise RpcError(-32602, "Invalid params")

    store.save(
        {"old": {"project": "proj", "label": "hosted:proj", "claude_session_uuid": _RESUME_UUID}}
    )
    mgr = HostedManager(store)
    with monkeypatch.context() as patch:
        patch.setattr(HostedSession, "reattach", _refuse)
        await mgr.reattach_all(client)
    row = mgr.get_instance("old")
    assert row.status is InstanceStatus.ERROR and mgr.session("old") is None
    return mgr


async def _call(mgr, op, key, connect):
    if op == "kill":
        return await mgr.kill_orphan(key, connect=connect)
    return await mgr.forget(key, connect=connect)


@pytest.mark.parametrize("op", ["kill", "forget"])
async def test_kill_and_forget_of_an_error_row_end_its_agent_by_id_first(
    fake_claustrum, tmp_path, monkeypatch, op
):
    # The Stop route sends a row with no session to kill_orphan. Before TASK-539 it marked
    # the ERROR row stopped (and Forget dropped it) with no signal to the daemon at all.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = await _refused_reattach_row(fake, store, client, monkeypatch)
        answered: list[str] = []
        real_kill = client.kill

        async def _kill(process_id, **kwargs):
            result = await real_kill(process_id, **kwargs)
            answered.append(process_id)
            return result

        monkeypatch.setattr(client, "kill", _kill)
        await _call(mgr, op, "old", _connect_to(client))
        assert fake.killed == [{"id": "old", "signal": "KILL"}]
        assert answered == ["old"]  # the daemon answered before the row changed
        if op == "kill":
            row = mgr.get_instance("old")
            assert row.status is InstanceStatus.STOPPED and row.intentional_stop
        else:
            assert mgr.get_instance("old") is None
            assert "old" not in store.load()
        await mgr.aclose()


@pytest.mark.parametrize("op", ["kill", "forget"])
@pytest.mark.parametrize("why", ["no-daemon", "unreachable", "oserror", "kill-refused"])
async def test_kill_and_forget_of_an_error_row_refuse_visibly_when_the_kill_fails(
    fake_claustrum, tmp_path, monkeypatch, op, why
):
    secret = "sk-ant-api03-" + "B" * 40
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = await _refused_reattach_row(fake, store, client, monkeypatch)
        connect = _connect_to(client)
        if why == "no-daemon":
            connect = None
        elif why == "unreachable":

            async def connect(_kind):
                raise DaemonUnreachable(f"claustrum daemon not connected {secret}")

        elif why == "oserror":
            # ensure() prepares the state dir and reads the token file first.

            async def connect(_kind):
                raise PermissionError(f"token file not readable {secret}")

        else:
            real_kill = client.kill

            async def _no_kill(*_args, **_kwargs):
                raise RpcError(-32603, f"operation not permitted {secret}")

            monkeypatch.setattr(client, "kill", _no_kill)
        with pytest.raises(hosted.HostedAgentMayBeRunning, match="may still be running") as exc:
            await _call(mgr, op, "old", connect)
        assert secret not in str(exc.value)  # the daemon's text is redacted
        row = mgr.get_instance("old")
        # The row stays as it was, so the operator can retry once the daemon answers.
        assert row is not None and row.status is InstanceStatus.ERROR
        assert not row.intentional_stop
        assert fake.killed == []
        if why == "kill-refused":
            monkeypatch.setattr(client, "kill", real_kill)
            await _call(mgr, op, "old", _connect_to(client))
            assert fake.killed == [{"id": "old", "signal": "KILL"}]
        await mgr.aclose()


@pytest.mark.parametrize("op", ["stop", "forget"])
async def test_stop_and_forget_of_an_error_session_end_its_agent_first(
    fake_claustrum, monkeypatch, op
):
    # An ERROR row that still has its session: the pump failed and its own kill was
    # refused, so the agent may run on. HostedSession.stop() sends nothing for it.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        real_kill = client.kill

        async def _no_kill(*_args, **_kwargs):
            raise RpcError(-32603, "operation not permitted")

        monkeypatch.setattr(client, "kill", _no_kill)
        _poison_redactor(monkeypatch)
        await fake.emit(pid, "stdout", _POISON)
        await wait_until(lambda: mgr.session(pid).status == "error")
        await wait_until(mgr.session(pid)._pump_task.done)
        call = mgr.stop if op == "stop" else mgr.forget
        with pytest.raises(hosted.HostedAgentMayBeRunning, match=f"cannot {op}"):
            await call(pid, connect=_connect_to(client))
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR  # still there, retryable
        monkeypatch.setattr(client, "kill", real_kill)
        await call(pid, connect=_connect_to(client))
        assert fake.killed == [{"id": pid, "signal": "KILL"}]
        if op == "forget":
            assert mgr.get_instance(pid) is None


async def test_stop_of_a_running_session_needs_no_daemon_connect(fake_claustrum):
    # Only an ERROR row needs `connect`: a running session stops over its own connection.
    async with _manager(fake_claustrum) as (fake, client, mgr):
        pid = (await _spawn(mgr, client)).claustrum_process_id
        row = await mgr.stop(pid, connect=None)
        assert row.intentional_stop
        assert {"id": pid, "signal": "INT"} in fake.killed


async def test_kill_of_a_row_a_restore_pass_is_reattaching_is_refused(
    fake_claustrum, tmp_path, monkeypatch
):
    # Review of PR 1848: right after a restart a stored row reads STARTING with no session
    # while the restore pass reattaches it. kill_orphan marked it stopped and intentional
    # although its agent was live, so the next restart skipped it and Resume skipped its kill.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        first = HostedManager(store)
        pid = (await _spawn(first, client)).claustrum_process_id
        await first.aclose()  # a plain restart: the agent keeps running on the daemon
    pid_kills: list[int] = []
    monkeypatch.setattr(procutil, "kill_if_match", lambda pid, *a, **k: pid_kills.append(pid))
    gate = asyncio.Event()
    real_reattach = HostedSession.reattach

    async def _slow(self, from_seq=0, *, history_loader=None):
        await gate.wait()
        return await real_reattach(self, from_seq, history_loader=history_loader)

    monkeypatch.setattr(HostedSession, "reattach", _slow)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        restore = asyncio.create_task(mgr.reattach_all(client))
        await wait_until(lambda: mgr.get_instance(pid) is not None)
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.STARTING and mgr.session(pid) is None
        kill = asyncio.create_task(mgr.kill_orphan(pid, connect=_connect_to(client)))
        await asyncio.sleep(0.05)  # it waits on the row's lock while the pass holds it
        gate.set()
        await restore
        with pytest.raises(hosted.HostedAgentMayBeRunning, match="still reattaching"):
            await kill
        row = mgr.get_instance(pid)
        assert row.status is InstanceStatus.RUNNING and not row.intentional_stop
        assert pid_kills == [] and fake.killed == []
        assert not store.load()[pid].get("intentional_stop")
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


# -- a parked prompt survives a plain Clauster restart (TASK-537) --------------

_SECRET_INPUT = "sk-ant-api03-" + "C" * 40


def _bash_prompt(request_id: str) -> bytes:
    return _json_line(
        {
            "type": "control_request",
            "request_id": request_id,
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": f"curl -H 'x-api-key: {_SECRET_INPUT}' example.test"},
            },
        }
    )


async def _restart_with_a_parked_prompt(fake, store) -> str:
    """Spawn a session, park a prompt, then stop Clauster the plain way (aclose)."""
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        first = HostedManager(store)
        pid = (await _spawn(first, client)).claustrum_process_id
        queue = first.session(pid).subscribe()
        await fake.emit(pid, "stdout", _bash_prompt("perm-1"))
        await _drain_until(queue, "control_request")
        await first.aclose()
    return pid


async def test_a_parked_prompt_is_parked_again_after_a_plain_restart(fake_claustrum, tmp_path):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    stored = store.load()[pid]["parked_requests"]
    assert [entry["request_id"] for entry in stored] == ["perm-1"]
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        session = mgr.session(pid)
        assert session.status == "running"
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        # A browser that opens the view sees the prompt, redacted as every parked one is.
        events = []
        view = session.subscribe()
        while not view.empty():
            events.append(view.get_nowait())
        shown = [e for e in events if e["type"] == "control_request"]
        assert [e["request_id"] for e in shown] == ["perm-1"]
        assert _SECRET_INPUT not in json.dumps(shown)
        # It can be answered: an allow sends the agent its original input, not a redacted one.
        await mgr.respond(pid, "perm-1", {"behavior": "allow"})
        await wait_until(
            lambda: [f for f in _stdin_frames(fake, pid) if f["type"] == "control_response"]
        )
        (answer,) = [f for f in _stdin_frames(fake, pid) if f["type"] == "control_response"]
        assert _SECRET_INPUT in answer["response"]["response"]["updatedInput"]["command"]
        await mgr.persist()
        assert store.load()[pid].get("parked_requests") is None  # answered: nothing stored
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_a_replayed_copy_of_a_restored_prompt_is_not_parked_twice(fake_claustrum, tmp_path):
    # A stored cursor before the prompt's frame replays it, and the store restores it too.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    records = store.load()
    records[pid]["daemon_last_seq"] = 0
    store.save(records)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        session = mgr.session(pid)
        await wait_until(lambda: session.daemon_last_seq >= 1)
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        view = session.subscribe()
        events = []
        while not view.empty():
            events.append(view.get_nowait())
        assert [e["type"] for e in events].count("control_request") == 1
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


@pytest.mark.parametrize("how", ["gone", "refused"])
async def test_a_prompt_a_restart_cannot_restore_is_named_on_the_row(
    fake_claustrum, tmp_path, monkeypatch, how
):
    # Fail closed: the prompt never vanishes silently. "gone": the daemon no longer has the
    # process. "refused": the daemon refused the reattach, so the agent may still wait.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    if how == "gone":
        fake.forget(pid)
    else:

        async def _refuse(self, *_args, **_kwargs):
            raise RpcError(-32602, "Invalid params")

        monkeypatch.setattr(HostedSession, "reattach", _refuse)
    for restart in range(2):
        async with ClaustrumClient(fake.socket_path, fake.token) as client:
            mgr = HostedManager(store)
            await mgr.reattach_all(client)
            row = mgr.get_instance(pid)
            expected = InstanceStatus.CRASHED if how == "gone" else InstanceStatus.ERROR
            assert row.status is expected
            # A refused reattach can leave the agent waiting, so the prompt stays stored
            # and is named after every restart. A gone agent waits on nothing: it is
            # named once, then dropped, so its unredacted input leaves the store.
            named = restart == 0 or how == "refused"
            assert ("Bash (request perm-1)" in (row.error_detail or "")) is named
            await mgr.aclose()
        stored = store.load()[pid].get("parked_requests")
        if how == "refused":
            assert [e["request_id"] for e in stored] == ["perm-1"]
        else:
            assert stored is None


async def test_a_prompt_of_an_agent_that_ended_while_clauster_was_down_is_dropped(
    fake_claustrum, tmp_path
):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    await fake.emit_exit(pid, 0)  # the agent waits on nothing any more
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        session = mgr.session(pid)
        await wait_until(lambda: session.status == "stopped")
        assert session.pending_requests == []
        assert "permission prompt" not in (mgr.get_instance(pid).error_detail or "")
        await mgr.persist()
        assert store.load()[pid].get("parked_requests") is None
        await mgr.aclose()


async def test_a_prompt_lost_to_the_connection_at_restart_rides_on_the_retry(
    fake_claustrum, tmp_path
):
    # The restore pass's reattach times out on a slow daemon: the agent may still run, so
    # the row goes to the retry set (TASK-526) with its stored prompt, and the next
    # connection parks it again.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    fake.fail_after["process.reattach"] = (0, "hang")
    async with ClaustrumClient(fake.socket_path, fake.token) as slow:
        slow._request_timeout = 0.3
        mgr = HostedManager(store)
        await mgr.reattach_all(slow)
        assert [r.request_id for r in mgr._reattach_retry[pid].requests] == ["perm-1"]
        # Named meanwhile: a Kill or Forget before the retry would drop it.
        assert "Bash (request perm-1)" in (mgr.get_instance(pid).error_detail or "")
        await mgr.persist()
        assert [e["request_id"] for e in store.load()[pid]["parked_requests"]] == ["perm-1"]
        fake.fail_after.clear()
        async with ClaustrumClient(fake.socket_path, fake.token) as again:
            await mgr.on_connected(again, history_for=None)
            session = mgr.session(pid)
            assert session.status == "running"
            assert [r.request_id for r in session.pending_requests] == ["perm-1"]
            assert mgr.get_instance(pid).error_detail is None  # the note went with the loss
            await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_an_answered_prompt_leaves_the_store_at_once(fake_claustrum, tmp_path):
    # A hard crash after an answer (no aclose, no dashboard poll since) must not park the
    # answered prompt again: the agent already has its answer.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        await mgr.respond(pid, "perm-1", {"behavior": "deny", "message": "no"})
        assert store.load()[pid].get("parked_requests") is None  # before any other persist
        await mgr.session(pid).detach()  # the crash: no aclose, so no final persist
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        after = HostedManager(store)
        await after.reattach_all(client)
        assert after.session(pid).pending_requests == []
        await after.stop(pid, connect=None)
        await after.aclose()


async def test_a_failed_answer_write_keeps_the_prompt_stored(
    fake_claustrum, tmp_path, monkeypatch
):
    # The write fails: the prompt is parked again in memory, and the store keeps it too,
    # also when a persist (a shutdown's, or a poll's) ran while the write was in flight.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        session = mgr.session(pid)

        async def _broken(*_args, **_kwargs):
            await mgr.persist()  # claimed but not answered yet: this save keeps it
            assert [e["request_id"] for e in store.load()[pid]["parked_requests"]] == ["perm-1"]
            raise RpcError(-32603, "write failed")

        monkeypatch.setattr(session, "_send_control_response", _broken)
        with pytest.raises(ClaustrumError):
            await mgr.respond(pid, "perm-1", {"behavior": "allow"})
        assert [e["request_id"] for e in store.load()[pid]["parked_requests"]] == ["perm-1"]
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


@pytest.mark.parametrize("op", ["kill", "forget", "resume"])
async def test_an_error_row_agent_is_also_ended_by_its_checked_pid(
    fake_claustrum, tmp_path, monkeypatch, op
):
    # An agent that outlived a daemon restart is unknown to the new daemon, whose kill
    # answers success and signals nothing. The identity-gated pid kill still reaches it.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid_kills: list[tuple] = []
    monkeypatch.setattr(
        procutil,
        "kill_if_match",
        lambda pid, start, *, start_ticks, boot_id: pid_kills.append(
            (pid, start, start_ticks, boot_id)
        ),
    )
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = await _refused_reattach_row(fake, store, client, monkeypatch)
        row = mgr.get_instance("old")
        row.agent_pid, row.agent_proc_start = 4242, 1000.0
        row.agent_start_ticks, row.agent_boot_id = 770579, "boot-1"
        if op == "resume":
            resumed = await mgr.resume(client, "old", cwd="/tmp/proj", claude_binary=_BIN)
            await mgr.stop(resumed.claustrum_process_id, connect=None)
        else:
            await _call(mgr, op, "old", _connect_to(client))
        assert {"id": "old", "signal": "KILL"} in fake.killed
        assert pid_kills[0] == (4242, 1000.0, 770579, "boot-1")
        await mgr.aclose()


@pytest.mark.parametrize("op", ["kill", "forget", "resume"])
async def test_a_named_prompt_leaves_the_store_with_its_row(
    fake_claustrum, tmp_path, monkeypatch, op
):
    # privacy.md: the unredacted copy goes when the row is killed, forgotten or resumed.
    async def _refuse(self, *_args, **_kwargs):
        raise RpcError(-32602, "Invalid params")

    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    pid = await _restart_with_a_parked_prompt(fake, store)
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        with monkeypatch.context() as patch:
            patch.setattr(HostedSession, "reattach", _refuse)
            await mgr.reattach_all(client)
        assert "Bash (request perm-1)" in (mgr.get_instance(pid).error_detail or "")
        mgr.get_instance(pid).claude_session_uuid = _RESUME_UUID  # resumable
        if op == "resume":
            resumed = await mgr.resume(client, pid, cwd="/tmp/proj", claude_binary=_BIN)
        else:
            await _call(mgr, op, pid, _connect_to(client))
        await mgr.persist()
        assert all(r.get("parked_requests") is None for r in store.load().values())
        assert pid not in mgr._unrestored
        if op == "resume":
            await mgr.stop(resumed.claustrum_process_id, connect=None)
        await mgr.aclose()


async def test_a_shutdown_inside_the_reconnect_failure_hook_keeps_the_prompt_stored(
    fake_claustrum, tmp_path
):
    # Async review catch: fail_unreachable latched the session lost (the prompt moved to
    # lost_requests) and retired it, then a shutdown persisted inside the orphan probe,
    # before the retry entry existed. That save dropped the prompt from the store.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        pid = (await _spawn(mgr, client)).claustrum_process_id
        queue = mgr.session(pid).subscribe()
        await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
        await _drain_until(queue, "control_request")
        await mgr.persist()
        await client.close()

        async def _probe_during_shutdown(_instance):
            await mgr.aclose()  # a systemctl restart lands on the probe's thread hop
            return False

        mgr._is_orphan = _probe_during_shutdown
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
    assert [e["request_id"] for e in store.load()[pid]["parked_requests"]] == ["perm-1"]


def _stored_ids(store, pid):
    return [e["request_id"] for e in (store.load()[pid].get("parked_requests") or [])]


async def _parked_on_a_live_session(fake, store, client):
    """A restored manager with one running session that waits on prompt perm-1."""
    mgr = HostedManager(store)
    await mgr.reattach_all(client)
    pid = (await _spawn(mgr, client)).claustrum_process_id
    queue = mgr.session(pid).subscribe()
    await fake.emit(pid, "stdout", _parked_prompt("perm-1"))
    await _drain_until(queue, "control_request")
    return mgr, pid


@pytest.mark.parametrize("then", ["stop", "forget", "kill"])
async def test_a_stop_that_loses_the_daemon_keeps_the_prompt_until_a_kill(
    fake_claustrum, tmp_path, monkeypatch, then
):
    # The stop's kill failed, so the agent may still wait on the prompt: it stays stored.
    # A later Stop, Kill or Forget whose kill the daemon takes ends the agent and the copy.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        real_kill = client.kill

        async def _no_kill(*_args, **_kwargs):
            raise RpcError(-32603, "operation not permitted")

        monkeypatch.setattr(client, "kill", _no_kill)
        await mgr.stop(pid, connect=None)
        assert mgr.session(pid).status == "error"
        assert _stored_ids(store, pid) == ["perm-1"]
        monkeypatch.setattr(client, "kill", real_kill)
        if then == "stop":
            await mgr.stop(pid, connect=_connect_to(client))
        elif then == "kill":
            await mgr.kill_orphan(pid, connect=_connect_to(client))
        else:
            await mgr.forget(pid, connect=_connect_to(client))
        await mgr.persist()
        assert pid not in store.load() or _stored_ids(store, pid) == []
        await mgr.aclose()


@pytest.mark.parametrize("kill_ok", [True, False])
async def test_a_pump_failure_keeps_the_prompt_only_when_its_kill_fails(
    fake_claustrum, tmp_path, monkeypatch, kill_ok
):
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        if not kill_ok:

            async def _no_kill(*_args, **_kwargs):
                raise RpcError(-32603, "operation not permitted")

            monkeypatch.setattr(client, "kill", _no_kill)
        _poison_redactor(monkeypatch)
        await fake.emit(pid, "stdout", _POISON)
        await wait_until(lambda: mgr.session(pid).status == "error")
        await wait_until(mgr.session(pid)._pump_task.done)
        await mgr.persist()
        assert _stored_ids(store, pid) == ([] if kill_ok else ["perm-1"])
        await mgr.aclose()


@pytest.mark.parametrize("orphan", [False, True])
async def test_a_rebind_that_finds_the_process_gone_names_the_prompt(
    fake_claustrum, tmp_path, monkeypatch, orphan
):
    # Backend review catch: a reconnect whose daemon no longer has the process. The prompt
    # is named on the row; it stays stored only when the agent survives as an orphan.
    async def _is_orphan(_instance):
        return orphan

    monkeypatch.setattr(HostedManager, "_is_orphan", staticmethod(_is_orphan))
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        await mgr.persist()
        async with _dropped(fake, client) as fresh:
            fake.forget(pid)
            await mgr.rebind_all(fresh)
            row = mgr.get_instance(pid)
            assert "Bash (request perm-1)" in (row.error_detail or "")
            assert _stored_ids(store, pid) == (["perm-1"] if orphan else [])
        await mgr.aclose()


async def test_a_rebind_whose_kill_is_accepted_stores_no_prompt(fake_claustrum, tmp_path):
    # The reattach over the new connection fails, and the daemon takes the kill: the agent
    # is ended, so its prompt is not kept.
    async def _refuse(*_args, **_kwargs):
        raise RpcError(-32602, "Invalid params")

    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        await mgr.persist()
        async with _dropped(fake, client) as fresh:
            fresh.reattach = _refuse
            await mgr.rebind_all(fresh)
            assert {"id": pid, "signal": "KILL"} in fake.killed
            row = mgr.get_instance(pid)
            assert row.status is InstanceStatus.ERROR
            assert "Bash (request perm-1)" in (row.error_detail or "")  # named, not silent
            assert _stored_ids(store, pid) == []
            assert pid not in mgr._unrestored and pid not in mgr._reattach_retry
        await mgr.aclose()


async def _failing_spawn(*_args, **_kwargs):
    raise RpcError(-32603, "spawn refused")


@pytest.mark.parametrize("how", ["stop-lost-the-daemon", "reconnect-failed"])
async def test_a_resume_whose_spawn_fails_after_the_kill_stores_no_prompt(
    fake_claustrum, tmp_path, monkeypatch, how
):
    # Resume ended the ERROR row's agent, then its spawn failed: the row stays, but the
    # ended agent's unredacted prompt must not stay in the store, nor come back later.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        await _with_uuid(fake, mgr, pid)
        if how == "stop-lost-the-daemon":
            real_kill = client.kill

            async def _no_kill(*_args, **_kwargs):
                raise RpcError(-32603, "operation not permitted")

            monkeypatch.setattr(client, "kill", _no_kill)
            await mgr.stop(pid, connect=None)
            monkeypatch.setattr(client, "kill", real_kill)
            resume_client = client
        else:
            await client.close()
            await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
            assert pid in mgr._unrestored and pid in mgr._reattach_retry
            assert "Bash (request perm-1)" in (mgr.get_instance(pid).error_detail or "")
            resume_client = ClaustrumClient(fake.socket_path, fake.token)
            await resume_client.connect()
        assert _stored_ids(store, pid) == ["perm-1"]
        monkeypatch.setattr(mgr, "_spawn_session", _failing_spawn)
        with pytest.raises(ClaustrumError, match="spawn refused"):
            await mgr.resume(resume_client, pid, cwd="/tmp/proj", claude_binary=_BIN)
        assert mgr.get_instance(pid).status is InstanceStatus.ERROR
        assert pid not in mgr._unrestored and pid not in mgr._reattach_retry
        await mgr.persist()
        assert _stored_ids(store, pid) == []
        if how == "reconnect-failed":
            await mgr.on_connected(resume_client, history_for=None)  # no stale retry runs
            assert _stored_ids(store, pid) == []
            await resume_client.close()
        await mgr.aclose()


async def test_a_retry_skips_a_row_whose_entry_a_kill_dropped_meanwhile(fake_claustrum, tmp_path):
    # Async review catch: the retry loop walks a snapshot of the retry set. A Resume of a
    # later row ended its agent and failed to spawn while an earlier row reattached; the
    # stale entry must not reattach that row or put its prompt back in the store.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr = HostedManager(store)
        await mgr.reattach_all(client)
        first = (await _spawn(mgr, client)).claustrum_process_id
        second = (await _spawn(mgr, client, project="other")).claustrum_process_id
        queue = mgr.session(second).subscribe()
        await fake.emit(second, "stdout", _parked_prompt("perm-2"))
        await _drain_until(queue, "control_request")
        await _with_uuid(fake, mgr, second)
        await client.close()
        await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
        assert list(mgr._reattach_retry) == [first, second]
        real_reattach = HostedSession.reattach
        reattached: list[str] = []

        async with ClaustrumClient(fake.socket_path, fake.token) as again:

            async def _reattach(self, from_seq=0, *, history_loader=None):
                reattached.append(self.process_id)
                if self.process_id == first:  # the operator resumes `second` meanwhile
                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(mgr, "_spawn_session", _failing_spawn)
                        with pytest.raises(ClaustrumError, match="spawn refused"):
                            await mgr.resume(again, second, cwd="/tmp/other", claude_binary=_BIN)
                return await real_reattach(self, from_seq, history_loader=history_loader)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(HostedSession, "reattach", _reattach)
                await mgr.on_connected(again, history_for=None)
            assert reattached == [first]  # the dropped entry did not run
            await mgr.persist()
            assert _stored_ids(store, second) == []
            assert second not in mgr._unrestored and second not in mgr._reattach_retry
            await mgr.stop(first, connect=None)
        await mgr.aclose()


@pytest.mark.parametrize("seed", ["starting", "running"])
async def test_kill_of_a_starting_or_running_row_without_a_session_is_refused(
    fake_claustrum, monkeypatch, seed
):
    # Without a lock holder: a row a restore fault left STARTING, or one that reads
    # RUNNING with no session. Neither may be marked stopped or killed by pid.
    pid_kills: list[int] = []
    monkeypatch.setattr(procutil, "kill_if_match", lambda pid, *a, **k: pid_kills.append(pid))
    async with _manager(fake_claustrum) as (fake, client, mgr):
        status = InstanceStatus.STARTING if seed == "starting" else InstanceStatus.RUNNING
        mgr._instances["row"] = RemoteControlInstance(
            project="proj",
            label="hosted:proj",
            channel="hosted",
            claustrum_process_id="row",
            agent_pid=4242,
            status=status,
        )
        with pytest.raises(hosted.HostedAgentMayBeRunning, match="still reattaching"):
            await mgr.kill_orphan("row", connect=_connect_to(client))
        row = mgr.get_instance("row")
        assert row.status is status and not row.intentional_stop
        assert pid_kills == [] and fake.killed == []


def test_the_lost_prompt_note_is_redacted():
    # The tool name and request id are agent-controlled and the card shows the note.
    secret = "sk-ant-api03-" + "D" * 40
    row = RemoteControlInstance(project="proj", label="hosted:proj", channel="hosted")
    request = hosted._ControlRequest("perm-1", "can_use_tool", {"tool_name": f"x {secret}"})
    HostedManager._name_unrestored(row, [request])
    assert "permission prompt" in (row.error_detail or "")
    assert secret not in (row.error_detail or "")


async def _answer_in_flight(mgr, session, pid, *, write_ok: bool):
    """Start an answer to perm-1 whose stdin write waits on the returned gate."""
    gate = asyncio.Event()
    real_send = session._send_control_response

    async def _held_send(request_id, response):
        await gate.wait()
        if not write_ok:
            raise RpcError(-32603, "write failed")
        await real_send(request_id, response)

    session._send_control_response = _held_send
    task = asyncio.create_task(mgr.respond(pid, "perm-1", {"behavior": "deny", "message": "no"}))
    await wait_until(lambda: session.pending_requests == [])  # claimed, write in flight
    return gate, task


@pytest.mark.parametrize("write_ok", [False, True])
async def test_a_stop_that_loses_the_daemon_during_an_answer_write_keeps_the_prompt(
    fake_claustrum, tmp_path, monkeypatch, write_ok
):
    # Greptile P1 on PR 1858: respond_control claims the request before it awaits the
    # write. A Stop that loses the daemon in that window snapshotted lost_requests
    # without it; the write then failed on an ERROR session, so nothing parked it again,
    # and the final persist deleted its last stored copy. The agent waited on a prompt
    # that no reconnect or restart could restore or name.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        await mgr.persist()
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=write_ok)
        await mgr.persist()  # a poll while the write is in flight keeps the prompt
        assert _stored_ids(store, pid) == ["perm-1"]

        async def _gone(*_args, **_kwargs):
            raise DaemonUnreachable("daemon gone")

        monkeypatch.setattr(client, "kill", _gone)
        await mgr.stop(pid, connect=None)  # the daemon is lost mid-write
        assert session.status == "error"
        assert _stored_ids(store, pid) == ["perm-1"]
        gate.set()
        if write_ok:
            await answer
        else:
            with pytest.raises(ClaustrumError, match="write failed"):
                await answer
        # A failed write: the agent never got the answer and may still wait, so the
        # prompt stays stored. A write that went through answered it: nothing is kept.
        assert _stored_ids(store, pid) == ([] if write_ok else ["perm-1"])
        await mgr.aclose()
    if write_ok:
        return
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        after = HostedManager(store)  # a plain restart: the agent still runs
        await after.reattach_all(client)
        assert [r.request_id for r in after.session(pid).pending_requests] == ["perm-1"]
        await after.stop(pid, connect=None)
        await after.aclose()


@pytest.mark.parametrize("how", ["kill-lost", "agent-exits"])
async def test_an_answer_write_that_fails_while_a_stop_awaits_its_kill(
    fake_claustrum, tmp_path, monkeypatch, how
):
    # The other order: the write fails while stop() still awaits its kill (status reads
    # running, but stopping). "kill-lost": the kill then loses the daemon, so the stop's
    # lost snapshot must merge with what the failed write kept, not overwrite it.
    # "agent-exits": the agent exits instead, so it waits on nothing and nothing is kept.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=False)
        kill_gate = asyncio.Event()
        real_kill = client.kill

        async def _slow_kill(*args, **kwargs):
            await kill_gate.wait()
            if how == "kill-lost":
                raise DaemonUnreachable("daemon gone")
            return await real_kill(*args, **kwargs)

        monkeypatch.setattr(client, "kill", _slow_kill)
        stop = asyncio.create_task(mgr.stop(pid, connect=None))
        await wait_until(lambda: session._stopping)
        gate.set()
        with pytest.raises(ClaustrumError, match="write failed"):
            await answer
        assert session.status == "running"  # the stop is still waiting on its kill
        if how == "agent-exits":
            await fake.emit_exit(pid, 0)
            await wait_until(lambda: session.status == "stopped")
        kill_gate.set()
        await stop
        assert session.status == ("error" if how == "kill-lost" else "stopped")
        await mgr.persist()
        assert _stored_ids(store, pid) == (["perm-1"] if how == "kill-lost" else [])
        await mgr.aclose()


async def test_a_second_stop_that_confirms_the_kill_mid_write_keeps_nothing(
    fake_claustrum, tmp_path, monkeypatch
):
    # A Stop loses the daemon mid-write (the prompt is kept), then a Stop over a working
    # connection confirms the kill while the write is still in flight: the agent is ended,
    # so neither that Stop's save nor the failed write may store the prompt again.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=False)
        real_kill = client.kill

        async def _gone(*_args, **_kwargs):
            raise DaemonUnreachable("daemon gone")

        monkeypatch.setattr(client, "kill", _gone)
        await mgr.stop(pid, connect=None)
        assert _stored_ids(store, pid) == ["perm-1"]
        monkeypatch.setattr(client, "kill", real_kill)
        await mgr.stop(pid, connect=_connect_to(client))  # the kill is confirmed
        assert _stored_ids(store, pid) == []  # even with the write still in flight
        gate.set()
        with pytest.raises(ClaustrumError, match="write failed"):
            await answer
        assert _stored_ids(store, pid) == []
        await mgr.aclose()


async def test_a_reconnect_failure_during_an_answer_write_keeps_the_prompt(
    fake_claustrum, tmp_path
):
    # fail_unreachable retires the session and copies lost_requests into the retry entry.
    # That copy is the only stored one once the session is gone, so it must hold the
    # request whose write was in flight.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    client = ClaustrumClient(fake.socket_path, fake.token)
    await client.connect()
    mgr, pid = await _parked_on_a_live_session(fake, store, client)
    session = mgr.session(pid)
    gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=False)
    await client.close()
    await mgr.fail_unreachable("claustrum daemon connection lost and the reconnect failed")
    assert [r.request_id for r in mgr._reattach_retry[pid].requests] == ["perm-1"]
    gate.set()
    with pytest.raises(ClaustrumError, match="write failed"):
        await answer
    assert _stored_ids(store, pid) == ["perm-1"]
    await mgr.aclose()


async def test_a_stop_whose_kill_is_accepted_with_no_exit_frame_keeps_nothing(
    fake_claustrum, tmp_path, monkeypatch
):
    # The daemon accepts INT and KILL but no exit frame arrives in the grace, so the
    # session still reads running. An accepted SIGKILL ends the agent: a write that
    # failed during the stop must not leave its unredacted prompt in the store.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=False)
        kill_gate = asyncio.Event()
        signals: list[str] = []

        async def _accepted_no_exit(_process_id, signal="TERM"):
            signals.append(signal)
            await kill_gate.wait()
            return {"success": True}

        monkeypatch.setattr(client, "kill", _accepted_no_exit)
        stop = asyncio.create_task(mgr.stop(pid, connect=None))
        await wait_until(lambda: session._stopping)
        gate.set()
        with pytest.raises(ClaustrumError, match="write failed"):
            await answer
        kill_gate.set()
        await stop
        assert signals == ["INT", "KILL"] and session.status == "running"
        await mgr.persist()
        assert _stored_ids(store, pid) == []
        await mgr.aclose()


@pytest.mark.parametrize("reply", ["ok", "error"])
async def test_a_cancelled_answer_is_settled_by_the_daemon_reply(
    fake_claustrum, tmp_path, monkeypatch, reply
):
    # Async review: the answer line is on the socket before the first await, so a cancel of
    # the caller comes after the daemon has it. The cancel reaches the caller at once, and
    # the daemon's reply settles the request: "ok" answered it (not parked again, nothing
    # stored), "error" did not (parked again, still stored).
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        hold = asyncio.Event()
        real_stdin = fake._m_process_stdin

        async def _held_reply(request_id, params, writer):
            await hold.wait()  # the line arrived; the reply waits
            if reply == "ok":
                await real_stdin(request_id, params, writer)
            else:
                await fake._reply(writer, request_id, error=(-32603, "broken pipe"))

        monkeypatch.setattr(fake, "_m_process_stdin", _held_reply)
        stdin_calls = fake.calls.count("process.stdin")
        answer = asyncio.create_task(mgr.respond(pid, "perm-1", {"behavior": "allow"}))
        await wait_until(lambda: fake.calls.count("process.stdin") > stdin_calls)
        answer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer  # at once, while the daemon still holds its reply
        assert session.pending_requests == []  # in flight, not parked again yet
        hold.set()
        await wait_until(lambda: not mgr._respond_tasks)  # settled, and saved after it
        pending = [r.request_id for r in session.pending_requests]
        assert pending == ([] if reply == "ok" else ["perm-1"])
        # No explicit persist here: the shielded answer saves the settled state itself.
        assert _stored_ids(store, pid) == ([] if reply == "ok" else ["perm-1"])
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_a_stop_latched_before_the_answer_task_runs_blocks_the_write(
    fake_claustrum, tmp_path
):
    # Async and backend review: the answer runs in a task that starts one loop turn later.
    # A stop() latched in that turn must still keep the answer off the agent's stdin.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        stdin_calls = fake.calls.count("process.stdin")
        answer = asyncio.create_task(mgr.respond(pid, "perm-1", {"behavior": "allow"}))
        await asyncio.sleep(0)  # respond() ran and scheduled its task; the task has not
        session._stopping = True  # what stop() latches first, with no await before it
        with pytest.raises(HostedSessionError, match="stopping"):
            await answer
        assert fake.calls.count("process.stdin") == stdin_calls  # nothing was written
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        session._stopping = False
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_an_unexpected_answer_error_with_no_caller_left_is_logged_and_kept(
    fake_claustrum, tmp_path, monkeypatch, caplog
):
    # Backend review: an error that is not a daemon error, after the caller was cancelled,
    # was retrieved and dropped with no log, and the prompt was in no view.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate = asyncio.Event()

        async def _bug(*_args, **_kwargs):
            await gate.wait()
            raise RuntimeError("bug")

        monkeypatch.setattr(session, "_send_control_response", _bug)
        answer = asyncio.create_task(mgr.respond(pid, "perm-1", {"behavior": "allow"}))
        await wait_until(lambda: session.pending_requests == [])
        answer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer
        with caplog.at_level(logging.ERROR, logger="clauster.hosted"):
            gate.set()
            await wait_until(lambda: not mgr._respond_tasks)
        assert "answering a parked prompt failed (RuntimeError)" in caplog.text
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]  # kept
        assert _stored_ids(store, pid) == ["perm-1"]
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_a_cancelled_answer_task_is_forgotten_quietly():
    # Only a loop shutdown cancels the shielded task itself: it is dropped from the set,
    # and the done-callback raises nothing into the loop's exception handler.
    loop = asyncio.get_running_loop()
    errors: list[dict] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    try:
        mgr = HostedManager()
        task = asyncio.ensure_future(asyncio.Event().wait())
        mgr._respond_tasks.add(task)
        task.add_done_callback(mgr._respond_done)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)  # the done-callback runs on the next loop turn
    finally:
        loop.set_exception_handler(previous)
    assert mgr._respond_tasks == set()
    assert errors == []


async def test_a_stop_latched_right_after_the_claim_cannot_reach_stdin(
    fake_claustrum, tmp_path, monkeypatch
):
    # Backend review: the checks, the claim and the first stdin write run in one step, so
    # a stop() latched on the loop turn after the claim is too late to change the write.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        loop = asyncio.get_running_loop()
        seen: list[bool] = []
        real_stdin = client.stdin

        async def _spy(process_id, data):
            seen.append(session._stopping)
            return await real_stdin(process_id, data)

        class _LatchOnClaim(dict):
            def pop(self, key, *default):
                loop.call_soon(setattr, session, "_stopping", True)
                return super().pop(key, *default)

        monkeypatch.setattr(client, "stdin", _spy)
        session._pending = _LatchOnClaim(session._pending)
        await mgr.respond(pid, "perm-1", {"behavior": "allow"})
        assert seen == [False]
        session._pending = dict(session._pending)
        session._stopping = False
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_a_cancel_of_the_answer_task_mid_write_keeps_the_prompt(
    fake_claustrum, tmp_path, monkeypatch
):
    # Async review: only a loop teardown cancels the shielded task itself, but if it does
    # mid-write, the prompt is parked again, not dropped from every view.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        _gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=True)
        (inner,) = mgr._respond_tasks
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer
        await wait_until(lambda: not mgr._respond_tasks)
        assert [r.request_id for r in session.pending_requests] == ["perm-1"]
        assert _stored_ids(store, pid) == ["perm-1"]
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_an_accepted_kill_with_no_exit_frame_resolves_the_parked_prompts(
    fake_claustrum, tmp_path, monkeypatch
):
    # The session still reads running, but its agent is ended: a parked prompt must not
    # stay as a dead Allow/Deny that answers 409 forever.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        view = session.subscribe()

        async def _accepted_no_exit(_process_id, signal="TERM"):
            return {"success": True}

        monkeypatch.setattr(client, "kill", _accepted_no_exit)
        await mgr.stop(pid, connect=None)
        assert session.status == "running" and session.pending_requests == []
        resolved = await _drain_until(view, "control_resolved")
        assert (resolved["request_id"], resolved["behavior"]) == ("perm-1", "interrupted")
        assert _stored_ids(store, pid) == []
        await mgr.aclose()


async def test_a_replayed_request_whose_answer_is_in_flight_is_not_parked_again(
    fake_claustrum, tmp_path
):
    # Without the in-flight check, the replayed copy parked again and stayed answerable
    # after the first answer landed (allow, then deny on the same request).
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=True)
        await fake.emit(pid, "stdout", _parked_prompt("perm-1"))  # a replay delivers it again
        await fake.emit(pid, "stdout", _parked_prompt("perm-2"))  # a marker routed after it
        await wait_until(lambda: "perm-2" in {r.request_id for r in session.pending_requests})
        assert [r.request_id for r in session.pending_requests] == ["perm-2"]
        gate.set()
        await answer
        assert [r.request_id for r in session.pending_requests] == ["perm-2"]
        await mgr.stop(pid, connect=None)
        await mgr.aclose()


async def test_an_answer_write_that_fails_after_a_confirmed_kill_keeps_nothing(
    fake_claustrum, tmp_path, monkeypatch
):
    # The pump failed closed and the daemon took its kill while an answer was in flight:
    # the agent is ended, so the failed write must not bring the prompt back.
    store = HostedStateStore(tmp_path / "hosted_state.json")
    fake = await fake_claustrum()
    async with ClaustrumClient(fake.socket_path, fake.token) as client:
        mgr, pid = await _parked_on_a_live_session(fake, store, client)
        session = mgr.session(pid)
        gate, answer = await _answer_in_flight(mgr, session, pid, write_ok=False)
        _poison_redactor(monkeypatch)
        await fake.emit(pid, "stdout", _POISON)
        await wait_until(session._pump_task.done)
        assert session.status == "error" and {"id": pid, "signal": "KILL"} in fake.killed
        gate.set()
        with pytest.raises(ClaustrumError, match="write failed"):
            await answer
        assert _stored_ids(store, pid) == []
        await mgr.aclose()


def test_an_unreadable_stored_prompt_is_skipped_and_logged(caplog):
    good = {"request_id": "perm-1", "subtype": "can_use_tool", "request": {"tool_name": "Bash"}}
    with caplog.at_level(logging.WARNING, logger="clauster.hosted"):
        requests = hosted._parked_from_record(
            _PID,
            [good, {"request_id": 7}, "junk", {"request_id": "x", "subtype": 7, "request": {}}],
        )
    assert [r.request_id for r in requests] == ["perm-1"]
    assert caplog.text.count("stored parked prompt") == 3
    assert hosted._parked_from_record(_PID, None) == ()
    assert hosted._parked_from_record(_PID, good)[0].request_id == "perm-1"  # one, not a list
