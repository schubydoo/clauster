"""Stream keeper transport: drive a hosted agent through its keeper's files (TASK-611.3).

:class:`KeeperTransport` implements :class:`~clauster.hosted_transport.HostedTransport`
over the agent directories that :mod:`clauster.stream_keeper` keeps, one per process id,
under one root directory. It needs no socket and no daemon. Everything it reads is a file
that the keeper writes, and everything it sends is a FIFO write or a signal:

* **spawn** starts a detached keeper (:func:`clauster.stream_keeper.launch`) and waits until
  ``keeper.json`` names the agent. The keeper pid in that file must be the process that
  ``launch`` returned, or, in the frozen one-file build, a child of it: there ``Popen.pid``
  is the bootloader, not the keeper.
* **the stream** tails the stdout segments from a byte offset. The cursor is the byte offset
  after the last byte read (see :mod:`clauster.hosted_transport`), and a line's ``seq`` is the
  cursor value of its newline. ``stderr.log`` is tailed too, without its capture header, and
  is not part of the cursor: a reattach does not replay it.
* **stdin** writes to the ``stdin`` FIFO with ``O_NONBLOCK``, one write after the other per
  agent, as the keeper's module docstring requires.
* **kill** signals the agent's process group, but only while ``agent_pid`` still matches the
  start identity the keeper recorded for it. An agent that is gone is not an error: the kill
  answers success and signals nothing, as claustrum does for an unknown process.
* **reattach** opens the segment that holds the requested offset, so a rotation cannot
  delete it under the read. An offset older than the oldest kept byte is a gap: ``firstSeq``
  is then the cursor value of the first byte read, and the engine shows its gap marker. A
  keeper that is gone while ``keeper.json`` still says ``starting`` or ``running`` cannot
  record the exit any more. Its agent gets no parent-death signal, so the reattach SIGKILLs
  the agent's process group first (when the agent still matches its identity) and then
  reports an exit with no code.

The output is the agent's own bytes. This module passes them on as ``line`` events and shows
nothing itself: :mod:`clauster.hosted` redacts every event before it reaches a browser
(invariant 4). The error text in ``keeper.json`` and ``keeper.log`` names paths, so it goes to
the server log only, never into an exception that a route shows.

The transport is never lost: there is no connection to drop. It is POSIX only, as the keeper
is. On Windows the constructor refuses, and hosted sessions keep the claustrum daemon.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import json
import logging
import os
import re
import shutil
import signal as signal_module
import stat
import subprocess
import time
from collections import deque
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import IO, Any

from . import bridge_launch, procutil, stream_keeper
from .hosted_transport import (
    STREAM_KEEPER_KIND,
    HostedTransportError,
    TransportStream,
    _Subscriber,
)

logger = logging.getLogger(__name__)

# The per-subscriber queue depth, as the claustrum client's stream uses.
_DEFAULT_QUEUE_MAXSIZE = 2048
# A process id names a directory under the root, so it is checked before any path is made.
_PROCESS_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{0,63}$")
# The sidecar states in which the keeper may still write the stream.
_LIVE_STATES = ("starting", "running")
_ENDED_STATES = ("exited", "error")
# The signal names `kill` takes. Looked up at call time: Windows has no SIGKILL, and this
# module must still import there (the transport itself refuses to run on Windows).
_SIGNAL_NAMES = {None: "SIGTERM", "INT": "SIGINT", "KILL": "SIGKILL"}

# How often an idle follower looks for new output.
_POLL_INTERVAL = 0.05
# How often an idle follower checks that the keeper still runs (a few /proc reads).
_KEEPER_CHECK_INTERVAL = 1.0
# How long spawn waits for keeper.json to name the agent. The frozen one-file build unpacks
# itself before the keeper runs, which takes seconds on a slow disk.
_SPAWN_TIMEOUT = 30.0
# How much of the stdout one read takes, and how many reads one step makes before it yields.
_READ_CHUNK = 65536
_READS_PER_STEP = 4
# How much of stderr.log one step reads.
_STDERR_READ_LIMIT = 65536
# How often a listing is retried when a rotation deletes a listed segment before its open.
_LIST_ATTEMPTS = 50
# A follower waits while a subscriber queue is this full, for at most the time below. After
# that it reads on, and a queue that is still full gets an overflow marker.
_HIGH_WATER = 0.75
_BACKPRESSURE_WAIT = 2.0
# Idle steps after the keeper recorded the end while bytes up to `end_offset` are still not
# readable. They can only be missing because a rotation deleted them, so that is a gap.
_END_IDLE_STEPS = 20
# How a stdin write waits on a full pipe: the retry interval, how often it checks that the
# agent still runs, and how long the agent may leave its stdin unread.
_STDIN_RETRY = 0.02
_STDIN_CHECK_INTERVAL = 1.0
_STDIN_STALL_LIMIT = 60.0
# How long a finished follower waits to reap the keeper process it started.
_REAP_TIMEOUT = 5.0

_TRIMMED_NOTE = "[clauster] stderr.log reached its size cap; earlier stderr lines are not shown"


def _int_field(side: Mapping[str, Any], name: str) -> int | None:
    """Return the sidecar field ``name`` as an int, or ``None`` (``bool`` is not an int)."""
    value = side.get(name)
    return value if type(value) is int else None


def _float_field(side: Mapping[str, Any], name: str) -> float | None:
    """Return the sidecar field ``name`` as a float, or ``None``."""
    value = side.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _str_field(side: Mapping[str, Any], name: str) -> str | None:
    """Return the sidecar field ``name`` as a non-empty str, or ``None``."""
    value = side.get(name)
    return value if isinstance(value, str) and value else None


def _is_recorded(
    side: Mapping[str, Any], prefix: str, matches: Callable[[list[str]], bool]
) -> int | None:
    """Return the ``<prefix>_pid`` of ``keeper.json`` if that process still runs as recorded.

    The pid must name a live process whose cmdline ``matches`` and whose start identity is
    the one the keeper recorded (:func:`clauster.procutil.is_live_process`). A record with
    no start identity at all is refused: alive plus a cmdline match does not tell a process
    from one that took its pid later (fail closed).
    """
    pid = _int_field(side, f"{prefix}_pid")
    proc_start = _float_field(side, f"{prefix}_proc_start")
    ticks = _int_field(side, f"{prefix}_start_ticks")
    if pid is None or pid <= 0 or (proc_start is None and ticks is None):
        return None
    if procutil.is_live_process(
        pid,
        proc_start,
        require_cmdline=matches,
        start_ticks=ticks,
        boot_id=_str_field(side, "boot_id"),
    ):
        return pid
    return None


def live_agent_pid(side: Mapping[str, Any]) -> int | None:
    """Return the agent pid of ``keeper.json`` while that agent still runs, else ``None``."""
    return _is_recorded(side, "agent", procutil.is_hosted_cmdline)


def keeper_is_live(side: Mapping[str, Any]) -> bool:
    """Whether the keeper that wrote ``keeper.json`` still runs (pid plus start identity)."""
    return _is_recorded(side, "keeper", procutil.is_stream_keeper_cmdline) is not None


def end_agent_group(side: Mapping[str, Any]) -> bool:
    """SIGKILL the agent's process group if the agent still matches ``keeper.json``.

    The agent leads its own session, so its pid is its group id, and the group holds the
    processes it started. Returns whether a signal was sent.
    """
    pid = live_agent_pid(side)
    if pid is None:
        return False
    try:
        os.killpg(pid, signal_module.SIGKILL)
    except ProcessLookupError:
        return False
    except OSError:
        with contextlib.suppress(OSError):
            os.kill(pid, signal_module.SIGKILL)
    return True


def _ended(side: Mapping[str, Any]) -> tuple[int | None, int | None] | None:
    """Return ``(end_offset, exit_code)`` once the keeper recorded the end, else ``None``.

    ``end_offset`` is ``None`` when the agent never started (a keeper fault before it).
    """
    if side.get("state") not in _ENDED_STATES:
        return None
    end = _int_field(side, "end_offset")
    return (end if end is not None and end >= 0 else None), _int_field(side, "exit_code")


def _read_record(agent_dir: Path) -> dict[str, Any]:
    """Read ``keeper.json``: ``{}`` when there is none, ``OSError`` when it cannot be read.

    Unlike :func:`clauster.stream_keeper.read_sidecar`, a record that exists but cannot be
    read or parsed does not read as "no record". The keeper replaces the file atomically, so
    that is a fault (a full file table, an I/O error). Taken for "the agent is gone", it
    would report a false exit or skip a signal, so callers treat it as unknown.
    """
    try:
        raw = (agent_dir / stream_keeper.SIDECAR_NAME).read_bytes()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise OSError(errno.EIO, "keeper.json is not valid JSON") from exc
    if not isinstance(data, dict):
        raise OSError(errno.EIO, "keeper.json is not a JSON object")
    return data


def _try_record(agent_dir: Path) -> dict[str, Any] | None:
    """Return :func:`_read_record`, or ``None`` while the record cannot be read."""
    try:
        return _read_record(agent_dir)
    except OSError:
        return None


def _is_private_dir(info: os.stat_result) -> bool:
    """Whether ``lstat`` info names a real directory of this user that no one else can open.

    Where there is no ``geteuid`` (Windows, where no keeper runs), nothing is private.
    """
    geteuid = getattr(os, "geteuid", None)
    return (
        geteuid is not None
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == geteuid()
        and not stat.S_IMODE(info.st_mode) & 0o077
    )


def _proven_gone(side: Mapping[str, Any], prefix: str, *, required: bool = False) -> bool:
    """Whether the ``<prefix>`` process of ``keeper.json`` provably no longer runs.

    A record with no pid names no process, unless ``required``. A pid that is not a whole
    number, or a pid with no start identity, cannot be told from a later process with the
    same pid, so it is not proven gone (fail closed). A different boot id proves it gone.
    Else it needs positive evidence (:func:`clauster.procutil.hosted_agent_gone`): no such
    process, a zombie, or a different start identity. "Not provably live" is not enough
    here, because the answer decides a deletion: a process that it may not inspect, or
    whose start time it cannot compare exactly, is not proven gone.
    """
    if side.get(f"{prefix}_pid") is None:
        return not required
    pid = _int_field(side, f"{prefix}_pid")
    proc_start = _float_field(side, f"{prefix}_proc_start")
    ticks = _int_field(side, f"{prefix}_start_ticks")
    if pid is None or pid <= 0 or (proc_start is None and ticks is None):
        return False
    recorded_boot, boot_now = _str_field(side, "boot_id"), procutil.proc_boot_id()
    if recorded_boot is not None and boot_now is not None and recorded_boot != boot_now:
        return True  # a reboot since the record: nothing from that boot still runs
    return procutil.hosted_agent_gone(pid, proc_start, start_ticks=ticks)


def _newest_mtime(agent_dir: Path) -> float:
    """Return the newest ``lstat`` mtime of ``agent_dir`` and the entries directly in it."""
    newest = os.lstat(agent_dir).st_mtime
    with os.scandir(agent_dir) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def _agent_dir_expired(agent_dir: Path, cutoff: float) -> bool:
    """Whether retention may remove ``agent_dir`` (TASK-611.5); ``OSError`` means keep it.

    Only a real directory of this user (never a symlink) with a regular ``keeper.json``,
    whose files were all last written before ``cutoff``, and whose keeper and agent are both
    proven gone. A record that says the agent ended needs no keeper pid. A record that
    still says ``starting`` or ``running`` is a keeper that died without recording the end
    (a reboot, an OOM kill): it needs a keeper pid that is proven gone. A folder without a
    record, or with a record in any other state, is kept: nothing says that its agent ended.
    """
    if not _is_private_dir(os.lstat(agent_dir)):
        return False
    try:
        record = os.lstat(agent_dir / stream_keeper.SIDECAR_NAME)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(record.st_mode) or _newest_mtime(agent_dir) >= cutoff:
        return False
    side = _read_record(agent_dir)
    if _ended(side) is not None:
        keeper_required = False
    elif side.get("state") in _LIVE_STATES:
        keeper_required = True
    else:
        return False
    return _proven_gone(side, "agent") and _proven_gone(side, "keeper", required=keeper_required)


def prune_ended_agents(
    root: Path,
    *,
    max_age_seconds: float,
    protected: Collection[str],
    now: float | None = None,
) -> int:
    """Remove the agent folders under ``root`` whose agent ended long ago (TASK-611.5).

    An agent folder keeps the agent's unredacted output, so it does not stay for ever. A
    folder goes once nothing in it was written for more than ``max_age_seconds``, and
    neither its keeper nor its agent still runs as recorded (see :func:`_agent_dir_expired`).
    ``protected`` names the process ids that the hosted engine still needs: a row that has
    not yet read its agent's end. Their folders are kept whatever their age. Anything else
    that cannot be decided is kept too (an unreadable record, a pid with no start
    identity). Only entries named like a process id directly under ``root`` are looked at,
    and only when ``root`` is a private directory of this user. A symlink is never
    followed or removed. Returns how many folders went. POSIX only, like the keeper;
    ``max_age_seconds`` of ``0`` or less removes nothing. Blocking: run it in a thread.
    """
    if max_age_seconds <= 0 or not stream_keeper.is_supported():
        return 0
    try:
        if not _is_private_dir(os.lstat(root)):
            logger.warning(
                "stream keeper retention: the root is not a private directory; nothing removed"
            )
            return 0
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.warning(
            "stream keeper retention: cannot list the root (%s)",
            exc.strerror or type(exc).__name__,
        )
        return 0
    cutoff = (time.time() if now is None else now) - max_age_seconds
    removed = 0
    for name in names:
        if not _PROCESS_ID_RE.fullmatch(name) or name in protected:
            continue
        agent_dir = root / name
        try:
            if not _agent_dir_expired(agent_dir, cutoff):
                continue
            shutil.rmtree(agent_dir)
        except OSError as exc:
            logger.warning(
                "stream keeper retention: kept %s (%s)", name, exc.strerror or type(exc).__name__
            )
            continue
        removed += 1
    if removed:
        logger.info("stream keeper retention: removed %d ended agent folder(s)", removed)
    return removed


def _stream_end(agent_dir: Path) -> int:
    """Return the size of the whole stdout stream now: the newest segment's base plus size."""
    for _ in range(_LIST_ATTEMPTS):
        segments = stream_keeper.log_segments(agent_dir)
        if not segments:
            return 0
        base, path = segments[-1]
        try:
            return base + os.stat(path).st_size
        except FileNotFoundError:
            continue
    raise OSError("the stdout segments kept changing while they were listed")


