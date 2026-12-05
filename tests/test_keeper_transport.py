"""Tests for the stream keeper transport (TASK-611.3): the hosted engine over keeper files.

POSIX only, like the keeper: on Windows hosted sessions keep the claustrum daemon, and the
transport refuses to run (the one test that runs there checks that refusal).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from clauster import bridge_launch, hosted, keeper_transport, procutil, stream_keeper
from clauster.hosted import HostedManager, HostedSession, HostedSessionError
from clauster.hosted_state import HostedStateStore
from clauster.hosted_transport import (
    CLAUSTRUM_KIND,
    STREAM_KEEPER_KIND,
    HostedTransport,
    HostedTransportError,
    TransportStream,
)
from clauster.keeper_transport import KeeperStream, KeeperTransport, _FifoWriter
from clauster.models import InstanceStatus
from conftest import wait_until

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="stream keeper is POSIX-only")

_CAP = 1024 * 1024
_SID = "11111111-2222-4333-8444-555555555555"
_STREAM_JSON = ["--output-format", "stream-json"]

# A fake headless agent. It prints an init frame, then reads stream-json user frames: the
# message text is a command. `exit N` exits with N, `err T` writes T to stderr, `ask ID`
# parks a can_use_tool prompt, `many N` prints N lines, `hang` prints a `hanging` frame and
# stops reading stdin (so it cannot exit on the end of its input), and any
# other text is echoed back as an assistant frame. A control_response is answered with a
# result frame that names the request and the behaviour. End of file exits with 9.
_FAKE_AGENT = textwrap.dedent(
    """
    import json, sys, time
    SID = "__SID__"
    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()
    out({"type": "system", "subtype": "init", "session_id": SID})
    for raw in sys.stdin.buffer:
        try:
            frame = json.loads(raw)
        except ValueError:
            continue
        if frame.get("type") == "control_response":
            resp = frame["response"]
            out({"type": "result", "subtype": "answered", "request_id": resp["request_id"],
                 "behavior": resp["response"].get("behavior"), "session_id": SID})
            continue
        text = frame.get("message", {}).get("content", "")
        cmd, _, arg = text.partition(" ")
        if cmd == "exit":
            sys.exit(int(arg))
        if cmd == "err":
            sys.stderr.write(arg + "\\n")
            sys.stderr.flush()
            continue
        if cmd == "ask":
            out({"type": "control_request", "request_id": arg, "request": {
                "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "ls"}}})
            continue
        if cmd == "many":
            for i in range(int(arg)):
                out({"type": "assistant", "message": {"role": "assistant",
                     "content": "line " + str(i) + " " + "x" * 40}})
            continue
        if cmd == "hang":
            out({"type": "system", "subtype": "hanging"})
            time.sleep(3600)
        out({"type": "assistant", "message": {"role": "assistant", "content": text},
             "session_id": SID})
    sys.exit(9)
    """
).replace("__SID__", _SID)


def _user(text: str) -> bytes:
    return (
        json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    ).encode()


@pytest.fixture
def claude_bin(tmp_path: Path) -> Path:
    """An executable named `claude`, so the agent's cmdline passes the hosted gate."""
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir()
    path.write_bytes(f"#!{sys.executable}\n{_FAKE_AGENT}".encode())
    path.chmod(0o755)
    return path


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """The transport root; every keeper and agent left under it is ended at teardown."""
    path = tmp_path / "agents"
    yield path
    if not path.is_dir():
        return
    for agent_dir in path.iterdir():
        side = stream_keeper.read_sidecar(agent_dir)
        keeper_transport.end_agent_group(side)
        pid = side.get("keeper_pid")
        if isinstance(pid, int) and keeper_transport.keeper_is_live(side):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(keeper_transport, "_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(keeper_transport, "_KEEPER_CHECK_INTERVAL", 0.1)


async def _events(queue: asyncio.Queue, until, *, timeout: float = 15.0) -> list[Mapping]:
    """Collect events from ``queue`` until ``until(event)`` is true for one of them."""
    seen: list[Mapping] = []

    async def _loop() -> list[Mapping]:
        while True:
            event = await queue.get()
            seen.append(event)
            if until(event):
                return seen

    return await asyncio.wait_for(_loop(), timeout)


def _line_with(text: str):
    return lambda event: event.get("type") == "line" and text in event.get("line", "")


async def _spawn(transport: KeeperTransport, claude_bin: Path, pid: str = "agent1", **kw):
    return await transport.spawn(
        pid, str(claude_bin), args=list(_STREAM_JSON), cwd=str(claude_bin.parent), **kw
    )


def _write_fifo(agent_dir: Path, data: bytes) -> None:
    fd = os.open(agent_dir / stream_keeper.STDIN_NAME, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


# -- the contract ----------------------------------------------------------------------


def test_the_constructor_refuses_where_no_keeper_runs(tmp_path, monkeypatch):
    # Windows keeps claustrum for 1.7: there the transport cannot be made at all.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: False)
    with pytest.raises(HostedTransportError, match="Windows keeps the claustrum daemon"):
        KeeperTransport(tmp_path, max_log_bytes=_CAP)


@posix_only
@pytest.mark.parametrize("cap", [0, -1, 1.5, True])
def test_the_constructor_refuses_a_bad_log_cap(tmp_path, cap):
    with pytest.raises(HostedTransportError, match="log size cap"):
        KeeperTransport(tmp_path, max_log_bytes=cap)


@posix_only
async def test_the_transport_and_its_stream_satisfy_the_protocols(tmp_path):
    transport = KeeperTransport(tmp_path, max_log_bytes=_CAP)
    assert isinstance(transport, HostedTransport)
    assert isinstance(transport.stream("p1"), TransportStream)
    assert transport.kind == STREAM_KEEPER_KIND
    assert not transport.lost and transport.is_open
    waiter = asyncio.ensure_future(transport.wait_lost())
    await asyncio.sleep(0.01)
    assert not waiter.done()  # never lost: there is no connection
    waiter.cancel()
    await transport.aclose()
    assert not transport.is_open
    with pytest.raises(HostedTransportError, match="closed"):
        await transport.kill("p1")


@posix_only
@pytest.mark.parametrize("bad", ["", "../x", "a/b", ".hidden", "x" * 65, "p 1", "abc\n"])
def test_a_process_id_that_is_not_a_plain_name_is_refused(tmp_path, bad):
    transport = KeeperTransport(tmp_path, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="plain name"):
        transport.stream(bad)


@posix_only
def test_adopt_refuses_a_stream_of_another_transport(tmp_path):
    transport = KeeperTransport(tmp_path, max_log_bytes=_CAP)

    class _Other:
        process_id = "p1"

    with pytest.raises(TypeError, match="cannot adopt"):
        transport.adopt_stream(_Other())  # type: ignore[arg-type]
    own = KeeperStream("p1", tmp_path / "p1")
    transport.adopt_stream(own)
    assert transport.stream("p1") is own


# -- spawn, stdin, the stream, kill ----------------------------------------------------


@posix_only
async def test_spawn_streams_lines_with_byte_cursors_and_the_exit_unit(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    stream = transport.stream("agent1")
    queue = stream.subscribe()
    result = await _spawn(transport, claude_bin, want_pid=True)
    side = stream_keeper.read_sidecar(root / "agent1")
    assert result["pid"] == side["agent_pid"]
    assert result["startTime"] == side["agent_proc_start"]
    await transport.stdin("agent1", _user("hello"))
    await transport.stdin("agent1", _user("err oops"))
    await transport.stdin("agent1", _user("exit 3"))
    events = await _events(queue, lambda e: e["type"] == "exit")
    lines = [e for e in events if e["type"] == "line" and e["stream"] == "stdout"]
    data = b"".join(path.read_bytes() for _, path in stream_keeper.log_segments(root / "agent1"))
    # Each line's seq is the cursor value of its newline: the offset after it.
    offsets = [i + 1 for i, byte in enumerate(data) if byte == ord("\n")]
    assert [e["seq"] for e in lines] == offsets
    assert json.loads(lines[0]["line"])["subtype"] == "init"
    assert json.loads(lines[1]["line"])["message"]["content"] == "hello"
    stderr = [e["line"] for e in events if e["type"] == "line" and e["stream"] == "stderr"]
    assert stderr == ["oops"]  # the capture header line is not shown
    exit_event = events[-1]
    assert exit_event == {"type": "exit", "seq": len(data) + 1, "exit_code": 3}
    assert stream.exit_code == 3 and stream.exited.is_set()
    assert stream.last_seq == len(data) + 1
    await transport.aclose()


@posix_only
async def test_kill_signals_the_agent_group_while_it_matches_its_record(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    assert await transport.kill("agent1", signal="KILL") == {"success": True}
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events[-1]["exit_code"] == -signal.SIGKILL
    # The agent is gone now: a second kill signals nothing and still answers success.
    assert await transport.kill("agent1", signal="INT") == {"success": True}
    with pytest.raises(HostedTransportError, match="unknown signal"):
        await transport.kill("agent1", signal="HUP")
    await transport.aclose()


@posix_only
async def test_spawn_refuses_without_a_cwd_and_twice_for_one_id(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="working directory"):
        await transport.spawn("agent1", str(claude_bin))
    await _spawn(transport, claude_bin)
    with pytest.raises(HostedTransportError, match="already running"):
        await _spawn(transport, claude_bin)
    await transport.kill("agent1", signal="KILL")
    await transport.aclose()


@posix_only
async def test_spawn_maps_a_refused_argv_and_a_failed_launch(root, tmp_path, monkeypatch):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="refused the agent"):
        await transport.spawn("a1", "relative/claude", cwd=str(tmp_path))

    def _boom(*_a, **_k):
        raise PermissionError(13, "Permission denied", "/secret/path")

    monkeypatch.setattr(stream_keeper, "launch", _boom)
    with pytest.raises(HostedTransportError) as info:
        await transport.spawn("a2", sys.executable, cwd=str(tmp_path))
    assert "Permission denied" in str(info.value)
    assert "/secret/path" not in str(info.value)  # paths go to the log only


@posix_only
async def test_spawn_refuses_a_root_open_to_other_users(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    transport = KeeperTransport(shared, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="not a private directory"):
        await transport.spawn("a1", sys.executable, cwd=str(tmp_path))


class _FakeProc:
    """A stand-in for the launched keeper process."""

    def __init__(self, pid: int = 999_999, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return self.returncode


def _fake_launch(monkeypatch, proc: _FakeProc, sidecar: dict | None):
    def _launch(agent_dir, argv, *, cwd, env_overlay, max_log_bytes):
        agent_dir.mkdir(mode=0o700)
        if sidecar is not None:
            (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(json.dumps(sidecar).encode())
        return proc

    monkeypatch.setattr(stream_keeper, "launch", _launch)


@posix_only
async def test_a_keeper_that_reports_an_error_fails_the_spawn(root, tmp_path, monkeypatch, caplog):
    _fake_launch(monkeypatch, _FakeProc(), {"state": "error", "error": "no FIFO at /p"})
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError) as info:
        await transport.spawn("a1", sys.executable, cwd=str(tmp_path))
    assert "could not start the agent" in str(info.value)
    assert "/p" not in str(info.value)
    assert "no FIFO at /p" in caplog.text  # the reason reaches the server log


@posix_only
async def test_a_keeper_that_exits_without_a_record_fails_the_spawn(root, tmp_path, monkeypatch):
    _fake_launch(monkeypatch, _FakeProc(returncode=2), None)
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="exited before it started"):
        await transport.spawn("a1", sys.executable, cwd=str(tmp_path))


@posix_only
async def test_a_keeper_that_never_starts_the_agent_times_out_and_is_ended(
    root, tmp_path, monkeypatch
):
    proc = _FakeProc()
    _fake_launch(monkeypatch, proc, {"state": "starting"})
    monkeypatch.setattr(keeper_transport, "_SPAWN_TIMEOUT", 0.1)
    monkeypatch.setattr(keeper_transport, "_POLL_INTERVAL", 0.01)
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="did not start the agent in time"):
        await transport.spawn("a1", sys.executable, cwd=str(tmp_path))
    assert proc.terminated  # abandoned: no keeper may start an agent after this


@posix_only
async def test_a_record_from_another_process_is_not_adopted(root, tmp_path, monkeypatch):
    # The frozen build's launch returns the bootloader: the keeper pid in keeper.json must
    # be that process or its child. Here it is neither, so the record is not trusted.
    proc = _FakeProc(pid=os.getpid())
    _fake_launch(monkeypatch, proc, {"state": "running", "keeper_pid": 1})
    monkeypatch.setattr(keeper_transport, "keeper_is_live", lambda side: True)
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="does not name the process"):
        await transport.spawn("a1", sys.executable, cwd=str(tmp_path))


@posix_only
def test_our_keeper_is_the_launched_process_or_its_child(monkeypatch):
    monkeypatch.setattr(keeper_transport, "keeper_is_live", lambda side: True)
    proc = _FakeProc(pid=4242)
    assert KeeperTransport._is_our_keeper({"keeper_pid": 4242}, proc)  # type: ignore[arg-type]
    monkeypatch.setattr(procutil, "is_stream_keeper_child_of", lambda pid, parent: parent == 4242)
    assert KeeperTransport._is_our_keeper({"keeper_pid": 77}, proc)  # type: ignore[arg-type]
    assert not KeeperTransport._is_our_keeper({}, proc)  # type: ignore[arg-type]
    monkeypatch.setattr(keeper_transport, "keeper_is_live", lambda side: False)
    assert not KeeperTransport._is_our_keeper({"keeper_pid": 4242}, proc)  # type: ignore[arg-type]


@posix_only
def test_is_stream_keeper_child_of_checks_the_parent_and_the_cmdline():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "-m", "clauster.stream_keeper"]
    )
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert procutil.is_stream_keeper_child_of(child.pid, os.getpid())
        assert not procutil.is_stream_keeper_child_of(child.pid, os.getpid() + 1)
        assert not procutil.is_stream_keeper_child_of(other.pid, os.getpid())
        assert not procutil.is_stream_keeper_child_of(-5, os.getpid())
    finally:
        for proc in (child, other):
            proc.kill()
            proc.wait()


# -- the identity gate -----------------------------------------------------------------


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen]:
    """A live process in its own session whose cmdline passes the hosted-agent gate."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "claude", "stream-json"],
        start_new_session=True,
    )
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _agent_side(proc: subprocess.Popen, **over: Any) -> dict[str, Any]:
    proc_start, ticks = procutil.proc_start_pair(proc.pid)
    side = {
        "state": "running",
        "agent_pid": proc.pid,
        "agent_proc_start": proc_start,
        "agent_start_ticks": ticks,
        "boot_id": procutil.proc_boot_id(),
    }
    side.update(over)
    return side


@posix_only
def test_live_agent_pid_needs_the_recorded_start_identity(sleeper):
    side = _agent_side(sleeper)
    assert keeper_transport.live_agent_pid(side) == sleeper.pid
    ticks = side["agent_start_ticks"]
    if ticks is not None:
        assert keeper_transport.live_agent_pid({**side, "agent_start_ticks": ticks + 1}) is None
    # No start identity at all: alive plus a cmdline match is not enough (fail closed).
    no_identity = {**side, "agent_proc_start": None, "agent_start_ticks": None}
    assert keeper_transport.live_agent_pid(no_identity) is None
    assert keeper_transport.live_agent_pid({**side, "agent_pid": True}) is None
    assert keeper_transport.live_agent_pid({**side, "agent_pid": -3}) is None


@posix_only
def test_end_agent_group_kills_only_a_matching_agent(sleeper, monkeypatch):
    side = _agent_side(sleeper)
    ticks = side["agent_start_ticks"]
    if ticks is not None:
        assert not keeper_transport.end_agent_group({**side, "agent_start_ticks": ticks + 1})
        assert sleeper.poll() is None
    assert keeper_transport.end_agent_group(side)
    assert sleeper.wait(timeout=10) == -signal.SIGKILL


@posix_only
def test_end_agent_group_falls_back_to_the_pid(sleeper, monkeypatch):
    def _no_group(pid, sig):
        raise PermissionError(1, "not permitted")

    monkeypatch.setattr(os, "killpg", _no_group)
    assert keeper_transport.end_agent_group(_agent_side(sleeper))
    assert sleeper.wait(timeout=10) == -signal.SIGKILL


@posix_only
def test_end_agent_group_of_an_agent_that_just_ended(sleeper, monkeypatch):
    def _gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", _gone)
    assert not keeper_transport.end_agent_group(_agent_side(sleeper))


@posix_only
async def test_kill_maps_a_refused_signal(root, sleeper, monkeypatch):
    agent_dir = root / "a1"
    agent_dir.mkdir(parents=True)
    (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(json.dumps(_agent_side(sleeper)).encode())
    transport = KeeperTransport(root, max_log_bytes=_CAP)

    def _refused(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", _refused)
    with pytest.raises(HostedTransportError, match="could not signal the agent"):
        await transport.kill("a1", signal="INT")

    def _gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", _gone)
    assert await transport.kill("a1") == {"success": True}


# -- reattach: replay, gap, exit, a lost keeper ----------------------------------------


@posix_only
async def test_reattach_replays_output_written_while_clauster_was_down(root, claude_bin, fast):
    first = KeeperTransport(root, max_log_bytes=_CAP)
    queue = first.stream("agent1").subscribe()
    await _spawn(first, claude_bin)
    await first.stdin("agent1", _user("before"))
    events = await _events(queue, _line_with("before"))
    cursor = events[-1]["seq"]
    await first.aclose()  # Clauster stops; the keeper and the agent run on

    _write_fifo(root / "agent1", _user("while down"))
    await wait_until(lambda: keeper_transport._stream_end(root / "agent1") > cursor, timeout=10)

    second = KeeperTransport(root, max_log_bytes=_CAP)
    stream = second.stream("agent1")
    queue = stream.subscribe()
    result = await second.reattach("agent1", cursor)
    assert result["found"] and result["running"]
    assert result["firstSeq"] == cursor + 1  # no gap
    assert result["lastSeq"] == keeper_transport._stream_end(root / "agent1")
    events = await _events(queue, _line_with("while down"))
    assert not any("before" in e.get("line", "") for e in events)  # nothing doubled
    assert events[0]["seq"] > cursor
    await second.kill("agent1", signal="KILL")
    await _events(queue, lambda e: e["type"] == "exit")
    await second.aclose()


@posix_only
async def test_reattach_of_an_unknown_agent_is_not_found(root):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    assert await transport.reattach("nobody", 0) == {
        "found": False,
        "running": False,
        "firstSeq": 0,
        "lastSeq": 0,
    }
    # A directory with no usable record is not an agent either.
    (root / "empty").mkdir(parents=True)
    assert not (await transport.reattach("empty", 0))["found"]


@posix_only
async def test_reattach_refuses_a_cursor_past_the_newest_unit(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    await _spawn(transport, claude_bin)
    await transport.aclose()
    again = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="output ends at"):
        await again.reattach("agent1", 10**9)
    await again.kill("agent1", signal="KILL")
    await again.aclose()


@posix_only
async def test_an_ended_agent_always_delivers_its_exit(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    await transport.stdin("agent1", _user("exit 4"))
    exit_event = (await _events(queue, lambda e: e["type"] == "exit"))[-1]
    await transport.aclose()
    await wait_until(
        lambda: stream_keeper.read_sidecar(root / "agent1").get("state") == "exited", timeout=10
    )
    # A restart whose cursor already holds the exit still learns the exit code.
    again = KeeperTransport(root, max_log_bytes=_CAP)
    queue = again.stream("agent1").subscribe()
    result = await again.reattach("agent1", exit_event["seq"])
    assert result["found"] and not result["running"]
    assert result["lastSeq"] == exit_event["seq"]
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events == [exit_event]
    await again.aclose()


@posix_only
async def test_a_reattach_older_than_the_oldest_kept_byte_shows_the_gap_marker(
    root, claude_bin, fast
):
    # A tiny cap, so the keeper rotates and deletes the oldest output while nobody reads.
    first = KeeperTransport(root, max_log_bytes=200)
    queue = first.stream("agent1").subscribe()
    await _spawn(first, claude_bin)
    await first.stdin("agent1", _user("many 30"))
    await _events(queue, _line_with("line 29"))
    await first.aclose()
    oldest = stream_keeper.oldest_offset(root / "agent1")
    assert oldest is not None and oldest > 0

    second = KeeperTransport(root, max_log_bytes=200)
    session = HostedSession(second, "agent1", "")
    view = session.subscribe()
    result = await session.reattach(0)
    assert result["firstSeq"] == oldest + 1
    # The engine's existing gap marker: the browser renders "output lost".
    gap = await asyncio.wait_for(view.get(), 5)
    assert gap["type"] == "gap" and gap["from_seq"] == 0 and gap["to_seq"] == oldest + 1
    assert session.daemon_last_seq >= oldest  # the cursor jumped past the hole
    frame = await asyncio.wait_for(view.get(), 5)
    assert frame["type"] in ("frame", "text")  # the kept output follows the marker
    await session.stop()
    await second.aclose()


@posix_only
@pytest.mark.parametrize("follow", [True, False], ids=["followed", "reattach-alone"])
async def test_reattach_after_the_keeper_died_ends_its_agent(
    root, claude_bin, fast, monkeypatch, follow
):
    first = KeeperTransport(root, max_log_bytes=_CAP)
    queue = first.stream("agent1").subscribe()
    await _spawn(first, claude_bin)
    await first.stdin("agent1", _user("hang"))
    await _events(queue, _line_with("hanging"))
    await first.aclose()
    side = stream_keeper.read_sidecar(root / "agent1")
    os.kill(side["keeper_pid"], signal.SIGKILL)
    await wait_until(lambda: not keeper_transport.keeper_is_live(side), timeout=10)
    await asyncio.sleep(0.3)
    assert keeper_transport.live_agent_pid(side) is not None  # no parent-death signal

    second = KeeperTransport(root, max_log_bytes=_CAP)
    if not follow:
        # The follower also ends such an agent: without it, the reattach must do it itself.
        monkeypatch.setattr(second, "_start_follower", lambda *a, **k: None)
    queue = second.stream("agent1").subscribe()
    result = await second.reattach("agent1", 0)
    assert result["found"] and not result["running"]
    if follow:
        events = await _events(queue, lambda e: e["type"] == "exit")
        assert events[-1]["exit_code"] is None
        assert events[-1]["seq"] == result["lastSeq"]
    await wait_until(lambda: keeper_transport.live_agent_pid(side) is None, timeout=10)
    await second.aclose()


@posix_only
async def test_a_keeper_that_dies_while_followed_ends_its_agent(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    await transport.stdin("agent1", _user("hang"))
    await _events(queue, _line_with("hanging"))
    side = stream_keeper.read_sidecar(root / "agent1")
    os.kill(side["keeper_pid"], signal.SIGKILL)
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events[-1]["exit_code"] is None
    await wait_until(lambda: keeper_transport.live_agent_pid(side) is None, timeout=10)
    await transport.aclose()


@posix_only
@pytest.mark.parametrize(
    "fault", [OSError(5, "Input/output error"), ValueError("I/O operation on closed file")]
)
async def test_a_follower_fault_ends_the_agent_visibly(root, claude_bin, fast, monkeypatch, fault):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    stream = transport.stream("agent1")
    queue = stream.subscribe()
    await _spawn(transport, claude_bin)
    side = stream_keeper.read_sidecar(root / "agent1")

    def _fault():
        raise fault

    monkeypatch.setattr(stream, "_read_step", _fault)
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events[-1]["exit_code"] is None
    await wait_until(lambda: keeper_transport.live_agent_pid(side) is None, timeout=10)
    await transport.aclose()


@posix_only
async def test_a_second_reattach_restarts_the_follower(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    await _events(queue, _line_with("init"))
    result = await transport.reattach("agent1", 0)
    assert result["running"]
    events = await _events(queue, _line_with("init"))  # replayed from 0 again
    assert events[-1]["seq"] > 0
    await transport.kill("agent1", signal="KILL")
    await transport.aclose()


# -- the engine over the keeper: permission parking ------------------------------------


@posix_only
async def test_a_parked_prompt_is_answered_through_the_fifo(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    session = HostedSession(transport, "agent1", str(claude_bin))
    view = session.subscribe()
    await session.start(cwd=str(claude_bin.parent), permission_mode="default")
    await session.send_message("ask r1")
    await wait_until(lambda: session.pending_requests, timeout=10)
    await session.respond_control("r1", {"behavior": "allow"})
    events = await _events(
        view, lambda e: e.get("type") == "frame" and e["frame"].get("type") == "result"
    )
    assert events[-1]["frame"]["behavior"] == "allow"
    assert not session.pending_requests
    await session.stop()
    await transport.aclose()


@posix_only
async def test_a_parked_prompt_fails_closed_when_the_agent_exits(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    session = HostedSession(transport, "agent1", str(claude_bin))
    view = session.subscribe()
    await session.start(cwd=str(claude_bin.parent), permission_mode="default")
    await session.send_message("ask r1")
    await wait_until(lambda: session.pending_requests, timeout=10)
    await session.send_message("exit 2")
    events = await _events(view, lambda e: e.get("type") == "exit")
    resolved = [e for e in events if e.get("type") == "control_resolved"]
    assert resolved and resolved[-1]["behavior"] == "interrupted"
    assert session.status == InstanceStatus.CRASHED
    assert not session.pending_requests and not session.stored_requests
    with pytest.raises(HostedSessionError):  # never answered with an allow
        await session.respond_control("r1", {"behavior": "allow"})
    await transport.aclose()


# -- the manager: a restart, and transports of another kind ----------------------------


@posix_only
async def test_a_restart_reattaches_a_keeper_session_and_replays_the_gap(
    root, claude_bin, fast, tmp_path
):
    store = HostedStateStore(tmp_path / "state")
    first = KeeperTransport(root, max_log_bytes=_CAP)
    manager = HostedManager(store)
    inst = await manager.spawn(
        first,
        project="p",
        label="hosted",
        cwd=str(claude_bin.parent),
        claude_binary=str(claude_bin),
        permission_mode="default",
    )
    pid = inst.claustrum_process_id
    assert pid is not None and inst.hosted_transport == STREAM_KEEPER_KIND
    session = manager.session(pid)
    assert session is not None
    await manager.send(pid, "before")
    await wait_until(
        lambda: any(
            e.get("frame", {}).get("message", {}).get("content") == "before" for e in session._ring
        ),
        timeout=10,
    )
    await manager.aclose()  # Clauster stops: detach, persist the cursor, leave the agent
    await first.aclose()
    assert store.load()[pid]["transport"] == STREAM_KEEPER_KIND

    _write_fifo(root / pid, _user("while down"))
    cursor = store.load()[pid]["daemon_last_seq"]
    await wait_until(lambda: keeper_transport._stream_end(root / pid) > cursor, timeout=10)

    second = KeeperTransport(root, max_log_bytes=_CAP)
    restarted = HostedManager(store)
    await restarted.reattach_all(second)
    session = restarted.session(pid)
    assert session is not None and session.status == InstanceStatus.RUNNING
    view = session.subscribe()
    events = await _events(
        view,
        lambda e: (
            e.get("type") == "frame"
            and e["frame"].get("message", {}).get("content") == "while down"
        ),
    )
    contents = [e.get("frame", {}).get("message", {}).get("content") for e in events]
    assert "before" not in contents  # the persisted cursor was past it
    await restarted.stop(pid, connect=None)
    assert restarted.get_instance(pid).status != InstanceStatus.RUNNING
    await second.aclose()


class _OtherKind:
    """A transport of another kind: it must never be asked about a keeper agent."""

    kind = CLAUSTRUM_KIND
    lost = False
    is_open = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    def stream(self, process_id):
        self.calls.append(f"stream {process_id}")
        raise AssertionError("asked about an agent of another kind")

    async def reattach(self, process_id, from_seq=0):
        raise AssertionError("asked about an agent of another kind")


@posix_only
async def test_a_record_of_another_kind_is_not_reattached_and_is_kept(tmp_path):
    store = HostedStateStore(tmp_path / "state")
    parked = [{"request_id": "r9", "subtype": "can_use_tool", "request": {"tool_name": "Bash"}}]
    store.save(
        {
            "keeperpid": {
                "project": "p",
                "label": "k",
                "transport": STREAM_KEEPER_KIND,
                "parked_requests": parked,
            },
            "oddpid": {"project": "p", "label": "o", "transport": "something-new"},
        }
    )
    manager = HostedManager(store)
    other = _OtherKind()
    await manager.reattach_all(other)  # type: ignore[arg-type]
    row = manager.get_instance("keeperpid")
    assert row is not None and row.status == InstanceStatus.ERROR
    assert "clauster stream keeper" in (row.error_detail or "")
    assert "Bash (request r9)" in (row.error_detail or "")  # the waiting prompt is named
    odd = manager.get_instance("oddpid")
    assert odd is not None and "does not know" in (odd.error_detail or "")
    assert "something-new" not in (odd.error_detail or "")  # no stored text is shown
    saved = store.load()
    assert saved["keeperpid"]["transport"] == STREAM_KEEPER_KIND  # the record is kept
    assert saved["keeperpid"]["parked_requests"] == parked
    assert saved["oddpid"]["transport"] == "something-new"
    assert other.calls == []


async def test_a_new_connection_does_not_retry_a_lost_row_of_another_kind(tmp_path):
    store = HostedStateStore(tmp_path / "state")
    store.save({"keeperpid": {"project": "p", "label": "k", "transport": STREAM_KEEPER_KIND}})
    manager = HostedManager(store)
    other = _OtherKind()
    await manager.reattach_all(other)  # type: ignore[arg-type]
    # As if an earlier connection of the keeper's kind lost the row (TASK-526's retry set).
    lost = hosted._LostRow(object(), (), 0)  # type: ignore[arg-type]
    manager._reattach_retry["keeperpid"] = lost
    await manager.on_connected(other, history_for=None)  # type: ignore[arg-type]
    assert manager._reattach_retry == {"keeperpid": lost}  # kept for its own kind
    assert other.calls == []
    assert manager.get_instance("keeperpid").status == InstanceStatus.ERROR


@posix_only
async def test_a_reconnect_never_rebinds_a_keeper_session(root, claude_bin, fast, tmp_path):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    manager = HostedManager()
    inst = await manager.spawn(
        transport,
        project="p",
        label="hosted",
        cwd=str(claude_bin.parent),
        claude_binary=str(claude_bin),
        permission_mode="default",
    )
    pid = inst.claustrum_process_id
    assert pid is not None
    other = _OtherKind()
    await manager.rebind_all(other)  # type: ignore[arg-type]
    session = manager.session(pid)
    assert session is not None and session.client is transport
    assert session.status == InstanceStatus.RUNNING
    await manager.fail_unreachable("daemon gone")  # the keeper transport is never lost
    assert manager.session(pid) is session and session.status == InstanceStatus.RUNNING
    await manager.stop(pid, connect=None)
    await transport.aclose()


def test_a_1_6_record_reads_as_claustrum():
    row = HostedManager._instance_from_record("pid", {"project": "p"})
    assert row.hosted_transport is None and hosted._kind_of(row) == CLAUSTRUM_KIND
    junk = HostedManager._instance_from_record("pid", {"project": "p", "transport": 7})
    assert hosted._kind_of(junk) == CLAUSTRUM_KIND
    degraded = HostedManager._instance_from_record(
        "pid", {"project": 5, "transport": STREAM_KEEPER_KIND}
    )
    assert degraded.hosted_transport == STREAM_KEEPER_KIND


# -- the stream's reader, on hand-made agent directories -------------------------------


def _segment(agent_dir: Path, base: int, data: bytes) -> Path:
    path = agent_dir / stream_keeper.segment_name(base)
    path.write_bytes(data)
    return path


def _reader(tmp_path: Path) -> tuple[KeeperStream, asyncio.Queue, Path]:
    agent_dir = tmp_path / "a"
    agent_dir.mkdir()
    stream = KeeperStream("a", agent_dir)
    return stream, stream.subscribe(), agent_dir


def _drain(queue: asyncio.Queue) -> list[Mapping]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


@posix_only
def test_a_line_split_across_segments_is_joined(tmp_path):
    stream, queue, agent_dir = _reader(tmp_path)
    _segment(agent_dir, 0, b"one\ntw")
    _segment(agent_dir, 6, b"o\n")
    stream._reset(0, stderr_from_start=False)
    while stream._read_step():
        pass
    assert [(e["line"], e["seq"]) for e in _drain(queue)] == [("one", 4), ("two", 8)]
    assert stream.last_seq == 8


@posix_only
def test_bytes_deleted_before_they_were_read_give_an_overflow_marker(tmp_path, caplog):
    stream, queue, agent_dir = _reader(tmp_path)
    first = _segment(agent_dir, 0, b"aaaa\npart")
    stream._reset(0, stderr_from_start=False)
    stream._read_step()
    # The keeper rotated twice while this reader was slow: segment 9 is gone already.
    first.unlink()
    _segment(agent_dir, 20, b"zz\n")
    stream._read_step()
    events = _drain(queue)
    assert events[0]["line"] == "aaaa"
    assert {"type": "overflow", "dropped": None} in events
    assert events[-1]["line"] == "zz" and events[-1]["seq"] == 23  # no join with "part"
    assert "is lost" in caplog.text


@posix_only
def test_a_write_after_the_end_of_file_is_read_before_the_next_segment(tmp_path, monkeypatch):
    stream, queue, agent_dir = _reader(tmp_path)
    first = _segment(agent_dir, 0, b"ab")
    stream._reset(0, stderr_from_start=False)
    real_next = stream._next_base

    def _next_after_a_late_write():
        # The keeper finished segment 0 between our end of file and our listing.
        with first.open("ab") as fh:
            fh.write(b"c\n")
        _segment(agent_dir, 4, b"d\n")
        return real_next()

    stream._read_step()  # reads "ab"
    monkeypatch.setattr(stream, "_next_base", _next_after_a_late_write)
    stream._read_step()
    monkeypatch.setattr(stream, "_next_base", real_next)
    stream._read_step()
    assert [e["line"] for e in _drain(queue)] == ["abc", "d"]


@posix_only
def test_a_reset_with_no_segment_yet_reads_nothing(tmp_path):
    stream, queue, agent_dir = _reader(tmp_path)
    assert stream._reset(0, stderr_from_start=False) == 0
    assert not stream._read_step()
    _segment(agent_dir, 0, b"x\n")
    assert stream._read_step()
    assert [e["line"] for e in _drain(queue)] == ["x"]


@posix_only
def test_a_listing_that_keeps_changing_is_an_error(tmp_path, monkeypatch):
    stream, _queue, agent_dir = _reader(tmp_path)
    ghost = agent_dir / stream_keeper.segment_name(0)
    monkeypatch.setattr(stream_keeper, "log_segments", lambda _d: [(0, ghost)])
    with pytest.raises(OSError, match="kept changing"):
        stream._reset(0, stderr_from_start=False)
    with pytest.raises(OSError, match="kept changing"):
        keeper_transport._stream_end(agent_dir)


@posix_only
def test_the_exit_flushes_held_partial_lines(tmp_path):
    stream, queue, agent_dir = _reader(tmp_path)
    _segment(agent_dir, 0, b"done\nno newline")
    (agent_dir / stream_keeper.STDERR_NAME).write_bytes(bridge_launch.CAPTURE_HEADER + b"half")
    stream._reset(0, stderr_from_start=True)
    stream._read_step()
    stream._finish(16, 0)
    events = _drain(queue)
    assert [(e.get("stream"), e.get("line"), e["seq"]) for e in events] == [
        ("stdout", "done", 5),
        ("stdout", "no newline", 16),
        ("stderr", "half", 16),
        (None, None, 17),
    ]
    assert events[-1] == {"type": "exit", "seq": 17, "exit_code": 0}


@posix_only
def test_the_exit_reads_all_of_a_stderr_burst(tmp_path, monkeypatch):
    stream, queue, agent_dir = _reader(tmp_path)
    stderr = agent_dir / stream_keeper.STDERR_NAME
    stderr.write_bytes(bridge_launch.CAPTURE_HEADER)
    stream._reset(0, stderr_from_start=True)
    stream._read_stderr()
    monkeypatch.setattr(keeper_transport, "_STDERR_READ_LIMIT", 4)
    with stderr.open("ab") as fh:
        fh.write(b"aa\nbb\ncc\ndd\n")
    stream._finish(0, 1)
    events = _drain(queue)
    assert [e.get("line") for e in events] == ["aa", "bb", "cc", "dd", None]
    assert events[-1]["type"] == "exit"


@posix_only
def test_stderr_skips_its_header_and_notes_a_trim(tmp_path, monkeypatch):
    stream, queue, agent_dir = _reader(tmp_path)
    stderr = agent_dir / stream_keeper.STDERR_NAME
    stderr.write_bytes(bridge_launch.CAPTURE_HEADER + b"e1\n")
    stream._reset(0, stderr_from_start=True)
    stream._read_stderr()
    assert [e["line"] for e in _drain(queue)] == ["e1"]
    stderr.write_bytes(bridge_launch.CAPTURE_HEADER)  # cut back below the read position
    stream._read_stderr()
    assert [e["line"] for e in _drain(queue)] == [keeper_transport._TRIMMED_NOTE]
    stream._read_stderr()  # nothing new
    assert _drain(queue) == []
    monkeypatch.setattr(keeper_transport, "_STDERR_READ_LIMIT", 4)
    with stderr.open("ab") as fh:
        fh.write(b"0123456789")
    for _ in range(3):
        stream._read_stderr()
    assert "".join(e["line"] for e in _drain(queue)).startswith("0123")
    stderr.unlink()
    stream._read_stderr()  # a missing file is no error


@posix_only
def test_a_reattach_does_not_replay_stderr(tmp_path):
    stream, queue, agent_dir = _reader(tmp_path)
    stderr = agent_dir / stream_keeper.STDERR_NAME
    stderr.write_bytes(bridge_launch.CAPTURE_HEADER + b"old\n")
    stream._reset(0, stderr_from_start=False)
    with stderr.open("ab") as fh:
        fh.write(b"new\n")
    stream._read_stderr()
    assert [e["line"] for e in _drain(queue)] == ["new"]


# -- the FIFO writer -------------------------------------------------------------------


@pytest.fixture
def fifo_dir(tmp_path: Path) -> Path:
    agent_dir = tmp_path / "fifo"
    agent_dir.mkdir()
    os.mkfifo(agent_dir / stream_keeper.STDIN_NAME, 0o600)
    return agent_dir


def _read_all(fd: int) -> bytes:
    out = b""
    while True:
        try:
            chunk = os.read(fd, 1 << 20)
        except BlockingIOError:
            return out
        if not chunk:
            return out
        out += chunk


@posix_only
async def test_writes_keep_their_order_through_a_full_pipe(fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        big = b"a" * (1 << 20) + b"\n"
        first = asyncio.ensure_future(writer.write(big))
        await asyncio.sleep(0)  # the first write fills the pipe and leaves a task to finish
        assert writer._task is not None
        second = asyncio.ensure_future(writer.write(b"second\n"))
        received = b""
        while not (first.done() and second.done()):
            received += _read_all(reader)
            await asyncio.sleep(0.005)
        received += _read_all(reader)
        await first
        await second
        assert received == big + b"second\n"
        assert writer._task is None
    finally:
        os.close(reader)


@posix_only
async def test_a_write_with_no_reader_says_the_agent_ended(fifo_dir, tmp_path):
    writer = _FifoWriter(fifo_dir)
    with pytest.raises(HostedTransportError, match="agent has ended"):
        await writer.write(b"x\n")
    gone = _FifoWriter(tmp_path / "nowhere")
    with pytest.raises(HostedTransportError, match="agent has ended"):
        await gone.write(b"x\n")
    assert keeper_transport._stdin_error(OSError(28, "No space left")) == (
        "could not write to the agent's stdin (No space left)"
    )


@posix_only
async def test_a_full_pipe_of_an_ended_agent_fails_and_breaks_the_writer(fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    monkeypatch.setattr(keeper_transport, "_STDIN_CHECK_INTERVAL", 0.0)
    (fifo_dir / stream_keeper.SIDECAR_NAME).write_bytes(b'{"state": "exited"}')
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        with pytest.raises(HostedTransportError, match="agent has ended"):
            await asyncio.wait_for(writer.write(b"a" * (1 << 20)), 10)
        # Part of that message went out, so the agent's input holds a broken line now.
        with pytest.raises(HostedTransportError, match="no more can be"):
            await writer.write(b"next\n")
    finally:
        os.close(reader)


@posix_only
async def test_an_agent_that_never_reads_its_stdin_fails_the_write(fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    monkeypatch.setattr(keeper_transport, "_STDIN_CHECK_INTERVAL", 0.0)
    monkeypatch.setattr(keeper_transport, "_STDIN_STALL_LIMIT", 0.05)
    monkeypatch.setattr(keeper_transport, "live_agent_pid", lambda side: 1)
    (fifo_dir / stream_keeper.SIDECAR_NAME).write_bytes(b'{"state": "running"}')
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        with pytest.raises(HostedTransportError, match="did not read its stdin"):
            await asyncio.wait_for(writer.write(b"a" * (1 << 20)), 10)
    finally:
        os.close(reader)


@posix_only
@pytest.mark.parametrize("steps", [0, 5], ids=["before-its-first-step", "while-it-waits"])
async def test_a_cancelled_writer_task_fails_its_queue(fifo_dir, monkeypatch, steps):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        pending = asyncio.ensure_future(writer.write(b"a" * (1 << 20)))
        await asyncio.sleep(0)
        for _ in range(steps):
            await asyncio.sleep(0.005)
        assert writer._task is not None
        writer._task.cancel()
        with pytest.raises(HostedTransportError, match="was stopped"):
            await asyncio.wait_for(pending, 5)
    finally:
        os.close(reader)


@posix_only
async def test_aclose_fails_a_waiting_write(root, fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    transport = KeeperTransport(fifo_dir.parent, max_log_bytes=_CAP)
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        pending = asyncio.ensure_future(transport.stdin("fifo", b"a" * (1 << 20)))
        await asyncio.sleep(0.01)
        await transport.aclose()
        with pytest.raises(HostedTransportError, match="closed"):
            await asyncio.wait_for(pending, 5)
    finally:
        os.close(reader)


@posix_only
async def test_a_follower_fault_is_logged(root, tmp_path, monkeypatch, caplog):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    stream = transport.stream("x1")

    async def _broken(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr(transport, "_follow", _broken)
    transport._start_follower(stream, None, keeper_lost=False)
    await asyncio.sleep(0.01)
    assert "following the output of x1 failed" in caplog.text
    assert "x1" not in transport._followers


@posix_only
async def test_backpressure_waits_for_a_full_queue_only_so_long(tmp_path, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_BACKPRESSURE_WAIT", 0.05)
    monkeypatch.setattr(keeper_transport, "_POLL_INTERVAL", 0.01)
    transport = KeeperTransport(tmp_path, max_log_bytes=_CAP, queue_maxsize=4)
    stream = transport.stream("q1")
    queue = stream.subscribe()
    for i in range(3):
        queue.put_nowait({"n": i})
    started = time.monotonic()
    await transport._wait_for_room(stream)
    assert time.monotonic() - started >= 0.04
    queue.get_nowait()
    queue.get_nowait()
    await transport._wait_for_room(stream)  # room now: no wait
    stream.unsubscribe(queue)
    stream.begin_replay(0)  # a no-op: the reattach positions the read


# -- review fixes: unreadable records, cancels, stops ----------------------------------


@posix_only
async def test_an_unreadable_record_is_not_taken_for_an_ended_agent(
    root, claude_bin, fast, monkeypatch
):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    side = stream_keeper.read_sidecar(root / "agent1")
    real = keeper_transport._read_record

    def _unreadable(agent_dir):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(keeper_transport, "_read_record", _unreadable)
    await asyncio.sleep(0.5)  # several keeper checks while the record cannot be read
    with pytest.raises(HostedTransportError, match="could not read the agent's record"):
        await transport.kill("agent1", signal="KILL")
    assert keeper_transport.live_agent_pid(side) is not None
    assert all(e["type"] != "exit" for e in _drain(queue))  # no false exit
    monkeypatch.setattr(keeper_transport, "_read_record", real)
    await transport.stdin("agent1", _user("exit 3"))
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events[-1]["exit_code"] == 3
    await transport.aclose()


@posix_only
async def test_a_lost_keeper_with_an_unreadable_record_is_asked_again(
    root, claude_bin, fast, monkeypatch
):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    queue = transport.stream("agent1").subscribe()
    await _spawn(transport, claude_bin)
    await transport.stdin("agent1", _user("hang"))
    await _events(queue, _line_with("hanging"))
    side = stream_keeper.read_sidecar(root / "agent1")
    calls = {"n": 0}
    real = keeper_transport._try_record

    def _second_read_fails(agent_dir):
        # The check reads once; the fresh read before the kill cannot read the record.
        calls["n"] += 1
        return None if calls["n"] % 2 == 0 else real(agent_dir)

    monkeypatch.setattr(keeper_transport, "_try_record", _second_read_fails)
    os.kill(side["keeper_pid"], signal.SIGKILL)
    await wait_until(lambda: not keeper_transport.keeper_is_live(side), timeout=10)
    await asyncio.sleep(0.4)
    assert all(e["type"] != "exit" for e in _drain(queue))
    assert keeper_transport.live_agent_pid(side) is not None
    monkeypatch.setattr(keeper_transport, "_try_record", real)
    events = await _events(queue, lambda e: e["type"] == "exit")
    assert events[-1]["exit_code"] is None
    await wait_until(lambda: keeper_transport.live_agent_pid(side) is None, timeout=10)
    await transport.aclose()


@posix_only
async def test_reattach_refuses_an_unreadable_record(root):
    agent_dir = root / "a1"
    agent_dir.mkdir(parents=True)
    (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(b"{not json")
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="could not read the agent's files"):
        await transport.reattach("a1", 0)
    (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(b"[1]")
    with pytest.raises(HostedTransportError, match="could not read the agent's files"):
        await transport.reattach("a1", 0)


@posix_only
async def test_kill_does_not_signal_an_agent_that_no_longer_matches(root, sleeper):
    side = _agent_side(sleeper)
    if side["agent_start_ticks"] is None:
        pytest.skip("this platform records no start ticks")
    agent_dir = root / "a1"
    agent_dir.mkdir(parents=True)
    stale = {**side, "agent_start_ticks": side["agent_start_ticks"] + 1}
    (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(json.dumps(stale).encode())
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    assert await transport.kill("a1", signal="KILL") == {"success": True}
    await asyncio.sleep(0.1)
    assert sleeper.poll() is None  # the pid now names another process: not signalled


@posix_only
async def test_a_spawn_cancelled_during_its_launch_ends_what_it_started(
    root, claude_bin, fast, monkeypatch
):
    real_launch = stream_keeper.launch
    started: list[subprocess.Popen] = []

    def _slow_launch(*args, **kwargs):
        time.sleep(0.3)
        proc = real_launch(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(stream_keeper, "launch", _slow_launch)
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    task = asyncio.ensure_future(_spawn(transport, claude_bin))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await wait_until(lambda: started, timeout=10)
    await wait_until(lambda: started[0].poll() is not None, timeout=10)
    side = stream_keeper.read_sidecar(root / "agent1")
    assert keeper_transport.live_agent_pid(side) is None
    assert transport._followers == {}


@posix_only
async def test_a_spawn_whose_output_cannot_be_opened_is_ended(root, claude_bin, fast, monkeypatch):
    def _broken(self, pos, *, stderr_from_start):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(KeeperStream, "_reset", _broken)
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    with pytest.raises(HostedTransportError, match="could not read the agent's output"):
        await _spawn(transport, claude_bin)
    side = stream_keeper.read_sidecar(root / "agent1")
    await wait_until(lambda: keeper_transport.live_agent_pid(side) is None, timeout=10)


@posix_only
async def test_aclose_does_not_wait_for_the_keepers_it_leaves_running(root, claude_bin, fast):
    transport = KeeperTransport(root, max_log_bytes=_CAP)
    await _spawn(transport, claude_bin, "agent1")
    await _spawn(transport, claude_bin, "agent2")
    started = time.monotonic()
    await transport.aclose()
    assert time.monotonic() - started < 2.0  # no 5 s reap wait per keeper
    for name in ("agent1", "agent2"):
        side = stream_keeper.read_sidecar(root / name)
        assert keeper_transport.keeper_is_live(side)  # they run on for the next start


@posix_only
async def test_stopping_a_follower_keeps_the_callers_own_cancel(tmp_path):
    transport = KeeperTransport(tmp_path, max_log_bytes=_CAP)

    async def _slow_follower():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # a follower that takes a while to stop
            raise

    transport._followers["x1"] = asyncio.ensure_future(_slow_follower())
    await asyncio.sleep(0)
    caller = asyncio.ensure_future(transport._stop_follower("x1"))
    await asyncio.sleep(0.05)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    # A stop that nobody cancels still returns normally.
    transport._followers["x2"] = asyncio.ensure_future(_slow_follower())
    await asyncio.sleep(0)
    await transport._stop_follower("x2")


@posix_only
async def test_two_reattaches_at_once_leave_one_follower(root, claude_bin, fast):
    first = KeeperTransport(root, max_log_bytes=_CAP)
    await _spawn(first, claude_bin)
    await first.aclose()
    second = KeeperTransport(root, max_log_bytes=_CAP)
    results = await asyncio.gather(second.reattach("agent1", 0), second.reattach("agent1", 0))
    assert all(r["found"] for r in results)
    followers = [
        task
        for task in asyncio.all_tasks()
        if task.get_coro().__qualname__ == "KeeperTransport._follow" and not task.done()
    ]
    assert len(followers) == 1 and list(second._followers.values()) == followers
    await second.kill("agent1", signal="KILL")
    await second.aclose()


@posix_only
async def test_a_write_waits_on_an_unreadable_record_until_the_stall_limit(fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    monkeypatch.setattr(keeper_transport, "_STDIN_CHECK_INTERVAL", 0.0)
    monkeypatch.setattr(keeper_transport, "_STDIN_STALL_LIMIT", 0.05)
    (fifo_dir / stream_keeper.SIDECAR_NAME).write_bytes(b"{not json")
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        # Unknown is not "ended": only the stall limit fails the write.
        with pytest.raises(HostedTransportError, match="did not read its stdin"):
            await asyncio.wait_for(writer.write(b"a" * (1 << 20)), 10)
    finally:
        os.close(reader)


@posix_only
async def test_a_cancelled_caller_does_not_take_its_write_back(fifo_dir, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_STDIN_RETRY", 0.005)
    reader = os.open(fifo_dir / stream_keeper.STDIN_NAME, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = _FifoWriter(fifo_dir)
        big = b"a" * (1 << 20) + b"\n"
        caller = asyncio.ensure_future(writer.write(big))
        await asyncio.sleep(0.01)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        received = b""
        while writer._queue or writer._task is not None:
            received += _read_all(reader)
            await asyncio.sleep(0.005)
        received += _read_all(reader)
        assert received == big  # the bytes still went out, whole and in order
    finally:
        os.close(reader)


@posix_only
def test_a_long_line_read_in_many_chunks_is_one_line(tmp_path, monkeypatch):
    monkeypatch.setattr(keeper_transport, "_READ_CHUNK", 3)
    stream, queue, agent_dir = _reader(tmp_path)
    _segment(agent_dir, 0, b"abcdefghij\nkl")
    stream._reset(0, stderr_from_start=False)
    while stream._read_step():
        pass
    assert [(e["line"], e["seq"]) for e in _drain(queue)] == [("abcdefghij", 11)]
    assert bytes(stream._partial) == b"kl"
