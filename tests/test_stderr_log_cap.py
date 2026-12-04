"""The standard bridge's captured stdout+stderr: its size cap and its startup-death reason.

TASK-592: the ``.stderr.log`` beside a standard bridge's ``--debug-file`` grew without limit,
because ``claude remote-control`` redraws its status screen on stdout all the time. The poll
loop now cuts it back to its startup output once it passes a cap, and the bridge appends
after the cut. TASK-597 made the cap a key, ``logs.stderr_log_max_size_mb``. TASK-578: a
startup death the watch reconciles (CRASHED or STOPPED) keeps the reason the bridge wrote
there.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from clauster import bridge_launch
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.runner import SessionRunner

_CAP = 64 * 1024
_HEAD = 4 * 1024
_MB = 1024 * 1024
_H = bridge_launch.CAPTURE_HEADER


@pytest.fixture
def small_cap(monkeypatch):
    """Shrink the kept head; the trim tests pass the small ``_CAP`` themselves."""
    monkeypatch.setattr(bridge_launch, "STDERR_LOG_KEEP_HEAD_BYTES", _HEAD)


def _trim(path: Path) -> bool:
    return bridge_launch.trim_capture_log(path, max_bytes=_CAP)


def _instance(log: Path | None, **kw) -> RemoteControlInstance:
    return RemoteControlInstance(project="x", label="x", bridge_debug_log_path=log, **kw)


async def _wait_for(path: Path, needle: bytes, timeout: float = 30.0) -> bytes:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = path.read_bytes() if path.exists() else b""
        if needle in data:
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"{needle!r} never reached {path}")


# ----- the trim itself ------------------------------------------------------


def test_trim_leaves_a_file_under_the_cap_alone(tmp_path, small_cap):
    path = tmp_path / "b.stderr.log"
    path.write_bytes(_H + b"x\n" * (_CAP // 4))
    assert _trim(path) is False
    assert path.stat().st_size == len(_H) + _CAP // 2


def test_trim_keeps_the_head_up_to_a_line_end_and_a_note(tmp_path, small_cap):
    path = tmp_path / "b.stderr.log"
    head = _H + b"Error: the reason a start failed\n"
    line = b"Capacity: 1/32 " + b"." * 40 + b"\n"
    path.write_bytes(head + line * (_CAP // len(line) + 10))
    assert _trim(path) is True
    data = path.read_bytes()
    assert data.startswith(head)
    kept, note = data[len(_H) :].split(b"[clauster]", 1)
    assert len(_H) + len(kept) <= _HEAD
    assert kept.endswith(b"\n")  # never a half line in front of the note
    assert b"limit" in note and note.endswith(b"\n")
    assert len(data) < _HEAD + 200


def test_trim_with_no_line_end_after_the_header_keeps_the_header(tmp_path, small_cap):
    # A spinner of carriage returns has no line end: the cut still keeps the header line.
    path = tmp_path / "b.stderr.log"
    path.write_bytes(_H + b"spin\r" * _CAP)
    assert _trim(path) is True
    assert path.read_bytes().startswith(_H + b"[clauster] This log reached")


def test_trim_leaves_a_file_without_the_header_alone(tmp_path, small_cap):
    # A bridge that an older Clauster started holds a plain descriptor. A cut would make it
    # write at its old offset, behind a hole of zeros, so its file is not touched.
    path = tmp_path / "b.stderr.log"
    path.write_bytes(b"y\n" * _CAP)
    assert _trim(path) is False
    assert path.stat().st_size == 2 * _CAP


def test_trim_of_a_missing_file_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        _trim(tmp_path / "gone.stderr.log")


def test_trim_note_never_recreates_a_file_deleted_after_the_cut(tmp_path, small_cap, monkeypatch):
    # Retention can delete the file between the cut and the note: the note must not bring
    # back a file that holds only the note.
    path = tmp_path / "b.stderr.log"
    path.write_bytes(_H + b"y\n" * _CAP)
    real = bridge_launch.os.truncate

    def cut_then_deleted(p, length):
        real(p, length)
        os.unlink(p)

    monkeypatch.setattr(bridge_launch.os, "truncate", cut_then_deleted)
    with pytest.raises(FileNotFoundError):
        _trim(path)
    assert not path.exists()


@pytest.mark.parametrize("line", [b"y\n", b"w" * 300 + b"\n"], ids=["short", "long"])
def test_trim_after_a_trim_does_not_stack_notes(tmp_path, small_cap, line):
    # With lines longer than the note, the kept head plus the note fits in the next read.
    path = tmp_path / "b.stderr.log"
    path.write_bytes(_H + b"head\n" + line * (_CAP // len(line) + 1))
    for _ in range(4):
        assert _trim(path) is True
        with path.open("ab") as fh:
            fh.write(line * (_CAP // len(line) + 1))
    assert path.read_bytes().count(b"[clauster] This log reached") == 1


# ----- the append-only descriptor -------------------------------------------


def _child_script(go: Path) -> str:
    # Bytes through `sys.stdout.buffer`, so Windows text mode adds no carriage returns.
    return (
        "import os, sys, time\n"
        "out = sys.stdout.buffer\n"
        f"out.write(b'first\\n' + (b'r' * 99 + b'\\n') * {_CAP // 50})\n"
        "out.write(b'PHASE-1\\n'); out.flush()\n"
        f"go = {str(go)!r}\n"
        "for _ in range(600):\n"
        "    if os.path.exists(go): break\n"
        "    time.sleep(0.05)\n"
        "out.write(b'AFTER-TRIM\\n'); out.flush()\n"
    )


def _run_child_and_trim(path: Path, fd: int, go: Path) -> bool:
    """Let a child write past the cap on ``fd``, trim once, then let it write one more line."""
    try:
        child = subprocess.Popen([sys.executable, "-c", _child_script(go)], stdout=fd)
    finally:
        os.close(fd)
    try:
        deadline = time.monotonic() + 30
        while b"PHASE-1" not in path.read_bytes():
            assert time.monotonic() < deadline, "the child never wrote its first phase"
            time.sleep(0.05)
        assert path.stat().st_size > _CAP
        trimmed = _trim(path)
        go.touch()
        assert child.wait(timeout=30) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    return trimmed


def test_capture_fd_appends_after_a_trim_from_a_child_process(tmp_path, small_cap):
    # The real shape on every OS: a child holds the descriptor and keeps writing while this
    # process cuts the file. Only an append-only descriptor writes after the cut; a plain one
    # writes at its old offset and leaves a hole or zeros in front (TASK-592).
    path = tmp_path / "b.stderr.log"
    assert _run_child_and_trim(path, bridge_launch.open_capture_fd(path), tmp_path / "go")
    data = path.read_bytes()
    assert b"\x00" not in data
    assert data.endswith(b"AFTER-TRIM\n")
    assert data.startswith(_H + b"first\n")
    assert len(data) < _HEAD + 300


def test_a_plain_descriptor_from_an_older_clauster_is_never_cut(tmp_path, small_cap):
    # The upgrade path: a bridge that survives the restart holds the old `open("wb")` fd. The
    # cap leaves its file alone, so it grows as before and never fills with zeros.
    path = tmp_path / "b.stderr.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    assert _run_child_and_trim(path, fd, tmp_path / "go") is False
    data = path.read_bytes()
    assert b"\x00" not in data
    assert data.endswith(b"AFTER-TRIM\n")


class _FakeWin:
    """Stand-ins for `_winapi` and `msvcrt` that record the calls."""

    def __init__(self) -> None:
        self.calls: dict = {}
        self.winapi = types.SimpleNamespace(
            CreateFile=lambda *a: self.calls.setdefault("create", a) and 1234,
            CloseHandle=lambda h: self.calls.setdefault("closed", h),
        )
        self.msvcrt = types.SimpleNamespace(
            open_osfhandle=lambda h, flags: self.calls.setdefault("osf", (h, flags)) and 7
        )


@pytest.mark.parametrize(("create", "disposition"), [(True, 4), (False, 3)])
def test_append_fd_on_windows_opens_append_only(monkeypatch, tmp_path, create, disposition):
    # The Windows leg, on any OS: the handle must carry FILE_APPEND_DATA and NOT
    # FILE_WRITE_DATA (0x2), or the OS writes the child's output at its old offset.
    # OPEN_ALWAYS (4) to make the file, OPEN_EXISTING (3) for the note: no overwrite
    # disposition, which would imply FILE_WRITE_DATA.
    fake = _FakeWin()
    monkeypatch.setitem(sys.modules, "_winapi", fake.winapi)
    monkeypatch.setitem(sys.modules, "msvcrt", fake.msvcrt)
    monkeypatch.setattr(bridge_launch.sys, "platform", "win32")
    assert bridge_launch._append_fd(tmp_path / "b.stderr.log", create=create) == 7
    name, access, share, _sa, disp, _flags, _tmpl = fake.calls["create"]
    assert name == str(tmp_path / "b.stderr.log")
    assert access & 0x0004  # FILE_APPEND_DATA
    assert not access & 0x0002  # no FILE_WRITE_DATA
    assert share == 0x0003  # read + write sharing, as the C runtime's open had
    assert disp == disposition
    handle, flags = fake.calls["osf"]
    assert handle == 1234
    assert flags & os.O_APPEND
    assert "closed" not in fake.calls


def test_append_fd_on_windows_closes_the_handle_when_wrapping_fails(monkeypatch, tmp_path):
    closed: list[int] = []

    def boom(_h, _flags):
        raise OSError("no fd")

    monkeypatch.setitem(
        sys.modules,
        "_winapi",
        types.SimpleNamespace(CreateFile=lambda *a: 99, CloseHandle=closed.append),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(open_osfhandle=boom))
    monkeypatch.setattr(bridge_launch.sys, "platform", "win32")
    with pytest.raises(OSError, match="no fd"):
        bridge_launch._append_fd(tmp_path / "b.stderr.log", create=True)
    assert closed == [99]


def test_open_capture_fd_closes_the_fd_when_the_header_write_fails(monkeypatch, tmp_path):
    closed: list[int] = []
    real_close = os.close

    def no_space(_fd, _data):
        raise OSError("no space left on device")

    def close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(bridge_launch.os, "write", no_space)
    monkeypatch.setattr(bridge_launch.os, "close", close)
    with pytest.raises(OSError, match="no space"):
        bridge_launch.open_capture_fd(tmp_path / "b.stderr.log")
    assert len(closed) == 1


def test_open_capture_fd_refuses_a_short_header_write(monkeypatch, tmp_path):
    # A partial header would show in error_detail and never match the trim's check.
    monkeypatch.setattr(bridge_launch.os, "write", lambda _fd, data: len(data) - 1)
    with pytest.raises(OSError, match="header"):
        bridge_launch.open_capture_fd(tmp_path / "b.stderr.log")


def test_open_capture_fd_never_empties_an_existing_file(tmp_path, small_cap):
    # Stems are unique per spawn, so this does not happen. If it did, both OSes keep the old
    # content, the header lands after it, and the trim leaves that file alone (fail safe).
    path = tmp_path / "b.stderr.log"
    path.write_bytes(b"older\n" * _CAP)
    os.close(bridge_launch.open_capture_fd(path))
    assert path.read_bytes().startswith(b"older\n")
    assert _trim(path) is False


# ----- the runner's per-instance cap ----------------------------------------


def _runner(runner_config, cap_mb: int = 1) -> SessionRunner:
    config, claude_json = runner_config
    config.logs.stderr_log_max_size_mb = cap_mb
    return SessionRunner(config, claude_json=claude_json)


def test_cap_stderr_log_trims_a_standard_bridges_file(tmp_path, runner_config, small_cap):
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(_H + b"z\n" * _MB)
    _runner(runner_config)._cap_stderr_log(_instance(log))
    assert stderr.stat().st_size < _HEAD + 200


def test_cap_stderr_log_follows_a_configured_cap(tmp_path, runner_config, small_cap):
    # TASK-597: `logs.stderr_log_max_size_mb` sets the cap. At 2 MB a 1.5 MB file is under
    # it (the default 1 MB cap would cut it), and a 2.5 MB file is cut back to its head.
    runner = _runner(runner_config, cap_mb=2)
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(_H + b"z\n" * (3 * _MB // 4))
    runner._cap_stderr_log(_instance(log))
    assert stderr.stat().st_size == len(_H) + 3 * _MB // 2
    with stderr.open("ab") as fh:
        fh.write(b"z\n" * (_MB // 2))
    runner._cap_stderr_log(_instance(log))
    data = stderr.read_bytes()
    assert len(data) < _HEAD + 200
    assert b"2048 KiB limit" in data


def test_cap_stderr_log_skips_pty_and_logless_rows(tmp_path, runner_config, small_cap):
    runner = _runner(runner_config)
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(_H + b"z\n" * _MB)
    runner._cap_stderr_log(_instance(log, resume_mode="pty"))
    runner._cap_stderr_log(_instance(None))
    assert stderr.stat().st_size == len(_H) + 2 * _MB


def test_cap_stderr_log_is_best_effort(tmp_path, runner_config, small_cap, caplog, monkeypatch):
    runner = _runner(runner_config)
    log = tmp_path / "b.log"
    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._cap_stderr_log(_instance(log))  # no file yet: a silent no-op
    assert not caplog.records
    (tmp_path / "b.stderr.log").write_bytes(_H + b"z\n" * _MB)

    def refused(_path, _length):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(bridge_launch.os, "truncate", refused)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._cap_stderr_log(_instance(log))
    assert any("could not cap the stderr log" in r.message for r in caplog.records)


def test_capture_error_detail_leaves_out_the_header(tmp_path):
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(_H)
    inst = _instance(log)
    SessionRunner._capture_error_detail(inst)
    assert inst.error_detail is None  # the bridge wrote nothing: no reason to show
    stderr.write_bytes(_H + b"Error: refused (HTTP 409)\n")
    SessionRunner._capture_error_detail(inst)
    assert inst.error_detail == "Error: refused (HTTP 409)"


async def test_poll_loop_caps_a_chatty_live_bridge(
    runner_config, monkeypatch, small_cap, tmp_path
):
    # AC: a bridge that writes more than the cap to stdout. The live service's poll loop cuts
    # the file, and the bridge's next output lands right after the cut, on every OS.
    go = tmp_path / "go"
    # A configured cap of 2 MB, not the 1 MB default (TASK-597).
    monkeypatch.setenv("FAKE_CLAUDE_STDOUT_BYTES", str(3 * _MB))
    monkeypatch.setenv("FAKE_CLAUDE_STDOUT_GO", str(go))
    runner = _runner(runner_config, cap_mb=2)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert inst.bridge_debug_log_path is not None
    stderr = SessionRunner._stderr_path_for(inst.bridge_debug_log_path)
    try:
        await _wait_for(stderr, b"REDRAW-PHASE-1-DONE")
        assert stderr.stat().st_size > 2 * _MB
        await runner.poll_once(side_effects=False)  # an observer never writes the log set
        assert stderr.stat().st_size > 2 * _MB
        await runner.poll_once()
        assert stderr.stat().st_size < _HEAD + 300
        go.touch()
        # The fake writes text, so Windows ends its lines with a carriage return too.
        data = await _wait_for(stderr, b"AFTER-TRIM")
        assert b"\x00" not in data
        assert data.rstrip().endswith(b"AFTER-TRIM")
        assert len(data) < _CAP
    finally:
        await runner.stop(inst.instance_id)


async def test_poll_loop_leaves_the_file_alone_while_the_startup_watch_owns_it(
    runner_config, monkeypatch, small_cap
):
    # The watch reads this file for the reason of a failed start. A cut during that read
    # would replace the reason with the startup head, so the poll loop waits until the watch
    # is done.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    assert inst.bridge_debug_log_path is not None
    stderr = SessionRunner._stderr_path_for(inst.bridge_debug_log_path)
    try:
        with stderr.open("ab") as fh:
            fh.write(b"redraw\n" * (_MB // 4))  # past the 1 MB default cap
        await runner.poll_once()
        assert inst.status is InstanceStatus.STARTING
        assert stderr.stat().st_size > _MB
    finally:
        await runner.stop(inst.instance_id)


# ----- TASK-578: the startup watch's death keeps the bridge's reason --------

_REASON = (
    "Error: this environment is already served by a terminal claude remote-control on "
    "this device (HTTP 409)"
)


@pytest.mark.parametrize(
    ("spawn_mode", "end"),
    [("same-dir", InstanceStatus.CRASHED), ("session", InstanceStatus.STOPPED)],
)
async def test_startup_watch_death_shows_the_stderr_reason(
    runner_config, monkeypatch, spawn_mode, end
):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stderr_error")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "0.8")  # dies after the readiness wait
    monkeypatch.setenv("FAKE_CLAUDE_STDERR", _REASON)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    seen: list[tuple[InstanceStatus, str | None]] = []
    real = runner._spawner._reconcile_status

    def spy(instance, alive):
        real(instance, alive)
        seen.append((instance.status, instance.error_detail))

    monkeypatch.setattr(runner._spawner, "_reconcile_status", spy)
    inst = await runner.spawn("alpha", spawn_mode=spawn_mode)
    assert inst.status is InstanceStatus.STARTING
    assert inst.error_detail is None
    await runner._startup_watches[inst.instance_id]
    assert inst.status is end
    assert "HTTP 409" in (inst.error_detail or "")
    assert "[clauster]" not in (inst.error_detail or "")
    # The reason was on the row the moment its status changed (the TASK-544 rule).
    assert seen and seen[0][0] is end and "HTTP 409" in (seen[0][1] or "")


async def test_startup_watch_death_with_no_stderr_keeps_no_reason(runner_config, monkeypatch):
    # A killed bridge wrote nothing, so the row carries no invented reason.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    runner._procs[inst.instance_id].kill()
    await runner._startup_watches[inst.instance_id]
    assert inst.status is InstanceStatus.CRASHED
    assert inst.error_detail is None
