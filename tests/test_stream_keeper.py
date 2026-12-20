"""Tests for the stream keeper (TASK-611.2): the sidecar that holds a hosted agent's pipes.

POSIX only, like the keeper: Windows keeps the claustrum daemon for 1.7.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import psutil
import pytest

from clauster import bridge_launch, frozen_bundle, procutil, stream_keeper

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stream keeper is POSIX-only")

# The log cap the launcher passes for the default `logs.stderr_log_max_size_mb: 1`.
_CAP = 1024 * 1024

# A fake hosted agent: one command per stdin line. `exit N` exits with N, `err T` writes T
# to stderr, `big N` writes a line of N bytes, `env NAME` and `cwd` report those, `closeout`
# closes stdout, `child` starts a process that holds stdout open, and anything else is
# echoed as a JSON line. End of file on stdin exits with 9, so a
# test can tell a stdin EOF from an `exit`.
_FAKE_AGENT = textwrap.dedent(
    """
    import json, os, subprocess, sys
    for raw in sys.stdin.buffer:
        line = raw.decode().rstrip("\\n")
        cmd, _, arg = line.partition(" ")
        if cmd == "exit":
            sys.exit(int(arg))
        if cmd == "err":
            sys.stderr.write(arg + "\\n")
            sys.stderr.flush()
            continue
        if cmd == "big":
            sys.stdout.write("x" * int(arg) + "\\n")
            sys.stdout.flush()
            continue
        if cmd == "env":
            sys.stdout.write(json.dumps({"env": os.environ.get(arg)}) + "\\n")
            sys.stdout.flush()
            continue
        if cmd == "cwd":
            sys.stdout.write(json.dumps({"cwd": os.getcwd()}) + "\\n")
            sys.stdout.flush()
            continue
        if cmd == "closeout":
            sys.stdout.flush()
            os.close(1)
            sys.stdout = open(os.devnull, "w")
            continue
        if cmd == "child":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            open(arg, "w").write(str(child.pid))
            continue
        sys.stdout.write(json.dumps({"echo": line}) + "\\n")
        sys.stdout.flush()
    sys.exit(9)
    """
)


@pytest.fixture
def agent_argv(tmp_path: Path) -> list[str]:
    script = tmp_path / "fake_agent.py"
    script.write_text(_FAKE_AGENT, encoding="utf-8")
    return [sys.executable, str(script)]


@pytest.fixture
def agent_dir(tmp_path: Path) -> Path:
    path = tmp_path / "agent"
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


@pytest.fixture
def keep_signals() -> Iterator[None]:
    """Restore the signal handlers an in-process keeper run replaced."""
    signums = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    previous = {signum: signal.getsignal(signum) for signum in signums}
    yield
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _wait_for(predicate: Callable[[], object], timeout: float = 20.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _stream(agent_dir: Path) -> bytes:
    """Return the kept stdout bytes, segment by segment.

    A rotation can delete a listed segment before it is read; then list again, as the
    module docstring tells a reader to.
    """
    for _ in range(50):
        try:
            return b"".join(path.read_bytes() for _, path in stream_keeper.log_segments(agent_dir))
        except FileNotFoundError:
            continue
    raise AssertionError("the segments kept changing while they were read")


def _send(agent_dir: Path, *lines: str) -> None:
    """Write lines to the agent's stdin through a writer that is then closed."""
    fd = os.open(agent_dir / stream_keeper.STDIN_NAME, os.O_WRONLY)
    try:
        os.write(fd, "".join(f"{line}\n" for line in lines).encode())
    finally:
        os.close(fd)


def _run_in_process(
    agent_dir: Path,
    argv: list[str],
    drive: Callable[[], None],
    *,
    cwd: str | None = None,
    max_log_bytes: int = _CAP,
) -> int:
    """Run the keeper on this thread while ``drive`` talks to it from another.

    The keeper must run on the main thread (it sets a signal handler). ``drive`` runs once
    the agent is running; if it fails, the agent is killed so the keeper returns, and the
    failure is raised here.
    """
    errors: list[BaseException] = []

    def _driver() -> None:
        try:
            _wait_for(lambda: stream_keeper.read_sidecar(agent_dir).get("state") == "running")
            drive()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the test thread
            errors.append(exc)
            pid = stream_keeper.read_sidecar(agent_dir).get("agent_pid")
            if isinstance(pid, int):
                os.kill(pid, signal.SIGKILL)

    thread = threading.Thread(target=_driver, daemon=True)
    thread.start()
    rc = stream_keeper.run_keeper(agent_dir, argv, cwd=cwd, max_log_bytes=max_log_bytes)
    thread.join(30)
    if errors:
        raise errors[0]
    return rc


# ----- the stdout segments ---------------------------------------------------------------