class KeeperStream:
    """One agent's output, read from its keeper's files (a :class:`TransportStream`).

    The follower task of :class:`KeeperTransport` drives the read methods. A ``line``
    event carries the cursor value of its newline as ``seq``. A stderr line carries the
    stdout cursor at the time it was read, so it never moves the cursor.
    """

    def __init__(
        self, process_id: str, agent_dir: Path, *, queue_maxsize: int = _DEFAULT_QUEUE_MAXSIZE
    ) -> None:
        """Create a stream for ``process_id``, whose files are in ``agent_dir``."""
        self.process_id = process_id
        self.exit_code: int | None = None
        self.exited = asyncio.Event()
        self.last_seq = 0
        self._queue_maxsize = queue_maxsize
        self._subscribers: list[_Subscriber] = []
        self._dir = agent_dir
        self._file: IO[bytes] | None = None
        self._file_base = 0
        # The offset of the next stdout byte to read, and the bytes of the line in progress.
        self._pos = 0
        self._partial = bytearray()
        self._stderr_pos: int | None = None
        self._stderr_partial = b""
        self._stderr_header_due = False

    # -- TransportStream ---------------------------------------------------------------

    def subscribe(self) -> asyncio.Queue[Mapping[str, Any]]:
        """Register a watcher and return its private bounded event queue."""
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue(maxsize=self._queue_maxsize)
        self._subscribers.append(_Subscriber(queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Mapping[str, Any]]) -> None:
        """Drop a watcher's queue (called when its consumer goes away)."""
        self._subscribers = [s for s in self._subscribers if s.queue is not queue]

    def begin_replay(self, from_seq: int) -> None:
        """Do nothing: :meth:`KeeperTransport.reattach` positions the read itself.

        A reattach starts reading at ``from_seq`` and drops any partial line it held, so a
        gap can never join a held line to unrelated bytes.
        """

    # -- reading (the follower's side) -------------------------------------------------

    def _reset(self, pos: int, *, stderr_from_start: bool) -> int:
        """Start reading at stdout offset ``pos``; return where reading starts.

        The start is above ``pos`` when the bytes at ``pos`` are no longer kept (a gap).
        ``stderr.log`` is read from its start (a new agent) or from its end (a reattach).
        """
        self._close_file()
        self._partial = bytearray()
        self.exit_code = None
        if self.exited.is_set():
            self.exited = asyncio.Event()
        start = self._open_at(pos)
        self._pos = start
        self.last_seq = start
        self._stderr_partial = b""
        self._stderr_header_due = stderr_from_start
        if stderr_from_start:
            self._stderr_pos = 0
        else:
            try:
                self._stderr_pos = os.stat(self._dir / stream_keeper.STDERR_NAME).st_size
            except OSError:
                self._stderr_pos = 0
        return start

    def _open_at(self, pos: int) -> int:
        """Open the segment that holds offset ``pos``; return the offset reading starts at.

        That is ``pos``, or the oldest kept offset when ``pos`` is older (a gap). With no
        segment yet, nothing is opened and ``pos`` is returned. The open file keeps its
        bytes readable when a rotation deletes it later (POSIX unlink).
        """
        for _ in range(_LIST_ATTEMPTS):
            segments = stream_keeper.log_segments(self._dir)
            if not segments:
                return pos
            held = [segment for segment in segments if segment[0] <= pos]
            base, path = held[-1] if held else segments[0]
            try:
                fh = open(path, "rb")  # noqa: SIM115 - kept open across reads, closed by _close_file
            except FileNotFoundError:
                continue  # rotated away between the listing and the open: list again
            start = max(pos, base)
            fh.seek(start - base)
            self._file, self._file_base = fh, base
            return start
        raise OSError("the stdout segments kept changing while they were opened")

    def _next_base(self) -> int | None:
        """Return the base of the segment after the open one, or ``None`` if none is listed."""
        later = [
            base for base, _ in stream_keeper.log_segments(self._dir) if base > self._file_base
        ]
        return min(later) if later else None

    def _close_file(self) -> None:
        """Close the open segment, if any."""
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None

    def _read_step(self) -> bool:
        """Read what the segments hold past the cursor now; return whether bytes were read.

        Raises ``OSError`` when the agent directory or a segment cannot be read.
        """
        progressed = False
        for _ in range(_READS_PER_STEP):
            if self._file is None:
                start = self._open_at(self._pos)
                if self._file is None:
                    return progressed
                if start > self._pos:
                    self._skip_to(start)
            chunk = self._file.read(_READ_CHUNK)
            if chunk:
                self._take(chunk)
                progressed = True
                continue
            following = self._next_base()
            if following is None:
                return progressed  # the newest segment: wait for more
            # Segment n + 1 is listed, so segment n is final. A write can have landed after
            # the end of file just read: read once more, up to where n + 1 starts.
            if following > self._pos:
                rest = self._file.read(following - self._pos)
                if rest:
                    self._take(rest)
            self._close_file()
            if self._pos != following:
                self._skip_to(following)
            progressed = True
        return progressed

    def _take(self, chunk: bytes) -> None:
        """Add read bytes to the stream and emit each line they complete."""
        offset = self._pos - len(self._partial)
        self._pos += len(chunk)
        end = chunk.rfind(b"\n")
        if end == -1:
            self._partial += chunk  # a long line grows in place, not by a copy per read
            return
        data = bytes(self._partial) + chunk[: end + 1]
        self._partial = bytearray(chunk[end + 1 :])
        for line in data.split(b"\n")[:-1]:
            offset += len(line) + 1
            self._emit_line("stdout", offset, line)
        self.last_seq = offset

    def _skip_to(self, start: int) -> None:
        """Continue at ``start`` after bytes were deleted before this reader got to them.

        The held partial line is dropped, so it is never joined to unrelated bytes, and an
        overflow marker tells the subscribers that output is missing. How many lines that
        was is not known, so the marker carries no count.
        """
        logger.warning(
            "hosted: the stream keeper deleted %d bytes of output of %s before they were "
            "read; that output is lost",
            start - self._pos + len(self._partial),
            self.process_id,
        )
        self._partial = bytearray()
        self._pos = start
        self.last_seq = start
        self._broadcast({"type": "overflow", "dropped": None})

    def _read_stderr(self) -> None:
        """Emit the lines that ``stderr.log`` gained since the last read.

        The capture header line is skipped. A file that got shorter was cut back to its size
        cap: reading goes on at its new end, with a note that lines were removed.
        """
        if self._stderr_pos is None:
            return
        path = self._dir / stream_keeper.STDERR_NAME
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size < self._stderr_pos:
                    self._stderr_pos, self._stderr_partial = size, b""
                    self._emit_line("stderr", self.last_seq, _TRIMMED_NOTE.encode())
                    return
                if size == self._stderr_pos:
                    return
                fh.seek(self._stderr_pos)
                data = fh.read(min(size - self._stderr_pos, _STDERR_READ_LIMIT))
        except FileNotFoundError:
            return
        self._stderr_pos += len(data)
        *lines, rest = (self._stderr_partial + data).split(b"\n")
        self._stderr_partial = rest
        for line in lines:
            if self._stderr_header_due:
                self._stderr_header_due = False
                if line + b"\n" == bridge_launch.CAPTURE_HEADER:
                    continue
            self._emit_line("stderr", self.last_seq, line)
        if len(self._stderr_partial) > _STDERR_READ_LIMIT:
            # A stderr line this long is shown in parts rather than held without bound.
            self._emit_line("stderr", self.last_seq, self._stderr_partial)
            self._stderr_partial = b""

    def _finish(self, end: int, exit_code: int | None) -> None:
        """Emit the held partial lines and then the exit, the unit after offset ``end``."""
        end = max(end, self._pos)
        if self._partial:
            self._emit_line("stdout", end, bytes(self._partial))
            self._partial = bytearray()
        with contextlib.suppress(OSError):  # the exit is delivered whatever stderr does
            before = None
            while self._stderr_pos != before:  # each read is capped; the file size ends it
                before = self._stderr_pos
                self._read_stderr()
        if self._stderr_partial:
            self._emit_line("stderr", end, self._stderr_partial)
            self._stderr_partial = b""
        self._close_file()
        self._pos = end
        self.last_seq = end + 1
        self.exit_code = exit_code
        self.exited.set()
        self._broadcast({"type": "exit", "seq": end + 1, "exit_code": exit_code})

    def _backlogged(self) -> bool:
        """Whether a subscriber queue is past its high-water mark."""
        limit = self._queue_maxsize * _HIGH_WATER
        return any(sub.queue.qsize() >= limit for sub in self._subscribers)

    def _emit_line(self, stream: str, seq: int, line: bytes) -> None:
        """Broadcast one output line, decoded lossily so bad bytes cannot break the stream."""
        self._broadcast(
            {"type": "line", "stream": stream, "seq": seq, "line": line.decode("utf-8", "replace")}
        )

    def _broadcast(self, event: Mapping[str, Any]) -> None:
        """Offer ``event`` to every subscribed watcher queue."""
        for sub in self._subscribers:
            sub.offer(event)


