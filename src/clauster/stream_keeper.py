"""Stream keeper: the sidecar that holds a hosted agent's pipes (TASK-611).

A hosted session runs ``claude --output-format stream-json`` with no terminal. The agent
must outlive a Clauster restart in the middle of a turn, so Clauster cannot hold its pipes
itself. This keeper holds them. Clauster starts it **detached** (:func:`launch`, a new
session), as it starts a :mod:`clauster.pty_keeper`, so the keeper and its agent live on
when the process that started them exits. The frozen binary starts it as
``<exe> __stream-keeper__`` (:data:`~clauster.procutil.STREAM_KEEPER_SUBCOMMAND`), because
``<python> -m`` cannot run there.

Clauster needs no socket to the keeper: everything it reads is a file in one **agent
directory**, which only the Clauster user can open (mode ``0700``, every file ``0600``):

* ``stdin`` is a FIFO and is the agent's stdin. The keeper holds a spare write end open
  for as long as the agent runs, so the agent never reads end of file when a writer
  closes it. Stopping the agent therefore takes a signal. The keeper removes the FIFO
  once it sees the agent exit.
* ``stdout.<base>.log`` are the segments of the agent's stdout, in order. ``<base>`` is
  the zero-based byte offset of the segment's first byte in the whole stdout stream, as
  20 decimal digits. The keeper appends to the newest segment only. A new segment starts
  when the newest one reaches its size limit (:func:`segment_bytes`) at a line end, so a
  segment starts on a line, unless one line is longer than twice the limit. The keeper
  then deletes the oldest segments, oldest first, and keeps :data:`KEPT_SEGMENTS`. The
  segment names are the record of what is kept: the smallest ``<base>``
  (:func:`oldest_offset`) is the offset of the oldest kept byte.
* ``stderr.log`` is the agent's stderr, size-capped with the helpers of the bridge
  ``.stderr.log`` (:func:`clauster.bridge_launch.open_capture_fd` and
  :func:`~clauster.bridge_launch.trim_capture_log`). It is not part of the byte cursor.

One size cap, ``--max-log-bytes``, applies to both logs. The keeper is detached and reads
no configuration, so the launcher passes it: :func:`launch` takes it from the caller, which
uses ``logs.stderr_log_max_size_mb`` (the bridge ``.stderr.log`` cap, TASK-597).
* ``keeper.json`` is the sidecar: the keeper's and the agent's pids, their start
  identities (:func:`clauster.procutil.proc_start_pair`) and boot id, the state, and, when
  the agent ends, its exit code and ``end_offset``, the size of the whole stdout stream.
* ``keeper.log`` is the keeper's own stdout and stderr, which :func:`launch` opens.

The segments and ``stderr.log`` are the agent's output as it wrote it. A reader must pass
anything it shows through :mod:`clauster.redact` (invariant 4). The keeper itself sends
nothing to a browser.

**How this maps to the cursor of** :mod:`clauster.hosted_transport`. A byte cursor is the
offset after the last byte read, so the cursor value of the byte at offset ``k`` is
``k + 1``. Segment ``n + 1`` starts at segment ``n``'s base plus its final size, the keeper
finishes its writes to segment ``n`` before it makes segment ``n + 1``, and it never
deletes a segment while an older one is still on disk. So the kept bytes are one run with
no hole. The rules for a reader:

* Take ``firstSeq`` from the first byte actually read, not from an earlier
  :func:`oldest_offset`: a rotation can delete that segment before the reader opens it.
  A reader whose cursor is below the oldest kept byte reports a gap.
* Once segment ``n + 1`` is listed, segment ``n`` is final. A write can land between the
  reader's end of file and its listing, so a reader that reached the end of segment ``n``
  reads it again up to ``base(n + 1)`` before it moves on.
* The exit is a unit of its own. Once ``state`` is ``exited`` or ``error``, nothing is
  written to the stream again, so ``end_offset + 1`` is free for it. If the keeper is gone
  (its pid no longer matches ``keeper_start_ticks`` / ``keeper_proc_start`` and
  ``boot_id``) while ``state`` is still ``starting`` or ``running``, nothing can write the
  stream either: the exit then sits after the newest segment's last byte, with no code.
  But the agent runs in its own session and gets no parent-death signal, so it can outlive
  a killed keeper and keep running tools with no observer. Before it reports that exit, the
  reader SIGKILLs the agent's process group if ``agent_pid`` still matches
  ``agent_start_ticks`` / ``agent_proc_start`` and ``boot_id``.
* A process the agent started can outlive the agent and the keeper, in the agent's
  process group (its id is ``agent_pid``). The keeper never signals that group after it
  reaped the agent, and that process's output after the exit grace is lost. A stop path
  that must end it signals the group while the agent still runs.

**Writing to** ``stdin``. Open the FIFO with ``O_WRONLY | O_NONBLOCK``: with no reader
the open fails at once with ``ENXIO``, and with no FIFO it fails with ``ENOENT``, and both
mean the agent is gone. A blocking open with no reader waits for ever, and removing the
FIFO does not wake it. Keep the fd non-blocking and handle ``EAGAIN`` when the 64 KiB pipe
is full. A write that fails with ``EPIPE`` means the agent is gone. An ``EAGAIN`` that
does not clear is checked against the sidecar ``state``: a process the agent started can
hold the read end after the agent exits. The keeper does not serialize writes: a writer
must do that per agent (see the transport module docstring), because writes larger than
``PIPE_BUF`` from two writers interleave.

POSIX only. Windows has no FIFO, and a named-pipe keeper is not built: on Windows
:func:`is_supported` is False, and hosted sessions keep the claustrum daemon for 1.7.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import bridge_launch, frozen_bundle, procutil

SIDECAR_NAME = "keeper.json"
STDIN_NAME = "stdin"
STDERR_NAME = "stderr.log"
KEEPER_LOG_NAME = "keeper.log"

#: How many stdout segments the keeper keeps: the newest one, which grows, and the one
#: before it, which is whole. So at least :func:`segment_bytes` of the newest output is
#: always kept once the stream is that long.
KEPT_SEGMENTS = 2

_SEGMENT_RE = re.compile(r"^stdout\.(\d{20})\.log$")
_FILE_MODE = 0o600
_DIR_MODE = 0o700

# How much of the agent's stdout one read takes.
_READ_CHUNK = 65536
# How many reads empty the pipe at the end of the grace below: 16 x 64 KiB is 1 MiB, the
# largest pipe buffer Linux gives an unprivileged process by default.
_FINAL_READS = 16
# How long the keeper still drains stdout after the agent exited, when a process the agent
# started keeps the pipe open. The keeper then reads what is left in the pipe and exits, as
# it must when the agent exits. That process is left running.
_EXIT_DRAIN_GRACE = 2.0
# How long a failing write to the stdout log is retried before the keeper gives up. The
# keeper never drops bytes, because that would make the byte cursor lie: while it retries,
# the agent waits on a full pipe.
_WRITE_RETRY_LIMIT = 30.0
_WRITE_RETRY_INTERVAL = 1.0
# How often the agent's ``stderr.log`` is checked against its size cap.
_STDERR_TRIM_INTERVAL = 5.0
# The signals the keeper passes on to the agent's process group instead of dying of them,
# so the agent's exit is still recorded.
_FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class StreamKeeperError(Exception):
    """The keeper cannot start: the platform, the agent argv or the agent directory is refused."""


def is_supported() -> bool:
    """Whether this platform can run a stream keeper (POSIX only; see the module docstring)."""
    return sys.platform != "win32"


def segment_bytes(max_log_bytes: int) -> int:
    """Return the size at which a new stdout segment starts, for the cap ``max_log_bytes``.

    Half the cap, and at least one byte, so the two kept segments hold about the cap:
    between this and twice this of the newest output, and up to four times this when one
    line is longer than twice this.
    """
    return max(1, max_log_bytes // 2)


def _check_max_log_bytes(max_log_bytes: object) -> str | None:
    """Return why ``max_log_bytes`` is not a usable log cap, or ``None`` when it is."""
    if type(max_log_bytes) is not int or max_log_bytes < 1:
        return "the log size cap must be a positive whole number of bytes"
    return None


def segment_name(base: int) -> str:
    """Return the file name of the stdout segment whose first byte has offset ``base``."""
    return f"stdout.{base:020d}.log"


def log_segments(agent_dir: Path) -> list[tuple[int, Path]]:
    """Return the stdout segments in ``agent_dir`` as ``(base, path)``, oldest first.

    Raises ``OSError`` when the directory cannot be listed. A segment can be deleted
    between this list and a read of it; the reader then lists again.
    """
    found = []
    for name in os.listdir(agent_dir):
        match = _SEGMENT_RE.match(name)
        if match:
            found.append((int(match.group(1)), agent_dir / name))
    return sorted(found)


def oldest_offset(agent_dir: Path) -> int | None:
    """Return the offset of the oldest kept stdout byte, or ``None`` when there is no segment."""
    segments = log_segments(agent_dir)
    return segments[0][0] if segments else None


def read_sidecar(agent_dir: Path) -> dict[str, Any]:
    """Read ``keeper.json``; an absent, partial or invalid file reads as ``{}``."""
    try:
        data = json.loads((agent_dir / SIDECAR_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def check_argv(argv: list[str]) -> str | None:
    """Return why ``argv`` must not be spawned, or ``None`` when it may be.

    The binary must be an absolute path to an executable file. The caller resolves it
    first (:func:`clauster.claude_cli.resolve_binary`); the keeper never searches ``PATH``.
    """
    if not argv:
        return "no agent argv was given"
    binary = argv[0]
    if not os.path.isabs(binary):
        return "the agent binary is not an absolute path"
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        return "the agent binary is not an executable file"
    return None


def _check_agent_dir(agent_dir: Path) -> str | None:
    """Return why ``agent_dir`` is not a private Clauster directory, or ``None``.

    It must be a real directory (not a symlink) owned by this user, with no access for
    the group or others, so no other user can read the agent's output or write its stdin.
    """
    try:
        info = os.lstat(agent_dir)
    except OSError as exc:
        return f"the agent directory cannot be read: {exc}"
    if not stat.S_ISDIR(info.st_mode):
        return "the agent directory is not a directory"
    if info.st_uid != os.geteuid():
        return "the agent directory belongs to another user"
    if stat.S_IMODE(info.st_mode) & 0o077:
        return "the agent directory is open to other users"
    return None


def _unlink_quietly(path: Path) -> None:
    """Remove ``path``; one that is already gone, or cannot be removed, is left as it is."""
    with contextlib.suppress(OSError):
        os.unlink(path)


def _close_quietly(fd: int) -> None:
    """Close ``fd``; a close that reports an error still releases it."""
    with contextlib.suppress(OSError):
        os.close(fd)


def _create_file(path: Path) -> int:
    """Create ``path`` as a new ``0600`` file and return a write-only, append-only fd."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, _FILE_MODE)
    try:
        os.fchmod(fd, _FILE_MODE)  # the umask can only take bits away; make it exact
    except OSError:
        os.close(fd)
        _unlink_quietly(path)  # an empty segment left behind would read as a hole
        raise
    return fd