def test_segments_start_at_a_line_end_and_only_the_newest_two_are_kept(agent_dir):
    log = stream_keeper._SegmentLog(agent_dir, limit=10)
    lines = [f"line-{i:03d}\n".encode() for i in range(8)]  # 9 bytes each
    stream = b"".join(lines)
    log.append(stream[:13])  # chunk ends inside a line
    log.append(stream[13:])
    log.close()

    segments = stream_keeper.log_segments(agent_dir)
    assert len(segments) == stream_keeper.KEPT_SEGMENTS
    # Each segment starts on a line, and the kept bytes are one run with no hole.
    for base, path in segments:
        assert stream[base : base + 5] == b"line-"
        assert path.name == stream_keeper.segment_name(base)
    offset = segments[0][0]
    for base, path in segments:
        assert base == offset
        offset += path.stat().st_size
    assert offset == log.end_offset == len(stream)
    assert _stream(agent_dir) == stream[segments[0][0] :]
    assert stream_keeper.oldest_offset(agent_dir) == segments[0][0] > 0
    # A segment past the limit ends at its first line end: 9 + 9 = 18 bytes each.
    assert [base for base, _ in segments] == [36, 54]


def test_a_line_longer_than_twice_the_limit_is_split(agent_dir):
    log = stream_keeper._SegmentLog(agent_dir, limit=10)
    log.append(b"y" * 45)
    log.close()
    segments = stream_keeper.log_segments(agent_dir)
    assert [base for base, _ in segments] == [20, 40]
    assert _stream(agent_dir) == b"y" * 25


def test_oldest_offset_is_none_without_a_segment(agent_dir):
    assert stream_keeper.oldest_offset(agent_dir) is None
    (agent_dir / "stdout.12.log").write_bytes(b"not 20 digits")  # not a segment name
    assert stream_keeper.log_segments(agent_dir) == []