def _retrieve(future: asyncio.Future[None]) -> None:
    """Retrieve a finished future's exception, so asyncio does not log it as unseen."""
    if not future.cancelled():
        future.exception()


def _stdin_error(exc: OSError) -> str:
    """Name why a write to the agent's stdin failed, without a path."""
    if exc.errno in (errno.ENXIO, errno.ENOENT, errno.EPIPE):
        return "the agent's stdin is closed: the agent has ended"
    return f"could not write to the agent's stdin ({exc.strerror or type(exc).__name__})"


class _FifoWriter:
    """Writes to one agent's stdin FIFO, one write after the other.

    :meth:`write` queues its data, and writes it at once when no earlier write waits, all
    before its first ``await``. So the engine's ordering rule holds (see
    :mod:`clauster.hosted_transport`), and the bytes of two writes never interleave, which
    they could on a pipe for writes larger than ``PIPE_BUF``. On a full pipe a task finishes
    the queue. A write that failed after part of its bytes went out leaves a broken line in
    the agent's input, so every later write fails too.
    """

    def __init__(self, agent_dir: Path) -> None:
        """Bind the writer to the agent directory's ``stdin`` FIFO; nothing is opened yet."""
        self._dir = agent_dir
        self._path = agent_dir / stream_keeper.STDIN_NAME
        self._queue: deque[tuple[memoryview, asyncio.Future[None], bool]] = deque()
        self._fd: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._broken: str | None = None

    async def write(self, data: bytes) -> None:
        """Write ``data`` after every earlier write; raise ``HostedTransportError`` on failure."""
        if self._broken is not None:
            raise HostedTransportError(self._broken)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._queue.append((memoryview(data), future, False))
        if self._task is None:
            self._drain_now()
            if self._queue:
                self._task = asyncio.create_task(self._drain_later())
                self._task.add_done_callback(self._drain_done)
        # Shielded: a cancelled caller does not take its bytes back, so the queue stays in
        # order whatever the caller does. The write's outcome is still the writer's.
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(_retrieve)  # nobody awaits it now: do not log it
            raise

    def _drain_now(self) -> bool:
        """Write queued data until the pipe is full or the queue is empty; return progress."""
        progressed = False
        while self._queue:
            view, future, started = self._queue[0]
            try:
                if self._fd is None:
                    self._fd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
                written = os.write(self._fd, view)
            except BlockingIOError:
                return progressed  # the pipe is full: wait for the agent to read
            except OSError as exc:
                self.fail(_stdin_error(exc))
                return progressed
            progressed = True
            view = view[written:]
            if view:
                self._queue[0] = (view, future, True)
                continue
            self._queue.popleft()
            if not future.done():
                future.set_result(None)
        self._close_fd()
        return progressed

    async def _drain_later(self) -> None:
        """Finish the queue once the agent reads, or fail it when the agent is gone."""
        loop = asyncio.get_running_loop()
        stalled_since = next_check = loop.time()
        try:
            while self._queue:
                await asyncio.sleep(_STDIN_RETRY)
                if self._drain_now():
                    stalled_since = loop.time()
                    continue
                now = loop.time()
                if self._queue and now - next_check >= _STDIN_CHECK_INTERVAL:
                    next_check = now
                    side = _try_record(self._dir)
                    # An unreadable record is unknown, not "ended": the stall limit still
                    # bounds the wait.
                    alive = side is None or (
                        side.get("state") in _LIVE_STATES
                        and await asyncio.to_thread(live_agent_pid, side) is not None
                    )
                    if not alive:
                        self.fail("the agent's stdin is closed: the agent has ended")
                    elif now - stalled_since >= _STDIN_STALL_LIMIT:
                        self.fail(
                            f"the agent did not read its stdin for {int(_STDIN_STALL_LIMIT)} s"
                        )
        except BaseException:
            self.fail("the write to the agent's stdin was stopped")
            raise
        finally:
            self._task = None

    def _drain_done(self, task: asyncio.Task[None]) -> None:
        """Fail the queue of a drain task that was cancelled before its first step.

        Such a task never enters :meth:`_drain_later`, so its cleanup never runs, and the
        queued writes would wait for ever. A task that ran cleared ``_task`` itself.
        """
        if self._task is task:
            self._task = None
            self.fail("the write to the agent's stdin was stopped")

    def fail(self, reason: str) -> None:
        """Fail every queued write with ``reason``; a half-written one breaks the writer."""
        if self._queue and self._queue[0][2]:
            self._broken = f"{reason}; a part of an earlier message was written, so no more can be"
        while self._queue:
            _, future, _ = self._queue.popleft()
            if not future.done():
                future.set_exception(HostedTransportError(reason))
        self._close_fd()

    def _close_fd(self) -> None:
        """Close the FIFO's write end; the next write opens it again."""
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None


