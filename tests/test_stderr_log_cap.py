"""The standard bridge's captured stdout+stderr: its size cap and its startup-death reason.

TASK-592: the ``.stderr.log`` beside a standard bridge's ``--debug-file`` grew without limit,
because ``claude remote-control`` redraws its status screen on stdout all the time. The poll
loop now cuts it back to its startup output once it passes a fixed cap, and the bridge appends
after the cut. TASK-578: a startup death the watch reconciles (CRASHED or STOPPED) keeps the
reason the bridge wrote there.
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


@pytest.fixture
def small_cap(monkeypatch):
    """Shrink the cap so a test writes kilobytes, not a megabyte."""
    monkeypatch.setattr(bridge_launch, "STDERR_LOG_MAX_BYTES", _CAP)
    monkeypatch.setattr(bridge_launch, "STDERR_LOG_KEEP_HEAD_BYTES", _HEAD)


def _instance(log: Path, **kw) -> RemoteControlInstance:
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
    path.write_bytes(b"x\n" * (_CAP // 2))
    assert bridge_launch.trim_capture_log(path) is False
    assert path.stat().st_size == _CAP


def test_trim_keeps_the_head_up_to_a_line_end_and_a_note(tmp_path, small_cap):
    path = tmp_path / "b.stderr.log"
    head = b"Error: the reason a start failed\n"
    line = b"Capacity: 1/32 " + b"." * 40 + b"\n"
    path.write_bytes(head + line * (_CAP // len(line) + 10))
    assert bridge_launch.trim_capture_log(path) is True
    data = path.read_bytes()
    assert data.startswith(head)
    kept, note = data.split(b"[clauster]", 1)
    assert len(kept) <= _HEAD
    assert kept.endswith(b"\n")  # never a half line in front of the note
    assert b"limit" in note and note.endswith(b"\n")
    assert len(data) < _HEAD + 200


def test_trim_with_no_line_end_in_the_head_keeps_only_the_note(tmp_path, small_cap):
    path = tmp_path / "b.stderr.log"
    path.write_bytes(b"x" * (_CAP + 1))
    assert bridge_launch.trim_capture_log(path) is True
    assert path.read_bytes().startswith(b"[clauster]")


def test_trim_of_a_missing_file_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        bridge_launch.trim_capture_log(tmp_path / "gone.stderr.log")


def test_trim_after_a_trim_does_not_stack_notes(tmp_path, small_cap):
    path = tmp_path / "b.stderr.log"
    path.write_bytes(b"head\n" + b"y\n" * _CAP)
    bridge_launch.trim_capture_log(path)
    with path.open("ab") as fh:
        fh.write(b"z\n" * _CAP)
    bridge_launch.trim_capture_log(path)
    assert path.read_bytes().count(b"[clauster]") == 1


# ----- the append-only descriptor -------------------------------------------


def test_capture_fd_appends_after_a_trim_from_a_child_process(tmp_path, small_cap):
    # The real shape on every OS: a child holds the descriptor and keeps writing while this
    # process cuts the file. Only an append-only descriptor writes after the cut; a plain one
    # writes at its old offset and leaves a hole or zeros in front (TASK-592).
    path = tmp_path / "b.stderr.log"
    go = tmp_path / "go"
    fd = bridge_launch.open_capture_fd(path)
    # Bytes through `sys.stdout.buffer`, so Windows text mode adds no carriage returns.
    script = (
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
    try:
        child = subprocess.Popen([sys.executable, "-c", script], stdout=fd)
    finally:
        os.close(fd)
    try:
        deadline = time.monotonic() + 30
        while b"PHASE-1" not in path.read_bytes():
            assert time.monotonic() < deadline, "the child never wrote its first phase"
            time.sleep(0.05)
        assert path.stat().st_size > _CAP
        assert bridge_launch.trim_capture_log(path) is True
        go.touch()
        assert child.wait(timeout=30) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    data = path.read_bytes()
    assert b"\x00" not in data
    assert data.endswith(b"AFTER-TRIM\n")
    assert data.startswith(b"first\n")
    assert len(data) < _HEAD + 300


def test_capture_fd_on_windows_opens_append_only(monkeypatch, tmp_path):
    # The Windows leg, on any OS: the handle must carry FILE_APPEND_DATA and NOT
    # FILE_WRITE_DATA (0x2), or the OS writes the child's output at its old offset.
    calls: dict = {}
    fake_winapi = types.SimpleNamespace(
        CreateFile=lambda *a: calls.setdefault("create", a) and 1234,
        CloseHandle=lambda h: calls.setdefault("closed", h),
    )
    fake_msvcrt = types.SimpleNamespace(
        open_osfhandle=lambda h, flags: calls.setdefault("osf", (h, flags)) and 7
    )
    monkeypatch.setitem(sys.modules, "_winapi", fake_winapi)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(bridge_launch.sys, "platform", "win32")
    assert bridge_launch.open_capture_fd(tmp_path / "b.stderr.log") == 7
    name, access, share, _sa, disposition, _flags, _tmpl = calls["create"]
    assert name == str(tmp_path / "b.stderr.log")
    assert access & 0x0004  # FILE_APPEND_DATA
    assert not access & 0x0002  # no FILE_WRITE_DATA
    assert share == 0x0003  # read + write sharing, as the C runtime's open had
    assert disposition == 4  # OPEN_ALWAYS: no implied FILE_WRITE_DATA for an overwrite
    assert calls["osf"][0] == 1234
    assert "closed" not in calls


def test_capture_fd_on_windows_closes_the_handle_when_wrapping_fails(monkeypatch, tmp_path):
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
        bridge_launch.open_capture_fd(tmp_path / "b.stderr.log")
    assert closed == [99]


# ----- the runner's per-instance cap ----------------------------------------


def test_cap_stderr_log_trims_a_standard_bridges_file(tmp_path, small_cap):
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(b"z\n" * _CAP)
    SessionRunner._cap_stderr_log(_instance(log))
    assert stderr.stat().st_size < _HEAD + 200


def test_cap_stderr_log_skips_pty_and_logless_rows(tmp_path, small_cap):
    log = tmp_path / "b.log"
    stderr = tmp_path / "b.stderr.log"
    stderr.write_bytes(b"z\n" * _CAP)
    SessionRunner._cap_stderr_log(_instance(log, resume_mode="pty"))
    SessionRunner._cap_stderr_log(_instance(None))
    assert stderr.stat().st_size == 2 * _CAP


def test_cap_stderr_log_is_best_effort(tmp_path, small_cap, caplog, monkeypatch):
    log = tmp_path / "b.log"
    SessionRunner._cap_stderr_log(_instance(log))  # no file yet: silent no-op
    (tmp_path / "b.stderr.log").write_bytes(b"z\n" * _CAP)

    def refused(_path, _length):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(bridge_launch.os, "truncate", refused)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        SessionRunner._cap_stderr_log(_instance(log))
    assert any("could not cap the stderr log" in r.message for r in caplog.records)


async def test_poll_loop_caps_a_chatty_live_bridge(
    runner_config, monkeypatch, small_cap, tmp_path
):
    # AC: a bridge that writes more than the cap to stdout. The live service's poll loop cuts
    # the file, and the bridge's next output lands right after the cut, on every OS.
    go = tmp_path / "go"
    monkeypatch.setenv("FAKE_CLAUDE_STDOUT_BYTES", str(3 * _CAP))
    monkeypatch.setenv("FAKE_CLAUDE_STDOUT_GO", str(go))
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert inst.bridge_debug_log_path is not None
    stderr = SessionRunner._stderr_path_for(inst.bridge_debug_log_path)
    try:
        await _wait_for(stderr, b"REDRAW-PHASE-1-DONE")
        assert stderr.stat().st_size > _CAP
        await runner.poll_once(side_effects=False)  # an observer never writes the log set
        assert stderr.stat().st_size > _CAP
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