def test_segment_files_are_private(agent_dir):
    old = os.umask(0)
    try:
        log = stream_keeper._SegmentLog(agent_dir, limit=4)
        log.append(b"aaaa\nbbbb\n")
        log.close()
    finally:
        os.umask(old)
    for _, path in stream_keeper.log_segments(agent_dir):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_segment_that_cannot_be_made_lets_the_current_one_grow(agent_dir, monkeypatch, capsys):
    log = stream_keeper._SegmentLog(agent_dir, limit=4)
    real_create = stream_keeper._create_file

    def refuse(path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(stream_keeper, "_create_file", refuse)
    log.append(b"aaaa\nbbbb\n" * 3)
    assert capsys.readouterr().err.count("could not start a new stdout segment") == 1
    assert _stream(agent_dir) == b"aaaa\nbbbb\n" * 3  # nothing lost, still in order

    monkeypatch.setattr(stream_keeper, "_create_file", real_create)
    log.append(b"cc\n")
    log.close()
    assert stream_keeper.oldest_offset(agent_dir) == 0
    assert [base for base, _ in stream_keeper.log_segments(agent_dir)] == [0, 30]


def test_an_old_segment_that_cannot_be_deleted_stays_in_the_run(agent_dir, monkeypatch, capsys):
    log = stream_keeper._SegmentLog(agent_dir, limit=4)
    monkeypatch.setattr(stream_keeper.os, "unlink", _raise(PermissionError(13, "denied")))
    log.append(b"aaaa\n" * 4)
    log.close()
    assert "could not delete an old stdout segment" in capsys.readouterr().err
    assert stream_keeper.oldest_offset(agent_dir) == 0
    assert _stream(agent_dir) == b"aaaa\n" * 4


def _assert_one_run(agent_dir: Path) -> None:
    """The kept segments are contiguous: each starts where the one before it ends."""
    segments = stream_keeper.log_segments(agent_dir)
    for (base, path), (next_base, _) in zip(segments, segments[1:], strict=False):
        assert base + path.stat().st_size == next_base


def test_a_delete_that_fails_once_never_leaves_a_hole(agent_dir, monkeypatch, capsys):
    real_unlink = os.unlink
    calls = {"n": 0}

    def fail_once(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "denied")
        real_unlink(path)

    monkeypatch.setattr(stream_keeper.os, "unlink", fail_once)
    log = stream_keeper._SegmentLog(agent_dir, limit=4)
    log.append(b"aaaa\n" * 3)  # segments 0, 5, 10: deleting 0 fails
    assert [base for base, _ in stream_keeper.log_segments(agent_dir)] == [0, 5, 10]
    _assert_one_run(agent_dir)
    log.append(b"aaaa\n")  # segment 15: now 0 and then 5 go, oldest first
    log.close()
    assert [base for base, _ in stream_keeper.log_segments(agent_dir)] == [10, 15]
    _assert_one_run(agent_dir)
    assert capsys.readouterr().err.count("could not delete") == 1


def test_a_partial_write_still_counts_in_the_end_offset(agent_dir, monkeypatch):
    monkeypatch.setattr(stream_keeper, "_WRITE_RETRY_INTERVAL", 0)
    monkeypatch.setattr(stream_keeper, "_WRITE_RETRY_LIMIT", 0)
    log = stream_keeper._SegmentLog(agent_dir, limit=100)
    real_write = os.write
    calls = {"n": 0}

    def short_then_fail(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_write(fd, bytes(data[:3]))
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(stream_keeper.os, "write", short_then_fail)
    with pytest.raises(OSError):
        log.append(b"abcdefgh\n")
    monkeypatch.undo()
    log.close()
    assert log.end_offset == len(_stream(agent_dir)) == 3


def test_a_segment_that_cannot_be_closed_is_reported(agent_dir, monkeypatch, capsys):
    log = stream_keeper._SegmentLog(agent_dir, limit=4)
    log.append(b"aaaa\n")
    real_close = os.close

    def close_with_error(fd):
        real_close(fd)  # a close that reports an error still releases the fd
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(stream_keeper.os, "close", close_with_error)
    log.append(b"bbbb\n")  # the rotation closes segment 0
    monkeypatch.undo()
    log.close()
    assert "could not close a stdout segment" in capsys.readouterr().err
    assert [base for base, _ in stream_keeper.log_segments(agent_dir)] == [0, 5]


def test_read_rest_takes_what_the_pipe_holds_without_waiting(agent_dir):
    log = stream_keeper._SegmentLog(agent_dir, limit=1024)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"left over\n")
        stream_keeper._read_rest(read_fd, log)  # the write end is still open: no wait
        os.write(write_fd, b"more\n")
        os.close(write_fd)
        stream_keeper._read_rest(read_fd, log)  # end of file
    finally:
        os.close(read_fd)
        log.close()
    assert _stream(agent_dir) == b"left over\nmore\n"


def test_an_old_segment_already_gone_is_not_a_fault(agent_dir, capsys):
    log = stream_keeper._SegmentLog(agent_dir, limit=4)
    (agent_dir / stream_keeper.segment_name(0)).unlink()
    log.append(b"aaaa\n" * 4)
    log.close()
    assert capsys.readouterr().err == ""


def _raise(exc: BaseException) -> Callable[..., None]:
    def _fail(*_args, **_kwargs):
        raise exc

    return _fail


def test_a_failed_write_is_retried_from_the_first_unwritten_byte(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(stream_keeper, "_WRITE_RETRY_INTERVAL", 0)
    real_write = os.write
    calls = {"n": 0}

    def flaky(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_write(fd, bytes(data[:3]))  # a short write
        if calls["n"] in (2, 3):  # two failures in a row, inside the retry limit
            raise OSError(28, "No space left on device")
        return real_write(fd, data)

    path = tmp_path / "out"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    monkeypatch.setattr(stream_keeper.os, "write", flaky)
    counted: list[int] = []
    stream_keeper._write_all(fd, b"abcdefgh", on_written=counted.append)
    monkeypatch.undo()
    os.close(fd)
    assert path.read_bytes() == b"abcdefgh"
    assert counted == [3, 5]
    assert capsys.readouterr().err.count("retrying") == 1


def test_a_write_that_keeps_failing_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_keeper, "_WRITE_RETRY_INTERVAL", 0)
    monkeypatch.setattr(stream_keeper, "_WRITE_RETRY_LIMIT", 0)
    monkeypatch.setattr(stream_keeper.os, "write", _raise(OSError(28, "No space")))
    with pytest.raises(OSError, match="No space"):
        stream_keeper._write_all(99, b"x", on_written=lambda _n: None)


def test_segment_size_is_half_the_log_cap():
    assert stream_keeper.segment_bytes(_CAP) == _CAP // 2
    assert stream_keeper.segment_bytes(64) == 32
    assert stream_keeper.segment_bytes(1) == 1  # never 0, which would rotate on every byte


# ----- validate before spawning ----------------------------------------------------------


def test_check_argv_wants_an_absolute_executable(tmp_path):
    plain = tmp_path / "plain"
    plain.write_text("")
    plain.chmod(0o600)
    assert stream_keeper.check_argv([]) == "no agent argv was given"
    assert "absolute" in stream_keeper.check_argv(["claude", "-p"])
    assert "executable" in stream_keeper.check_argv([str(tmp_path / "missing")])
    assert "executable" in stream_keeper.check_argv([str(plain)])
    assert "executable" in stream_keeper.check_argv([str(tmp_path)])  # a directory
    assert stream_keeper.check_argv([sys.executable, "-c", "pass"]) is None


def test_check_agent_dir_refuses_anything_but_a_private_directory(tmp_path, monkeypatch):
    assert "cannot be read" in stream_keeper._check_agent_dir(tmp_path / "missing")
    a_file = tmp_path / "f"
    a_file.write_text("")
    assert "not a directory" in stream_keeper._check_agent_dir(a_file)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o750)
    assert "open to other users" in stream_keeper._check_agent_dir(open_dir)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    link = tmp_path / "link"
    link.symlink_to(private)
    assert "not a directory" in stream_keeper._check_agent_dir(link)
    assert stream_keeper._check_agent_dir(private) is None
    other_uid = os.geteuid() + 1
    monkeypatch.setattr(stream_keeper.os, "geteuid", lambda: other_uid)
    assert "another user" in stream_keeper._check_agent_dir(private)


def test_keeper_refuses_a_shared_directory_before_writing_anything(tmp_path, agent_argv, capsys):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    assert stream_keeper.run_keeper(shared, agent_argv, cwd=None, max_log_bytes=_CAP) == 2
    assert "open to other users" in capsys.readouterr().err
    assert list(shared.iterdir()) == []


def test_keeper_records_a_refused_argv_in_the_sidecar(agent_dir):
    assert stream_keeper.run_keeper(agent_dir, ["claude", "-p"], cwd=None, max_log_bytes=_CAP) == 2
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert "absolute" in info["error"]
    assert info["agent_pid"] is None
    assert info["keeper_pid"] == os.getpid()
    assert not (agent_dir / stream_keeper.STDIN_NAME).exists()


def test_keeper_stops_when_the_sidecar_cannot_be_written(agent_dir, agent_argv, capsys):
    (agent_dir / stream_keeper.SIDECAR_NAME).mkdir()  # os.replace cannot put a file there
    assert stream_keeper.run_keeper(agent_dir, agent_argv, cwd=None, max_log_bytes=_CAP) == 70
    assert "could not write the sidecar" in capsys.readouterr().err


def test_a_failed_spawn_is_recorded_and_cleaned_up(agent_dir, agent_argv, tmp_path):
    rc = stream_keeper.run_keeper(
        agent_dir, agent_argv, cwd=str(tmp_path / "missing-cwd"), max_log_bytes=_CAP
    )
    assert rc == 71
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert info["error"].startswith("could not start the agent:")
    assert not (agent_dir / stream_keeper.STDIN_NAME).exists()


def test_a_stdin_fifo_that_cannot_be_made_is_recorded(agent_dir, agent_argv):
    (agent_dir / stream_keeper.STDIN_NAME).write_text("")  # mkfifo: file exists
    assert stream_keeper.run_keeper(agent_dir, agent_argv, cwd=None, max_log_bytes=_CAP) == 71
    assert "could not start the agent" in stream_keeper.read_sidecar(agent_dir)["error"]


def test_a_fifo_whose_write_end_cannot_open_closes_its_read_end(tmp_path, monkeypatch):
    real_open = os.open
    opened: list[int] = []

    def open_then_fail(path, flags, *args):
        if flags & os.O_WRONLY:
            raise OSError(6, "No such device or address")
        fd = real_open(path, flags, *args)
        opened.append(fd)
        return fd

    monkeypatch.setattr(stream_keeper.os, "open", open_then_fail)
    with pytest.raises(OSError, match="No such device"):
        stream_keeper._open_stdin_fifo(tmp_path / "stdin")
    monkeypatch.undo()
    with pytest.raises(OSError):
        os.fstat(opened[0])  # closed
    assert not (tmp_path / "stdin").exists()  # no FIFO left for a writer to wait on


def test_a_fifo_that_cannot_be_opened_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_keeper.os, "chmod", _raise(OSError(1, "not permitted")))
    with pytest.raises(OSError, match="not permitted"):
        stream_keeper._open_stdin_fifo(tmp_path / "stdin")
    assert not (tmp_path / "stdin").exists()