def _report(message: str) -> None:
    """Print a keeper fault to stderr, which :func:`launch` sends to ``keeper.log``.

    Only Clauster's own text and an exception message go here, never agent output.
    """
    print(f"clauster.stream_keeper: {message}", file=sys.stderr, flush=True)


def _write_sidecar(path: Path, data: dict[str, Any]) -> bool:
    """Write the sidecar atomically as a ``0600`` file; return False (and report) on failure."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), _FILE_MODE)
            fh.write(json.dumps(data))
        os.replace(tmp, path)
    except OSError as exc:
        _report(f"could not write the sidecar: {exc}")
        return False
    return True


def _write_all(fd: int, data: bytes, *, on_written: Callable[[int], None]) -> None:
    """Write all of ``data`` to ``fd``, retrying a failing write before it gives up.

    ``on_written`` gets the size of each successful write at once, so a caller's count
    matches the bytes on disk also when a later write fails. Raises ``OSError`` when writes
    failed for :data:`_WRITE_RETRY_LIMIT` seconds. Bytes are never skipped: a retry starts
    at the first byte that was not written.
    """
    view = memoryview(data)
    failing_since: float | None = None
    while view:
        try:
            written = os.write(fd, view)
        except OSError as exc:
            now = time.monotonic()
            if failing_since is None:
                failing_since = now
                _report(f"a write to the stdout log failed, retrying: {exc}")
            elif now - failing_since >= _WRITE_RETRY_LIMIT:
                raise
            time.sleep(_WRITE_RETRY_INTERVAL)
            continue
        failing_since = None
        on_written(written)
        view = view[written:]


class _SegmentLog:
    """The agent's stdout as size-limited segments named by their first byte's offset."""

    def __init__(self, agent_dir: Path, limit: int) -> None:
        """Create the first segment, ``stdout.<0>.log``, in ``agent_dir``."""
        self._dir = agent_dir
        self._limit = limit
        self._bases = [0]
        self._base = 0
        self._size = 0
        self._line_start = True
        self._rotate_fault = False
        self._fd = _create_file(agent_dir / segment_name(0))

    @property
    def end_offset(self) -> int:
        """Return the size of the whole stdout stream written so far."""
        return self._base + self._size

    def _count(self, written: int) -> None:
        """Add ``written`` bytes to the newest segment's size."""
        self._size += written

    def append(self, data: bytes) -> None:
        """Append ``data`` to the stream, starting a new segment where one is due.

        A segment at or over the limit ends at the next line end. One with no line end
        ends at twice the limit, so no segment grows past that unless a new one cannot be
        made. Raises ``OSError`` when a write fails for good (:func:`_write_all`).
        """
        while data:
            if self._size >= self._limit and (self._line_start or self._size >= 2 * self._limit):
                self._rotate()
            if self._size < self._limit:  # fill the segment up to the limit
                part = data[: self._limit - self._size]
            else:  # past the limit and inside a line: end the line here
                room = 2 * self._limit - self._size
                # No room left only when a new segment could not be made: then write it all.
                part = data[:room] if room > 0 else data
                newline = part.find(b"\n")
                if newline != -1:
                    part = part[: newline + 1]
            _write_all(self._fd, part, on_written=self._count)
            self._line_start = part.endswith(b"\n")
            data = data[len(part) :]

    def _rotate(self) -> None:
        """Start a new segment, then delete the oldest segments past :data:`KEPT_SEGMENTS`.

        A new segment that cannot be made is reported once, and the current one grows
        instead: its bytes stay in order, so the cursor stays true. Deletes go oldest
        first and stop at the first one that fails, so a newer segment is never deleted
        while an older one is still on disk, and the kept run never gets a hole.
        """
        base = self.end_offset
        try:
            fd = _create_file(self._dir / segment_name(base))
        except OSError as exc:
            if not self._rotate_fault:
                self._rotate_fault = True
                _report(f"could not start a new stdout segment: {exc}")
            return
        self._rotate_fault = False
        try:
            os.close(self._fd)
        except OSError as exc:  # the fd is released anyway; its bytes are already written
            _report(f"could not close a stdout segment: {exc}")
        self._fd, self._base, self._size, self._line_start = fd, base, 0, True
        self._bases.append(base)
        while len(self._bases) > KEPT_SEGMENTS:
            try:
                os.unlink(self._dir / segment_name(self._bases[0]))
            except FileNotFoundError:
                pass
            except OSError as exc:
                _report(f"could not delete an old stdout segment: {exc}")
                return
            self._bases.pop(0)

    def close(self) -> None:
        """Close the newest segment."""
        os.close(self._fd)