class KeeperTransport:
    """A :class:`~clauster.hosted_transport.HostedTransport` over stream keeper directories.

    ``root`` holds one agent directory per process id. It is made ``0700`` when missing, and
    an existing one must be a private directory of this user. ``max_log_bytes`` is the log
    size cap that each keeper gets (``logs.stderr_log_max_size_mb`` in bytes).

    Raises :class:`HostedTransportError` on Windows, where no keeper runs.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_log_bytes: int,
        queue_maxsize: int = _DEFAULT_QUEUE_MAXSIZE,
    ) -> None:
        """Bind the transport to ``root``; nothing is made or started until :meth:`spawn`."""
        if not stream_keeper.is_supported():
            raise HostedTransportError(
                "the stream keeper transport needs POSIX; Windows keeps the claustrum daemon"
            )
        if type(max_log_bytes) is not int or max_log_bytes < 1:
            raise HostedTransportError("the log size cap must be a positive whole number of bytes")
        self._root = Path(os.path.abspath(root))
        self._max_log_bytes = max_log_bytes
        self._queue_maxsize = queue_maxsize
        self._streams: dict[str, KeeperStream] = {}
        self._followers: dict[str, asyncio.Task[None]] = {}
        self._writers: dict[str, _FifoWriter] = {}
        self._reattach_locks: dict[str, asyncio.Lock] = {}
        self._closed = False

    # -- HostedTransport properties ----------------------------------------------------

    @property
    def kind(self) -> str:
        """Return :data:`~clauster.hosted_transport.STREAM_KEEPER_KIND`."""
        return STREAM_KEEPER_KIND

    @property
    def lost(self) -> bool:
        """Return False: there is no connection to lose."""
        return False

    @property
    def is_open(self) -> bool:
        """Whether the transport can still carry a request (it is not closed)."""
        return not self._closed

    async def wait_lost(self) -> None:
        """Wait for ever: this transport is never lost (the caller cancels the wait)."""
        await asyncio.Event().wait()

    def stream(self, process_id: str) -> KeeperStream:
        """Return (creating it if needed) the output stream of ``process_id``."""
        self._agent_dir(process_id)  # the id names a directory: check it before any use
        stream = self._streams.get(process_id)
        if stream is None:
            stream = KeeperStream(
                process_id, self._agent_dir(process_id), queue_maxsize=self._queue_maxsize
            )
            self._streams[process_id] = stream
        return stream

    def adopt_stream(self, stream: TransportStream) -> None:
        """Route ``stream``'s process into an existing stream; only a :class:`KeeperStream`.

        A stream that another kind of transport made counts its cursor in other units, so
        it is refused with ``TypeError``, as the claustrum client refuses one.
        """
        if not isinstance(stream, KeeperStream):
            raise TypeError(f"cannot adopt a {type(stream).__name__} on a stream keeper")
        self._agent_dir(stream.process_id)
        self._streams[stream.process_id] = stream

    # -- requests ----------------------------------------------------------------------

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
        """Start ``command`` under a new stream keeper as ``process_id`` and follow its output.

        ``command`` must be an absolute path to an executable (the keeper never searches
        ``PATH``). Returns once ``keeper.json`` names the agent; with ``want_pid`` the result
        carries the agent's ``pid`` and ``startTime``.
        """
        self._check_open()
        agent_dir = self._agent_dir(process_id)
        if cwd is None:
            raise HostedTransportError("the stream keeper needs the agent's working directory")
        if process_id in self._followers:
            raise HostedTransportError(f"process {process_id} is already running")
        stream = self.stream(process_id)
        argv = [command, *(args or [])]
        launch: asyncio.Future[subprocess.Popen[bytes]] | None = None
        try:
            await asyncio.to_thread(self._make_root)
            launch = asyncio.ensure_future(
                asyncio.to_thread(
                    stream_keeper.launch,
                    agent_dir,
                    argv,
                    cwd=Path(cwd),
                    env_overlay=env,
                    max_log_bytes=self._max_log_bytes,
                )
            )
            # Shielded: a cancel cannot stop the thread, which starts the keeper anyway. So
            # the launch runs to its end, and what it started is then ended (fail closed).
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            if launch is not None:
                launch.add_done_callback(functools.partial(self._abandon_launch, agent_dir))
            raise
        except stream_keeper.StreamKeeperError as exc:
            raise HostedTransportError(f"the stream keeper refused the agent: {exc}") from exc
        except OSError as exc:
            logger.warning("hosted: could not start a stream keeper for %s: %s", process_id, exc)
            raise HostedTransportError(
                f"could not start the stream keeper ({exc.strerror or type(exc).__name__})"
            ) from exc
        try:
            side = await self._await_start(process_id, agent_dir, proc)
            stream._reset(0, stderr_from_start=True)
        except BaseException as exc:
            # A failed, timed-out or cancelled start must not leave an agent running that no
            # record names (fail closed).
            self._abandon(agent_dir, proc)
            if isinstance(exc, OSError):
                raise HostedTransportError(
                    f"could not read the agent's output ({exc.strerror or type(exc).__name__})"
                ) from exc
            raise
        self._start_follower(stream, proc, keeper_lost=False)
        result: dict[str, Any] = {"success": True}
        if want_pid:
            pid = _int_field(side, "agent_pid")
            if pid is not None:
                result["pid"] = pid
            start_time = _float_field(side, "agent_proc_start")
            if start_time is not None:
                result["startTime"] = start_time
        return result

    async def stdin(self, process_id: str, data: bytes) -> dict[str, Any]:
        """Write ``data`` to the agent's stdin FIFO, after every earlier write to it."""
        self._check_open()
        writer = self._writers.get(process_id)
        if writer is None:
            writer = self._writers[process_id] = _FifoWriter(self._agent_dir(process_id))
        await writer.write(data)
        return {"success": True}

    async def kill(self, process_id: str, *, signal: str | None = None) -> dict[str, Any]:
        """Signal the agent's process group while the agent still matches its record.

        ``signal`` is ``"INT"``, ``"KILL"``, or ``None`` for SIGTERM. An agent that is gone,
        or whose pid now names another process, is not signalled, and the answer is still
        ``{"success": True}``. The signal is sent before the first ``await``, as the engine's
        ordering rule asks.
        """
        self._check_open()
        if signal not in _SIGNAL_NAMES:
            raise HostedTransportError(f"unknown signal {signal!r}")
        try:
            side = _read_record(self._agent_dir(process_id))
        except OSError as exc:
            # Not "gone": the engine would take the agent for stopped while it runs on.
            raise HostedTransportError(
                f"could not read the agent's record ({exc.strerror or type(exc).__name__})"
            ) from exc
        pid = live_agent_pid(side)
        if pid is not None:
            try:
                os.killpg(pid, getattr(signal_module, _SIGNAL_NAMES[signal]))
            except ProcessLookupError:
                pass  # ended between the check and the signal
            except OSError as exc:
                raise HostedTransportError(
                    f"could not signal the agent ({exc.strerror or type(exc).__name__})"
                ) from exc
        return {"success": True}

    async def reattach(self, process_id: str, from_seq: int = 0) -> dict[str, Any]:
        """Replay the output after cursor ``from_seq`` into :meth:`stream`, then follow it.

        Returns ``{"found", "running", "firstSeq", "lastSeq"}``. ``firstSeq`` is the cursor
        value of the first byte that will be read, so it is above ``from_seq + 1`` exactly
        when the bytes after ``from_seq`` are no longer kept. An agent that ended always
        delivers its exit, also to a ``from_seq`` that already saw it, so a restart after
        the exit still learns the exit code. A ``from_seq`` past the newest unit raises.
        """
        self._check_open()
        agent_dir = self._agent_dir(process_id)
        # One reattach of a process at a time: two at once would each start a follower.
        async with self._reattach_locks.setdefault(process_id, asyncio.Lock()):
            try:
                return await self._reattach(process_id, agent_dir, from_seq)
            except OSError as exc:
                raise HostedTransportError(
                    f"could not read the agent's files ({exc.strerror or type(exc).__name__})"
                ) from exc

    async def _reattach(self, process_id: str, agent_dir: Path, from_seq: int) -> dict[str, Any]:
        """Do :meth:`reattach` under its lock; raise ``OSError`` when a file cannot be read."""
        side = await asyncio.to_thread(self._read_side, agent_dir)
        if side is None:
            return {"found": False, "running": False, "firstSeq": 0, "lastSeq": 0}
        stream = self.stream(process_id)
        await self._stop_follower(process_id)
        ended = _ended(side)
        keeper_lost = False
        if ended is None and not await asyncio.to_thread(keeper_is_live, side):
            # The keeper cannot record the exit any more: check once more that it did not
            # just finish, then end its agent, which no parent-death signal reaches.
            side = await asyncio.to_thread(_read_record, agent_dir)
            ended = _ended(side)
            if ended is None:
                keeper_lost = True
                if await asyncio.to_thread(end_agent_group, side):
                    logger.warning(
                        "hosted: the stream keeper of %s is gone; its agent was ended",
                        process_id,
                    )
        end = await asyncio.to_thread(_stream_end, agent_dir)
        if ended is not None and ended[0] is not None:
            end = max(end, ended[0])
        last = end + 1 if ended is not None or keeper_lost else end
        if from_seq < 0 or from_seq > last:
            raise HostedTransportError(
                f"cannot reattach {process_id} from {from_seq}: its output ends at {last}"
            )
        # On the loop, not in a thread: it replaces stream state that loop tasks read.
        start = stream._reset(min(from_seq, end), stderr_from_start=False)
        self._start_follower(stream, None, keeper_lost=keeper_lost)
        return {
            "found": True,
            "running": ended is None and not keeper_lost,
            "firstSeq": start + 1,
            "lastSeq": last,
        }

    async def aclose(self) -> None:
        """Stop following and writing; the keepers and their agents run on.

        A Clauster shutdown calls this after the engine detached its sessions, so the next
        start reattaches the agents.
        """
        self._closed = True
        for process_id in list(self._followers):
            await self._stop_follower(process_id)
        for writer in self._writers.values():
            writer.fail("the stream keeper transport is closed")
            if writer._task is not None:
                writer._task.cancel()
        self._writers.clear()

    # -- internals ---------------------------------------------------------------------

    def _check_open(self) -> None:
        """Raise ``HostedTransportError`` once :meth:`aclose` ran."""
        if self._closed:
            raise HostedTransportError("the stream keeper transport is closed")

    def _agent_dir(self, process_id: str) -> Path:
        """Return the agent directory of ``process_id``; refuse an id that is not a name."""
        if not isinstance(process_id, str) or not _PROCESS_ID_RE.fullmatch(process_id):
            raise HostedTransportError("refusing a process id that is not a plain name")
        return self._root / process_id

    def _make_root(self) -> None:
        """Make the root ``0700`` if missing; refuse one that is not a private directory."""
        if not self._root.exists():
            self._root.mkdir(mode=0o700, parents=True)
            os.chmod(self._root, 0o700)
        info = os.lstat(self._root)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise stream_keeper.StreamKeeperError(
                "the stream keeper root is not a private directory of this user"
            )

    @staticmethod
    def _read_side(agent_dir: Path) -> dict[str, Any] | None:
        """Return ``keeper.json`` of a known agent, or ``None`` when there is no such agent.

        Raises ``OSError`` when the record exists but cannot be read: that is no answer.
        """
        if not agent_dir.is_dir():
            return None
        side = _read_record(agent_dir)
        if side.get("state") not in (*_LIVE_STATES, *_ENDED_STATES):
            return None
        return side

    async def _await_start(
        self, process_id: str, agent_dir: Path, proc: subprocess.Popen[bytes]
    ) -> dict[str, Any]:
        """Wait until ``keeper.json`` names the agent, and check it is our keeper's record."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SPAWN_TIMEOUT
        while True:
            side = stream_keeper.read_sidecar(agent_dir)
            state = side.get("state")
            if state in ("running", "exited") or (
                state == "error" and _int_field(side, "agent_pid") is not None
            ):
                break
            if state == "error":
                logger.warning(
                    "hosted: the stream keeper of %s could not start the agent: %s",
                    process_id,
                    side.get("error"),
                )
                raise HostedTransportError(
                    "the stream keeper could not start the agent; its keeper.log and "
                    "keeper.json in the agent directory have the reason"
                )
            if proc.poll() is not None and stream_keeper.read_sidecar(agent_dir) == side:
                raise HostedTransportError("the stream keeper exited before it started the agent")
            if loop.time() >= deadline:
                raise HostedTransportError("the stream keeper did not start the agent in time")
            await asyncio.sleep(_POLL_INTERVAL)
        if state == "running" and not await asyncio.to_thread(self._is_our_keeper, side, proc):
            # The record may have turned final meanwhile, with the keeper gone: that is fine.
            if _ended(stream_keeper.read_sidecar(agent_dir)) is None:
                raise HostedTransportError(
                    "the stream keeper's record does not name the process Clauster started"
                )
        return side

    @staticmethod
    def _is_our_keeper(side: Mapping[str, Any], proc: subprocess.Popen[bytes]) -> bool:
        """Whether ``keeper.json`` was written by the keeper that ``proc`` started.

        From source, ``proc`` is the keeper. In the frozen one-file build ``proc`` is the
        bootloader, and the keeper is its child. The keeper must also still match the start
        identity it recorded.
        """
        pid = _int_field(side, "keeper_pid")
        if pid is None or not keeper_is_live(side):
            return False
        return pid == proc.pid or procutil.is_stream_keeper_child_of(pid, proc.pid)

    @staticmethod
    def _abandon(agent_dir: Path, proc: subprocess.Popen[bytes]) -> None:
        """End a start that failed: its agent's group, then its keeper.

        SIGTERM, not SIGKILL, for the keeper: one that has not started its agent yet keeps
        the signal and passes it on when it does, so no agent can start after this.
        """
        side = stream_keeper.read_sidecar(agent_dir)
        end_agent_group(side)
        keeper = _int_field(side, "keeper_pid")
        if keeper is not None and keeper_is_live(side):
            with contextlib.suppress(OSError):
                os.kill(keeper, signal_module.SIGTERM)
        elif proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()

    def _abandon_launch(
        self, agent_dir: Path, launch: asyncio.Future[subprocess.Popen[bytes]]
    ) -> None:
        """End what the launch of a cancelled spawn started, once its thread returned."""
        if launch.cancelled() or launch.exception() is not None:
            return  # nothing was started
        self._abandon(agent_dir, launch.result())

    def _start_follower(
        self,
        stream: KeeperStream,
        proc: subprocess.Popen[bytes] | None,
        *,
        keeper_lost: bool,
    ) -> None:
        """Start the task that reads ``stream``'s files until the agent's exit."""
        task = asyncio.create_task(self._follow(stream, proc, keeper_lost=keeper_lost))
        self._followers[stream.process_id] = task
        task.add_done_callback(lambda done: self._follower_done(stream.process_id, done))

    def _follower_done(self, process_id: str, task: asyncio.Task[None]) -> None:
        """Forget a finished follower; log a fault that ended it."""
        if self._followers.get(process_id) is task:
            del self._followers[process_id]
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "hosted: following the output of %s failed",
                process_id,
                exc_info=task.exception(),
            )

    async def _stop_follower(self, process_id: str) -> None:
        """Cancel the follower of ``process_id`` and wait for it to end."""
        task = self._followers.pop(process_id, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise  # this caller was cancelled too: that cancel is not ours to drop

    async def _follow(
        self,
        stream: KeeperStream,
        proc: subprocess.Popen[bytes] | None,
        *,
        keeper_lost: bool,
    ) -> None:
        """Read the agent's output into ``stream`` until its exit is delivered.

        A fault reading the files ends the agent (when it still matches its record) and
        delivers an exit with no code: an agent that nobody reads must not run on unseen. A
        ``keeper.json`` that cannot be read is unknown, not an end: the follower reads on
        and asks again.
        """
        agent_dir = stream._dir
        loop = asyncio.get_running_loop()
        next_check = loop.time() + _KEEPER_CHECK_INTERVAL
        idle_after_end = 0
        unreadable = False
        try:
            while True:
                await self._wait_for_room(stream)
                progressed = stream._read_step()
                stream._read_stderr()
                if progressed:
                    await asyncio.sleep(0)
                    continue
                if proc is not None and proc.poll() is not None:
                    proc, next_check = None, loop.time()  # reaped: check the record now
                side = await asyncio.to_thread(_try_record, agent_dir)
                if side is None:
                    if not unreadable:
                        unreadable = True
                        logger.warning(
                            "hosted: cannot read keeper.json of %s; its state is unknown, "
                            "so the output is still read",
                            stream.process_id,
                        )
                    await asyncio.sleep(_POLL_INTERVAL)
                    continue
                unreadable = False
                ended = _ended(side)
                if ended is not None:
                    end = stream._pos if ended[0] is None else ended[0]
                    if stream._pos >= end:
                        stream._finish(end, ended[1])
                        return
                    idle_after_end += 1
                    if idle_after_end >= _END_IDLE_STEPS:
                        stream._skip_to(end)  # deleted before they were read
                elif keeper_lost or loop.time() >= next_check:
                    next_check = loop.time() + _KEEPER_CHECK_INTERVAL
                    if keeper_lost or not await asyncio.to_thread(keeper_is_live, side):
                        # Read again: the keeper can have recorded the end just before it
                        # went. An unreadable record is asked again at the next check.
                        fresh = await asyncio.to_thread(_try_record, agent_dir)
                        if fresh is not None and _ended(fresh) is None:
                            await asyncio.to_thread(end_agent_group, fresh)
                            while stream._read_step():
                                pass
                            stream._finish(stream._pos, None)
                            return
                await asyncio.sleep(_POLL_INTERVAL)
        except Exception as exc:
            # Any fault, not only a read error: a follower that just stopped would leave the
            # row RUNNING with nobody reading the agent.
            logger.error(
                "hosted: cannot follow the output of %s, so its agent is ended: %s",
                stream.process_id,
                exc,
                exc_info=not isinstance(exc, OSError),
            )
            side = await asyncio.to_thread(_try_record, agent_dir)
            if side is None:
                logger.error(
                    "hosted: keeper.json of %s cannot be read either, so its agent could not "
                    "be ended",
                    stream.process_id,
                )
            else:
                await asyncio.to_thread(end_agent_group, side)
            stream._finish(stream._pos, None)
        finally:
            stream._close_file()
            if proc is not None:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    # Stopped, not ended: the keeper runs on, so waiting to reap it would only
                    # hold up the stop. One poll reaps it if it did end.
                    proc.poll()
                else:
                    await asyncio.to_thread(self._reap, proc)

    async def _wait_for_room(self, stream: KeeperStream) -> None:
        """Wait while a subscriber queue is nearly full, for at most a bounded time.

        The files are the buffer, so a slow pump only delays the read. A pump that does not
        drain at all gets the overflow marker after the wait.
        """
        if not stream._backlogged():
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BACKPRESSURE_WAIT
        while stream._backlogged() and loop.time() < deadline:
            await asyncio.sleep(_POLL_INTERVAL)

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes]) -> None:
        """Wait a bounded time for the started keeper process to end, so it is reaped."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_REAP_TIMEOUT)