# ----- a full in-process run --------------------------------------------------------------


@pytest.mark.usefixtures("keep_signals")
def test_keeper_runs_the_agent_and_records_its_exit(agent_dir, agent_argv, tmp_path, monkeypatch):
    seen: dict[str, object] = {}

    def drive() -> None:
        info = stream_keeper.read_sidecar(agent_dir)
        pid = info["agent_pid"]
        seen["agent_session"] = os.getsid(pid) == pid  # the agent leads its own session
        fifo = agent_dir / stream_keeper.STDIN_NAME
        seen["fifo"] = stat.S_ISFIFO(fifo.stat().st_mode) and stat.S_IMODE(fifo.stat().st_mode)
        _send(agent_dir, "hello", "err a warning")
        _wait_for(lambda: b'"hello"' in _stream(agent_dir))
        # The first writer closed. The keeper's spare write end keeps the agent from
        # reading end of file, so a second writer still reaches it.
        _send(agent_dir, "again", "env CLAUSTER_SESSION_SECRET", "cwd")
        _wait_for(lambda: b'"cwd"' in _stream(agent_dir))
        _send(agent_dir, "exit 3")

    monkeypatch.setenv("CLAUSTER_SESSION_SECRET", "not-for-the-agent")
    rc = _run_in_process(agent_dir, agent_argv, drive, cwd=str(tmp_path))
    assert rc == 3
    assert seen == {"agent_session": True, "fifo": 0o600}
    stream = _stream(agent_dir)
    cwd_line = json.dumps({"cwd": str(tmp_path)}).encode()
    assert stream == (b'{"echo": "hello"}\n{"echo": "again"}\n{"env": null}\n' + cwd_line + b"\n")
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "exited"
    assert info["exit_code"] == 3
    assert info["end_offset"] == len(stream)
    assert info["error"] is None
    assert isinstance(info["agent_pid"], int)
    assert info["keeper_pid"] == os.getpid()
    if sys.platform == "linux":
        assert isinstance(info["agent_start_ticks"], int)
        assert info["boot_id"] == procutil.proc_boot_id()
    assert isinstance(info["agent_proc_start"], float)
    # The FIFO is gone, so a late writer fails instead of blocking for ever.
    assert not (agent_dir / stream_keeper.STDIN_NAME).exists()
    stderr = (agent_dir / stream_keeper.STDERR_NAME).read_bytes()
    assert stderr == bridge_launch.CAPTURE_HEADER + b"a warning\n"
    for path in agent_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