def _open_stdin_fifo(path: Path) -> tuple[int, int]:
    """Make the ``0600`` stdin FIFO and return ``(read_fd, spare_write_fd)``.

    The read end is opened first and without blocking, so the write end then opens at
    once. The read end is made blocking again before the agent gets it. A FIFO that was
    made but could not be opened is removed, so no writer waits on it.
    """
    os.mkfifo(path, _FILE_MODE)
    try:
        os.chmod(path, _FILE_MODE)
        read_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        _unlink_quietly(path)
        raise
    try:
        write_fd = os.open(path, os.O_WRONLY)
        os.set_blocking(read_fd, True)
    except OSError:
        os.close(read_fd)
        _unlink_quietly(path)
        raise
    return read_fd, write_fd


def _stop_agent(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the agent's process group (it leads its own session), else the agent.

    Only while the agent is not reaped: until then its pid, and so its group id, cannot
    name another process.
    """
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill()


class _SignalForwarder:
    """A signal handler that passes a stop signal on to the agent's process group.

    The keeper then keeps draining, and records the agent's exit when it comes. It is
    installed before the agent starts, so a signal in that window does not kill the keeper
    and leave an agent nobody recorded: the signal is kept and passed on by :meth:`attach`.
    A reaped agent is not signalled (see :func:`_stop_agent`).
    """

    def __init__(self) -> None:
        """Start with no agent and no kept signal."""
        self._proc: subprocess.Popen[bytes] | None = None
        self._pending: list[int] = []

    def __call__(self, signum: int, _frame: object) -> None:
        """Pass ``signum`` on to the agent's group, or keep it until there is an agent."""
        if self._proc is None:
            self._pending.append(signum)
        else:
            self._send(signum)

    def attach(self, proc: subprocess.Popen[bytes]) -> None:
        """Forward to ``proc`` from now on, and pass on the signals kept until now."""
        self._proc = proc
        for signum in self._pending:
            self._send(signum)
        self._pending.clear()

    def _send(self, signum: int) -> None:
        """Signal the agent's process group while the agent is not reaped."""
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signum)


def run_keeper(agent_dir: Path, argv: list[str], *, cwd: str | None, max_log_bytes: int) -> int:
    """Run ``argv`` as the agent of ``agent_dir``, keep its stdout, and wait for it to end.

    ``max_log_bytes`` caps the stdout segments (:func:`segment_bytes`) and ``stderr.log``.

    Returns the agent's exit status, or a code above 1 when the keeper could not start it
    or record it. A failure after the sidecar exists is written to it (``state:
    "error"``), also for an error the keeper did not foresee, which it then raises again.
    A failure before that, and every fault, goes to ``keeper.log``. The sidecar can only
    stay at ``starting`` or ``running`` when the keeper is killed or its writes fail; the
    module docstring says how a reader handles that.
    """
    if not is_supported():
        _report("the stream keeper needs POSIX; Windows keeps the claustrum daemon")
        return 2
    problem = _check_agent_dir(agent_dir)
    if problem is not None:
        _report(problem)
        return 2
    sidecar = agent_dir / SIDECAR_NAME
    keeper_proc_start, keeper_start_ticks = procutil.proc_start_pair(os.getpid())
    base: dict[str, Any] = {
        "keeper_pid": os.getpid(),
        "keeper_proc_start": keeper_proc_start,
        "keeper_start_ticks": keeper_start_ticks,
        "boot_id": procutil.proc_boot_id(),
        "agent_pid": None,
        "agent_proc_start": None,
        "agent_start_ticks": None,
        "state": "starting",
        "exit_code": None,
        "end_offset": None,
        "error": None,
    }
    if not _write_sidecar(sidecar, base):
        return 70
    problem = check_argv(argv)
    if problem is not None:
        base.update(state="error", error=problem)
        _write_sidecar(sidecar, base)
        return 2

    fifo_path = agent_dir / STDIN_NAME
    stderr_path = agent_dir / STDERR_NAME
    # A caught signal goes back to the default in the agent at exec, so the agent does not
    # inherit this handler.
    forwarder = _SignalForwarder()
    for signum in _FORWARDED_SIGNALS:
        signal.signal(signum, forwarder)
    try:
        # `on_failure` undoes a start that did not finish; `spawned` closes the fds that
        # only the agent keeps, whether the start finished or not.
        with contextlib.ExitStack() as on_failure:
            fifo_read, fifo_write = _open_stdin_fifo(fifo_path)
            on_failure.callback(_unlink_quietly, fifo_path)
            on_failure.callback(os.close, fifo_write)
            with contextlib.ExitStack() as spawned:
                spawned.callback(_close_quietly, fifo_read)
                log = _SegmentLog(agent_dir, segment_bytes(max_log_bytes))
                on_failure.callback(log.close)
                os.close(_create_file(stderr_path))  # a new 0600 file, which the helper opens
                stderr_fd = bridge_launch.open_capture_fd(stderr_path)
                spawned.callback(_close_quietly, stderr_fd)
                out_read, out_write = os.pipe()
                on_failure.callback(os.close, out_read)
                spawned.callback(_close_quietly, out_write)
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    stdin=fifo_read,
                    stdout=out_write,
                    stderr=stderr_fd,
                    # Scrub Clauster secrets at the layer that spawns the agent, however
                    # the keeper was launched (the launcher scrubs too).
                    env=procutil.child_env(),
                    start_new_session=True,
                    close_fds=True,
                )
            on_failure.pop_all()
    except OSError as exc:
        base.update(state="error", error=f"could not start the agent: {exc}")
        _write_sidecar(sidecar, base)
        return 71

    # After the spawn, because an ignored signal stays ignored across exec: only the keeper
    # ignores a hangup, so it outlives the terminal of whatever started it.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    forwarder.attach(proc)
    base["agent_pid"] = proc.pid
    base["agent_proc_start"], base["agent_start_ticks"] = procutil.proc_start_pair(proc.pid)
    base["state"] = "running"

    def _finish(fault: str | None) -> int:
        """Reap the agent, close what the keeper holds, and publish the final sidecar."""
        rc = proc.wait()
        try:
            log.close()
        except OSError as exc:
            close_fault = f"could not close the agent's output log: {exc}"
            _report(close_fault)
            fault = fault or close_fault
        with contextlib.suppress(OSError):
            os.close(fifo_write)
        _unlink_quietly(fifo_path)
        base.update(
            state="error" if fault else "exited",
            exit_code=rc,
            end_offset=log.end_offset,
            error=fault,
        )
        _write_sidecar(sidecar, base)
        return rc

    if not _write_sidecar(sidecar, base):
        # The agent's pid is on no record, so nothing could stop it later: stop it now.
        _stop_agent(proc)
        os.close(out_read)
        _finish("could not record the agent in the sidecar")
        return 70
    try:
        fault = _drain(
            proc,
            out_read,
            log,
            stderr_path=stderr_path,
            fifo_path=fifo_path,
            max_log_bytes=max_log_bytes,
        )
    except BaseException as exc:
        _stop_agent(proc)
        _finish(f"the keeper stopped on an unexpected {type(exc).__name__}")
        raise
    if fault is not None:
        _report(fault)
        _stop_agent(proc)
    return _finish(fault)