@pytest.mark.usefixtures("keep_signals")
def test_keeper_caps_stderr_and_rotates_stdout(agent_dir, agent_argv, monkeypatch):
    # A cap below the default: the segments rotate at half of it, and stderr is cut at it.
    monkeypatch.setattr(bridge_launch, "STDERR_LOG_KEEP_HEAD_BYTES", 512)
    monkeypatch.setattr(stream_keeper, "_STDERR_TRIM_INTERVAL", 0)
    stderr_path = agent_dir / stream_keeper.STDERR_NAME

    def drive() -> None:
        _send(agent_dir, *[f"big {1000 + i}" for i in range(8)])
        _send(agent_dir, *["err " + "e" * 500 for _ in range(20)], "sync")
        # The agent handles lines in order, so all of stderr is written once "sync" is out.
        _wait_for(lambda: b'"sync"' in _stream(agent_dir))
        _wait_for(lambda: b"[clauster] This log reached its" in stderr_path.read_bytes())
        # Output written after the latest cut stays until the file passes the cap again, so
        # wait for the trim that follows the last write (TASK-640).
        _wait_for(lambda: stderr_path.stat().st_size <= 4096)
        _send(agent_dir, "exit 0")

    assert _run_in_process(agent_dir, agent_argv, drive, max_log_bytes=4096) == 0
    total = sum(1000 + i + 1 for i in range(8)) + len(b'{"echo": "sync"}\n')
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["end_offset"] == total
    oldest = stream_keeper.oldest_offset(agent_dir)
    assert oldest is not None and oldest > 0  # bytes were deleted: a reader reports a gap
    assert len(_stream(agent_dir)) == total - oldest
    segments = stream_keeper.log_segments(agent_dir)
    assert len(segments) == stream_keeper.KEPT_SEGMENTS
    # The older kept segment ended at the first line end at or past 2048 bytes, half the cap.
    older = segments[0][1].stat().st_size
    assert stream_keeper.segment_bytes(4096) <= older < stream_keeper.segment_bytes(4096) + 1008
    # Cut back within the cap: far below the 20 x 505 bytes that were written.
    stderr = stderr_path.read_bytes()
    assert len(stderr) <= 4096
    assert stderr.count(b"[clauster] This log reached its") == 1  # the notes do not stack


@pytest.mark.usefixtures("keep_signals")
def test_a_stderr_trim_fault_is_reported_once(agent_dir, agent_argv, monkeypatch, capsys):
    monkeypatch.setattr(stream_keeper, "_STDERR_TRIM_INTERVAL", 0)
    monkeypatch.setattr(bridge_launch, "trim_capture_log", _raise(OSError(5, "I/O error")))

    def drive() -> None:
        time.sleep(1.3)  # two idle polls, so the trim runs more than once
        _send(agent_dir, "exit 0")

    assert _run_in_process(agent_dir, agent_argv, drive) == 0
    assert capsys.readouterr().err.count("could not cap stderr.log") == 1