def _read_rest(out_fd: int, log: _SegmentLog) -> None:
    """Read what is left in the pipe now, without waiting, into ``log``.

    The agent exited, so every byte it wrote is already in the pipe buffer, which
    :data:`_FINAL_READS` reads empty. Bytes a process the agent started writes later are
    not waited for.
    """
    os.set_blocking(out_fd, False)
    for _ in range(_FINAL_READS):
        try:
            chunk = os.read(out_fd, _READ_CHUNK)
        except BlockingIOError:
            return
        if not chunk:
            return
        log.append(chunk)


def _drain(
    proc: subprocess.Popen[bytes],
    out_fd: int,
    log: _SegmentLog,
    *,
    stderr_path: Path,
    fifo_path: Path,
    max_log_bytes: int,
) -> str | None:
    """Copy the agent's stdout (``out_fd``) into ``log`` until the agent ends; return a fault.

    Ends when the agent exited and stdout reached end of file, or :data:`_EXIT_DRAIN_GRACE`
    after the agent exited when a process it started still holds the pipe. Removes the
    FIFO as soon as the exit is seen. Keeps capping ``stderr.log`` at ``max_log_bytes``
    until the end, also after an early end of file on stdout. ``poll()``, not ``select()``,
    so a large fd number cannot fail it (see :func:`clauster.pty_keeper.run_keeper`).
    Closes ``out_fd``. Returns ``None`` when the stream ended without a fault.
    """
    poller = select.poll()
    poller.register(out_fd, select.POLLIN)
    stdout_open = True
    # In the binary the keeper is a one-file instance of its own; keep its unpack dir out
    # of an age-based temp cleanup, as the pty keeper does (#1663). Inert off the binary.
    bundle_guard = frozen_bundle.BundleGuard(frozen_bundle.unpack_dir())
    next_stamp = time.monotonic() + frozen_bundle.REFRESH_INTERVAL_SECONDS
    next_trim = time.monotonic() + _STDERR_TRIM_INTERVAL
    trim_fault = False
    exited_at: float | None = None
    try:
        while True:
            # With stdout closed the poller has no fd and this only waits.
            if poller.poll(500) and stdout_open:
                chunk = os.read(out_fd, _READ_CHUNK)
                if chunk:
                    log.append(chunk)
                else:
                    poller.unregister(out_fd)
                    stdout_open = False
            now = time.monotonic()
            if proc.poll() is not None:
                if exited_at is None:
                    exited_at = now
                    _unlink_quietly(fifo_path)
                if not stdout_open:
                    return None
                if now - exited_at >= _EXIT_DRAIN_GRACE:
                    _read_rest(out_fd, log)
                    return None
            if now >= next_trim:
                next_trim = now + _STDERR_TRIM_INTERVAL
                try:
                    bridge_launch.trim_capture_log(stderr_path, max_bytes=max_log_bytes)
                    trim_fault = False
                except OSError as exc:
                    if not trim_fault:  # once per run of failures, not every 5 s
                        trim_fault = True
                        _report(f"could not cap stderr.log: {exc}")
            if bundle_guard.root is not None and now >= next_stamp:
                bundle_guard.refresh()
                next_stamp = now + frozen_bundle.REFRESH_INTERVAL_SECONDS
    except OSError as exc:
        return f"could not keep the agent's output: {exc}"
    finally:
        os.close(out_fd)