@pytest.mark.usefixtures("keep_signals")
def test_keeper_refreshes_the_frozen_bundle(agent_dir, agent_argv, monkeypatch, tmp_path):
    bundle = tmp_path / "_MEI1"
    bundle.mkdir()
    refreshed = threading.Event()
    monkeypatch.setattr(frozen_bundle, "unpack_dir", lambda: bundle)
    monkeypatch.setattr(frozen_bundle, "REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(frozen_bundle.BundleGuard, "refresh", lambda self: refreshed.set() or 0)

    def drive() -> None:
        _wait_for(refreshed.is_set)
        _send(agent_dir, "exit 0")

    assert _run_in_process(agent_dir, agent_argv, drive) == 0


@pytest.mark.usefixtures("keep_signals")
def test_keeper_exits_after_the_agent_although_a_child_holds_stdout(
    agent_dir, agent_argv, monkeypatch, tmp_path
):
    monkeypatch.setattr(stream_keeper, "_EXIT_DRAIN_GRACE", 0.3)
    child_pid_file = tmp_path / "child.pid"

    def drive() -> None:
        _send(agent_dir, f"child {child_pid_file}", "exit 4")

    try:
        started = time.monotonic()
        assert _run_in_process(agent_dir, agent_argv, drive) == 4
        assert time.monotonic() - started < 15
        assert stream_keeper.read_sidecar(agent_dir)["exit_code"] == 4
    finally:
        if child_pid_file.exists():
            os.kill(int(child_pid_file.read_text()), signal.SIGKILL)


@pytest.mark.usefixtures("keep_signals")
def test_an_output_log_fault_stops_the_agent_and_is_recorded(
    agent_dir, agent_argv, monkeypatch, capsys
):
    monkeypatch.setattr(
        stream_keeper._SegmentLog, "append", _raise(OSError(28, "No space left on device"))
    )

    def drive() -> None:
        _send(agent_dir, "hello")

    rc = _run_in_process(agent_dir, agent_argv, drive)
    assert rc == -signal.SIGKILL
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert info["exit_code"] == -signal.SIGKILL
    assert "could not keep the agent's output" in info["error"]
    assert "No space left" in capsys.readouterr().err


def test_stop_agent_falls_back_to_the_pid_when_the_group_is_gone(monkeypatch):
    killed: list[str] = []

    class _Proc:
        pid = 2_147_483_646
        returncode: int | None = None

        def kill(self) -> None:
            killed.append("kill")

    monkeypatch.setattr(stream_keeper.os, "killpg", _raise(ProcessLookupError()))
    proc = _Proc()
    stream_keeper._stop_agent(proc)  # type: ignore[arg-type]
    assert killed == ["kill"]
    # A reaped agent's pid can name another process: it is never signalled.
    monkeypatch.setattr(stream_keeper.os, "killpg", _raise(AssertionError("signalled")))
    proc.returncode = 0
    stream_keeper._stop_agent(proc)  # type: ignore[arg-type]
    assert killed == ["kill"]


def test_the_signal_forwarder_keeps_an_early_signal_and_spares_a_reaped_agent(monkeypatch):
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(stream_keeper.os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    forward = stream_keeper._SignalForwarder()
    forward(signal.SIGINT, None)  # before there is an agent: kept
    assert sent == []
    proc = types.SimpleNamespace(pid=4321, returncode=None)
    forward.attach(proc)  # type: ignore[arg-type]
    forward(signal.SIGTERM, None)
    proc.returncode = -15
    forward(signal.SIGTERM, None)
    assert sent == [(4321, signal.SIGINT), (4321, signal.SIGTERM)]


@pytest.mark.usefixtures("keep_signals")
def test_a_sigterm_before_the_agent_starts_is_passed_on(agent_dir, agent_argv, monkeypatch):
    real_popen = subprocess.Popen

    def signal_then_spawn(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)  # lands while the keeper sets the agent up
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(stream_keeper.subprocess, "Popen", signal_then_spawn)
    assert (
        stream_keeper.run_keeper(agent_dir, agent_argv, cwd=None, max_log_bytes=_CAP)
        == -signal.SIGTERM
    )
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "exited"
    assert info["exit_code"] == -signal.SIGTERM


def test_read_rest_stops_after_its_read_limit(agent_dir, monkeypatch):
    monkeypatch.setattr(stream_keeper, "_FINAL_READS", 1)
    monkeypatch.setattr(stream_keeper, "_READ_CHUNK", 4)
    log = stream_keeper._SegmentLog(agent_dir, limit=1024)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"abcdefgh")
        stream_keeper._read_rest(read_fd, log)
    finally:
        os.close(read_fd)
        os.close(write_fd)
        log.close()
    assert _stream(agent_dir) == b"abcd"


@pytest.mark.usefixtures("keep_signals")
def test_sigterm_to_the_keeper_stops_the_agent_and_records_its_exit(agent_dir, agent_argv):
    def drive() -> None:
        os.kill(os.getpid(), signal.SIGTERM)  # the keeper runs on this test's main thread

    rc = _run_in_process(agent_dir, agent_argv, drive)
    assert rc == -signal.SIGTERM
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "exited"
    assert info["exit_code"] == -signal.SIGTERM
    assert not (agent_dir / stream_keeper.STDIN_NAME).exists()


@pytest.mark.usefixtures("keep_signals")
def test_an_unexpected_error_is_recorded_and_raised(agent_dir, agent_argv, monkeypatch):
    monkeypatch.setattr(stream_keeper, "_drain", _raise(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        stream_keeper.run_keeper(agent_dir, agent_argv, cwd=None, max_log_bytes=_CAP)
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert "unexpected RuntimeError" in info["error"]
    assert info["exit_code"] == -signal.SIGKILL
    assert not (agent_dir / stream_keeper.STDIN_NAME).exists()


@pytest.mark.usefixtures("keep_signals")
def test_an_agent_that_cannot_be_recorded_is_stopped(agent_dir, agent_argv, monkeypatch):
    real_write = stream_keeper._write_sidecar

    def refuse_running(path, data):
        if data["state"] == "running":
            return False
        return real_write(path, data)

    monkeypatch.setattr(stream_keeper, "_write_sidecar", refuse_running)
    assert stream_keeper.run_keeper(agent_dir, agent_argv, cwd=None, max_log_bytes=_CAP) == 70
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert info["error"] == "could not record the agent in the sidecar"
    assert info["exit_code"] == -signal.SIGKILL


@pytest.mark.usefixtures("keep_signals")
def test_a_log_that_cannot_be_closed_is_recorded(agent_dir, agent_argv, monkeypatch):
    real_close = stream_keeper._SegmentLog.close

    def close_then_fail(self):
        real_close(self)
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(stream_keeper._SegmentLog, "close", close_then_fail)

    def drive() -> None:
        _send(agent_dir, "exit 0")

    assert _run_in_process(agent_dir, agent_argv, drive) == 0
    info = stream_keeper.read_sidecar(agent_dir)
    assert info["state"] == "error"
    assert "could not close the agent's output log" in info["error"]


@pytest.mark.usefixtures("keep_signals")
def test_stderr_is_still_capped_after_the_agent_closes_stdout(agent_dir, agent_argv, monkeypatch):
    monkeypatch.setattr(bridge_launch, "STDERR_LOG_KEEP_HEAD_BYTES", 512)
    monkeypatch.setattr(stream_keeper, "_STDERR_TRIM_INTERVAL", 0)
    stderr_path = agent_dir / stream_keeper.STDERR_NAME

    def drive() -> None:
        _send(agent_dir, "before", "closeout")
        _wait_for(lambda: b'"before"' in _stream(agent_dir))
        _send(agent_dir, *["err " + "e" * 500 for _ in range(20)])
        _wait_for(lambda: b"[clauster] This log reached its" in stderr_path.read_bytes())
        _send(agent_dir, "exit 2")

    assert _run_in_process(agent_dir, agent_argv, drive, max_log_bytes=4096) == 2
    assert stream_keeper.read_sidecar(agent_dir)["end_offset"] == len(b'{"echo": "before"}\n')


# ----- launch, the entry point and Windows ------------------------------------------------


def test_keeper_command_source_and_frozen_forms(monkeypatch, tmp_path):
    argv = ["/usr/bin/claude", "-p"]
    cmd = stream_keeper.keeper_command(tmp_path / "a", argv, cwd=tmp_path, max_log_bytes=4096)
    assert cmd[:4] == [sys.executable, "-P", "-m", "clauster.stream_keeper"]
    assert cmd[4:] == [
        "--dir",
        str(tmp_path / "a"),
        "--cwd",
        str(tmp_path),
        "--max-log-bytes",
        "4096",
        "--",
        *argv,
    ]
    assert procutil.is_stream_keeper_cmdline(cmd)
    assert not procutil.is_keeper_cmdline(cmd)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/clauster/clauster")
    frozen = stream_keeper.keeper_command(tmp_path / "a", argv, cwd=tmp_path, max_log_bytes=1)
    assert frozen[:2] == ["/opt/clauster/clauster", procutil.STREAM_KEEPER_SUBCOMMAND]
    assert procutil.is_stream_keeper_cmdline(frozen)
    assert not procutil.is_keeper_cmdline(frozen)


def test_launch_refuses_before_it_makes_anything(tmp_path, monkeypatch):
    target = tmp_path / "agent"
    with pytest.raises(stream_keeper.StreamKeeperError, match="absolute"):
        stream_keeper.launch(
            target, ["claude"], cwd=tmp_path, env_overlay=None, max_log_bytes=_CAP
        )
    assert not target.exists()
    existing = tmp_path / "existing"
    existing.mkdir()
    for bad_cap in (0, -1, True, 1.5):
        with pytest.raises(stream_keeper.StreamKeeperError, match="size cap"):
            stream_keeper.launch(
                target, [sys.executable], cwd=tmp_path, env_overlay=None, max_log_bytes=bad_cap
            )
    assert not target.exists()
    with pytest.raises(FileExistsError):
        stream_keeper.launch(
            existing, [sys.executable], cwd=tmp_path, env_overlay=None, max_log_bytes=_CAP
        )
    monkeypatch.setattr(sys, "platform", "win32")
    assert stream_keeper.is_supported() is False
    with pytest.raises(stream_keeper.StreamKeeperError, match="Windows keeps claustrum"):
        stream_keeper.launch(
            target, [sys.executable], cwd=tmp_path, env_overlay=None, max_log_bytes=_CAP
        )
    assert not target.exists()


def test_keeper_on_windows_refuses_to_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    assert stream_keeper.run_keeper(tmp_path, [sys.executable], cwd=None, max_log_bytes=_CAP) == 2
    assert "Windows keeps the claustrum daemon" in capsys.readouterr().err


def test_main_parses_the_argv_after_the_separator(monkeypatch, tmp_path):
    seen: dict[str, object] = {}

    def fake_run(agent_dir, argv, *, cwd, max_log_bytes):
        seen.update(agent_dir=agent_dir, argv=argv, cwd=cwd, max_log_bytes=max_log_bytes)
        return 5

    monkeypatch.setattr(stream_keeper, "run_keeper", fake_run)
    base = ["--dir", str(tmp_path), "--max-log-bytes", "4096"]
    rc = stream_keeper.main([*base, "--cwd", "/w", "--", "/bin/claude", "-p"])
    assert rc == 5
    assert seen == {
        "agent_dir": tmp_path,
        "argv": ["/bin/claude", "-p"],
        "cwd": "/w",
        "max_log_bytes": 4096,
    }
    with pytest.raises(SystemExit):
        stream_keeper.main([*base, "--"])
    with pytest.raises(SystemExit):
        stream_keeper.main([])  # --dir is required
    assert stream_keeper.main([*base, "/bin/claude"]) == 5  # no separator
    assert seen["argv"] == ["/bin/claude"]


@pytest.mark.parametrize("cap", [None, "0", "-5", "1.5", "lots"])
def test_main_refuses_a_missing_or_bad_log_cap(monkeypatch, tmp_path, capsys, cap):
    monkeypatch.setattr(stream_keeper, "run_keeper", _raise(AssertionError("must not run")))
    args = ["--dir", str(tmp_path)]
    if cap is not None:
        args += ["--max-log-bytes", cap]
    with pytest.raises(SystemExit) as exc:
        stream_keeper.main([*args, "--", "/bin/claude"])
    assert exc.value.code == 2
    assert "--max-log-bytes" in capsys.readouterr().err


def test_a_new_file_is_closed_when_its_mode_cannot_be_set(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_keeper.os, "fchmod", _raise(OSError(1, "Operation not permitted")))
    before = len(os.listdir("/proc/self/fd")) if sys.platform == "linux" else None
    with pytest.raises(OSError, match="not permitted"):
        stream_keeper._create_file(tmp_path / "f")
    if before is not None:
        assert len(os.listdir("/proc/self/fd")) == before
    assert not (tmp_path / "f").exists()  # an empty segment left behind would read as a hole


def test_launch_makes_a_relative_cwd_absolute(tmp_path, agent_argv, monkeypatch):
    (tmp_path / "project").mkdir()
    monkeypatch.chdir(tmp_path)
    agent_dir = tmp_path / "agent"
    proc = stream_keeper.launch(
        agent_dir, agent_argv, cwd=Path("project"), env_overlay=None, max_log_bytes=_CAP
    )
    try:
        _wait_for(lambda: stream_keeper.read_sidecar(agent_dir).get("state") == "running")
        _send(agent_dir, "cwd", "exit 0")
        assert proc.wait(20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert json.dumps({"cwd": str(tmp_path / "project")}).encode() in _stream(agent_dir)


def test_launch_makes_a_private_directory_and_starts_the_keeper(tmp_path, agent_argv):
    agent_dir = tmp_path / "agent"
    proc = stream_keeper.launch(
        agent_dir, agent_argv, cwd=tmp_path, env_overlay=None, max_log_bytes=_CAP
    )
    try:
        assert stat.S_IMODE(agent_dir.stat().st_mode) == 0o700
        _wait_for(lambda: stream_keeper.read_sidecar(agent_dir).get("state") == "running")
        assert stream_keeper.read_sidecar(agent_dir)["keeper_pid"] == proc.pid
        _send(agent_dir, "exit 6")
        assert proc.wait(20) == 6
        assert stream_keeper.read_sidecar(agent_dir)["exit_code"] == 6
        assert (agent_dir / stream_keeper.KEEPER_LOG_NAME).read_bytes() == b""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_module_in_the_project_directory_never_runs_in_the_keeper(tmp_path, agent_argv):
    # `python -m` puts the working directory first on sys.path, so the keeper must not run
    # in the project: a project `json.py` would run as the Clauster user.
    project = tmp_path / "project"
    project.mkdir()
    marker = tmp_path / "HIJACKED"
    (project / "json.py").write_text(
        f"open({str(marker)!r}, 'w').close()\nraise SystemExit(99)\n", encoding="utf-8"
    )
    agent_dir = tmp_path / "agent"
    proc = stream_keeper.launch(
        agent_dir, agent_argv, cwd=project, env_overlay=None, max_log_bytes=_CAP
    )
    try:
        _wait_for(lambda: stream_keeper.read_sidecar(agent_dir).get("state") == "running")
        _send(agent_dir, "cwd", "exit 0")
        assert proc.wait(20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert not marker.exists()
    assert json.dumps({"cwd": str(project)}).encode() in _stream(agent_dir)


# ----- AC 4: the keeper and its agent outlive the process that started them ---------------

_STARTER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from clauster import stream_keeper
    proc = stream_keeper.launch(
        Path(sys.argv[1]),
        sys.argv[3:],
        cwd=Path(sys.argv[2]),
        env_overlay={"FROM_OVERLAY": "1"},
        max_log_bytes=1024 * 1024,
    )
    print(proc.pid, flush=True)
    time.sleep(120)
    """
)


def test_keeper_and_agent_survive_a_killed_starter(tmp_path, agent_argv):
    """SIGKILL the whole process group that launched the keeper; the agent keeps working."""
    agent_dir = tmp_path / "agent"
    starter_script = tmp_path / "starter.py"
    starter_script.write_text(_STARTER, encoding="utf-8")
    starter = subprocess.Popen(
        [sys.executable, str(starter_script), str(agent_dir), str(tmp_path), *agent_argv],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    keeper_pid = agent_pid = None
    try:
        assert starter.stdout is not None
        launched_pid = int(starter.stdout.readline())
        info = _wait_for(
            lambda: (i := stream_keeper.read_sidecar(agent_dir)).get("state") == "running" and i
        )
        assert isinstance(info, dict)
        keeper_pid, agent_pid = info["keeper_pid"], info["agent_pid"]
        assert keeper_pid == launched_pid  # source form: the Popen is the keeper itself
        assert stat.S_IMODE(agent_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((agent_dir / stream_keeper.KEEPER_LOG_NAME).stat().st_mode) == 0o600

        os.killpg(starter.pid, signal.SIGKILL)  # the starter's whole group, as a crash would
        starter.wait(10)

        keeper = psutil.Process(keeper_pid)
        assert keeper.status() != psutil.STATUS_ZOMBIE
        assert procutil.is_stream_keeper_cmdline(keeper.cmdline())
        assert os.getsid(keeper_pid) == keeper_pid  # its own session, not the starter's
        os.kill(keeper_pid, signal.SIGHUP)  # a hangup does not stop the keeper
        assert psutil.pid_exists(agent_pid)
        if sys.platform == "linux":  # another process's environment: /proc on Linux
            assert psutil.Process(agent_pid).environ().get("FROM_OVERLAY") == "1"
        _send(agent_dir, "still here")
        _wait_for(lambda: b'"still here"' in _stream(agent_dir))
        _send(agent_dir, "exit 5")
        final = _wait_for(
            lambda: (i := stream_keeper.read_sidecar(agent_dir)).get("state") == "exited" and i
        )
        assert isinstance(final, dict)
        assert final["exit_code"] == 5
        _wait_for(lambda: not _alive(keeper_pid))
    finally:
        _kill_quietly(starter.pid, group=True)
        for pid in (keeper_pid, agent_pid):
            if pid is not None and _alive(pid):
                _kill_quietly(pid, group=False)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _kill_quietly(pid: int, *, group: bool) -> None:
    try:
        (os.killpg if group else os.kill)(pid, signal.SIGKILL)
    except OSError:
        pass