def keeper_command(
    agent_dir: Path, argv: list[str], *, cwd: Path, max_log_bytes: int
) -> list[str]:
    """Return the argv that runs a stream keeper for ``argv``.

    Source: ``<python> -P -m clauster.stream_keeper …``: ``-P`` keeps the working
    directory off ``sys.path``. A frozen binary cannot use ``-m``,
    so it runs itself with :data:`~clauster.procutil.STREAM_KEEPER_SUBCOMMAND`, which
    :func:`clauster.__main__.main` routes here.
    """
    if getattr(sys, "frozen", False):
        launcher = [sys.executable, procutil.STREAM_KEEPER_SUBCOMMAND]
    else:
        launcher = [sys.executable, "-P", "-m", "clauster.stream_keeper"]
    return [
        *launcher,
        "--dir",
        str(agent_dir),
        "--cwd",
        str(cwd),
        "--max-log-bytes",
        str(max_log_bytes),
        "--",
        *argv,
    ]


def launch(
    agent_dir: Path,
    argv: list[str],
    *,
    cwd: Path,
    env_overlay: dict[str, str] | None,
    max_log_bytes: int,
) -> subprocess.Popen[bytes]:
    """Make ``agent_dir`` and start a detached stream keeper that runs ``argv`` in it.

    ``agent_dir`` must not exist; its parent must be a Clauster-owned directory. It is made
    ``0700``. The keeper runs in a new session, so it and its agent outlive the caller.
    ``env_overlay`` goes through :func:`clauster.procutil.keeper_launch_env`, which
    scrubs Clauster secrets. ``max_log_bytes`` is the size cap of the agent's logs: the
    caller passes ``logs.stderr_log_max_size_mb`` in bytes. The caller reaps the returned
    process. In the binary it is the one-file bootloader, and the keeper's own pid is the
    one in ``keeper.json``.

    The keeper's working directory is ``agent_dir``, and only the agent runs in ``cwd``:
    ``python -m`` puts the working directory first on ``sys.path``, so a project file
    such as ``json.py`` would otherwise run inside the keeper (``-P`` also keeps it off).

    Raises :class:`StreamKeeperError` on Windows, for an argv :func:`check_argv` refuses,
    or for a cap that is not a positive int, all before anything is made. Raises
    ``OSError`` when the directory, the log or the process cannot be made.
    """
    if not is_supported():
        raise StreamKeeperError("the stream keeper needs POSIX; Windows keeps claustrum")
    problem = check_argv(argv)
    if problem is not None:
        raise StreamKeeperError(problem)
    problem = _check_max_log_bytes(max_log_bytes)
    if problem is not None:
        raise StreamKeeperError(problem)
    agent_dir = Path(os.path.abspath(agent_dir))
    cwd = Path(os.path.abspath(cwd))  # the keeper runs elsewhere, so a relative cwd would move
    agent_dir.mkdir(mode=_DIR_MODE)
    os.chmod(agent_dir, _DIR_MODE)
    log_fd = _create_file(agent_dir / KEEPER_LOG_NAME)
    try:
        return subprocess.Popen(
            keeper_command(agent_dir, argv, cwd=cwd, max_log_bytes=max_log_bytes),
            cwd=str(agent_dir),
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=procutil.keeper_launch_env(env_overlay),
            start_new_session=True,
        )
    finally:
        os.close(log_fd)


def _positive_int(text: str) -> int:
    """Parse ``--max-log-bytes``; argparse turns the ``ValueError`` into a usage error."""
    value = int(text)
    if _check_max_log_bytes(value) is not None:
        raise ValueError(text)
    return value


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m clauster.stream_keeper --dir D --max-log-bytes N -- …``."""
    parser = argparse.ArgumentParser(prog="clauster.stream_keeper", description=__doc__)
    parser.add_argument("--dir", required=True, type=Path, help="the agent directory")
    parser.add_argument("--cwd", default=None, help="working directory for the agent")
    parser.add_argument(
        "--max-log-bytes",
        required=True,
        type=_positive_int,
        help="size cap of the agent's stdout segments and stderr.log, in bytes",
    )
    parser.add_argument(
        "agent_argv", nargs=argparse.REMAINDER, help="the agent command line, after `--`"
    )
    ns = parser.parse_args(argv)
    agent_argv = ns.agent_argv
    if agent_argv and agent_argv[0] == "--":
        agent_argv = agent_argv[1:]
    if not agent_argv:
        parser.error("no agent argv given after `--`")
    return run_keeper(ns.dir, agent_argv, cwd=ns.cwd, max_log_bytes=ns.max_log_bytes)


if __name__ == "__main__":  # pragma: no cover — run through a subprocess in the tests
    sys.exit(main())
