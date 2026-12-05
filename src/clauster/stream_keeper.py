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
  closes it. The keeper removes the FIFO when the agent ends, so a late writer gets an
  error, never a write that blocks for ever.
* ``stdout.<base>.log`` are the segments of the agent's stdout, in order. ``<base>`` is
  the zero-based byte offset of the segment's first byte in the whole stdout stream, as
  20 decimal digits. The keeper appends to the newest segment only. A new segment starts
  when the newest one reaches its size limit (:func:`segment_bytes`) at a line end, so a
  segment starts on a line, unless one line is longer than twice the limit. The keeper
  then deletes the oldest segments and keeps :data:`KEPT_SEGMENTS`. The segment names are
  the record of what is kept: the smallest ``<base>`` (:func:`oldest_offset`) is the
  offset of the oldest kept byte.
* ``stderr.log`` is the agent's stderr, size-capped with the helpers of the bridge
  ``.stderr.log`` (:func:`clauster.bridge_launch.open_capture_fd` and
  :func:`~clauster.bridge_launch.trim_capture_log`). It is not part of the byte cursor.
* ``keeper.json`` is the sidecar: the keeper's and the agent's pids, their start
  identities (:func:`clauster.procutil.proc_start_pair`) and boot id, the state, and, when
  the agent ends, its exit code and ``end_offset``, the size of the whole stdout stream.
* ``keeper.log`` is the keeper's own stdout and stderr, which :func:`launch` opens.

**How this maps to the cursor of** :mod:`clauster.hosted_transport`. A byte cursor is the
offset after the last byte read. The cursor value of the oldest kept byte is
``oldest_offset() + 1``, and that is ``firstSeq``. Segment ``n + 1`` starts at segment
``n``'s base plus its final size, and a segment never grows after a newer one exists, so
the kept bytes are one contiguous run with no hole. When the keeper deleted a segment, a
reader whose cursor is below ``oldest_offset()`` reports a gap. The exit is a unit of its
own: once ``state`` is ``exited`` or ``error`` nothing is written to the stream again, so
``end_offset + 1`` is free for it. The keeper does not serialize writes to ``stdin``: a
writer must do that per agent (see the transport module docstring), because writes
larger than ``PIPE_BUF`` from two writers interleave.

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
# How long the keeper still drains stdout after the agent exited, when a process the agent
# started keeps the pipe open. The keeper then exits, as it must when the agent exits.
_EXIT_DRAIN_GRACE = 2.0
# How long a failing write to the stdout log is retried before the keeper gives up. The
# keeper never drops bytes, because that would make the byte cursor lie: while it retries,
# the agent waits on a full pipe.
_WRITE_RETRY_LIMIT = 30.0
_WRITE_RETRY_INTERVAL = 1.0
# How often the agent's ``stderr.log`` is checked against its size cap.
_STDERR_TRIM_INTERVAL = 5.0


class StreamKeeperError(Exception):
    """The keeper cannot start: the platform, the agent argv or the agent directory is refused."""


def is_supported() -> bool:
    """Whether this platform can run a stream keeper (POSIX only; see the module docstring)."""
    return sys.platform != "win32"


def segment_bytes() -> int:
    """Return the size at which a new stdout segment starts.

    Half the bridge ``.stderr.log`` cap (TASK-592), so the two kept segments hold about
    that cap: between this and twice this of the newest output, and up to four times this
    when one line is longer than twice this.
    """
    return bridge_launch.STDERR_LOG_MAX_BYTES // 2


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


def _create_file(path: Path) -> int:
    """Create ``path`` as a new ``0600`` file and return a write-only, append-only fd."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, _FILE_MODE)
    try:
        os.fchmod(fd, _FILE_MODE)  # the umask can only take bits away; make it exact
    except OSError:
        os.close(fd)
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


def _write_all(fd: int, data: bytes) -> None:
    """Write all of ``data`` to ``fd``, retrying a failing write before it gives up.

    Raises ``OSError`` when writes failed for :data:`_WRITE_RETRY_LIMIT` seconds. Bytes are
    never skipped: a retry starts at the first byte that was not written.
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
            _write_all(self._fd, part)
            self._size += len(part)
            self._line_start = part.endswith(b"\n")
            data = data[len(part) :]

    def _rotate(self) -> None:
        """Start a new segment, then delete the segments past :data:`KEPT_SEGMENTS`.

        A new segment that cannot be made is reported once, and the current one grows
        instead: its bytes stay in order, so the cursor stays true. A segment that cannot
        be deleted stays on disk and stays part of the kept run, so it is still correct.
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
        os.close(self._fd)
        self._fd, self._base, self._size, self._line_start = fd, base, 0, True
        self._bases.append(base)
        while len(self._bases) > KEPT_SEGMENTS:
            old = self._bases.pop(0)
            try:
                os.unlink(self._dir / segment_name(old))
            except FileNotFoundError:
                pass
            except OSError as exc:
                _report(f"could not delete an old stdout segment: {exc}")

    def close(self) -> None:
        """Close the newest segment."""
        os.close(self._fd)


def _open_stdin_fifo(path: Path) -> tuple[int, int]:
    """Make the ``0600`` stdin FIFO and return ``(read_fd, spare_write_fd)``.

    The read end is opened first and without blocking, so the write end then opens at
    once. The read end is made blocking again before the agent gets it.
    """
    os.mkfifo(path, _FILE_MODE)
    os.chmod(path, _FILE_MODE)
    read_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        write_fd = os.open(path, os.O_WRONLY)
        os.set_blocking(read_fd, True)
    except OSError:
        os.close(read_fd)
        raise
    return read_fd, write_fd


def _unlink_quietly(path: Path) -> None:
    """Remove ``path``; one that is already gone, or cannot be removed, is left as it is."""
    with contextlib.suppress(OSError):
        os.unlink(path)


def _stop_agent(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the agent's process group (it leads its own session), else the agent."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill()


def run_keeper(agent_dir: Path, argv: list[str], *, cwd: str | None) -> int:
    """Run ``argv`` as the agent of ``agent_dir``, keep its stdout, and wait for it to end.

    Returns the agent's exit status, or a code above 1 when the keeper could not start it.
    A failure after the sidecar exists is written to it (``state: "error"``), so the
    process that polls it always gets a result; one before that goes to ``keeper.log``.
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
    try:
        # `on_failure` undoes a start that did not finish; `spawned` closes the fds that
        # only the agent keeps, whether the start finished or not.
        with contextlib.ExitStack() as on_failure:
            fifo_read, fifo_write = _open_stdin_fifo(fifo_path)
            on_failure.callback(_unlink_quietly, fifo_path)
            on_failure.callback(os.close, fifo_write)
            with contextlib.ExitStack() as spawned:
                spawned.callback(os.close, fifo_read)
                log = _SegmentLog(agent_dir, segment_bytes())
                on_failure.callback(log.close)
                os.close(_create_file(stderr_path))  # a new 0600 file, which the helper opens
                stderr_fd = bridge_launch.open_capture_fd(stderr_path)
                spawned.callback(os.close, stderr_fd)
                out_read, out_write = os.pipe()
                on_failure.callback(os.close, out_read)
                spawned.callback(os.close, out_write)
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
    base["agent_pid"] = proc.pid
    base["agent_proc_start"], base["agent_start_ticks"] = procutil.proc_start_pair(proc.pid)
    base["state"] = "running"
    _write_sidecar(sidecar, base)

    fault = _drain(proc, out_read, log, stderr_path)
    if fault is not None:
        _report(fault)
        _stop_agent(proc)
    rc = proc.wait()
    log.close()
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


def _drain(
    proc: subprocess.Popen[bytes], out_fd: int, log: _SegmentLog, stderr_path: Path
) -> str | None:
    """Copy the agent's stdout (``out_fd``) into ``log`` until it ends; return a fault.

    Ends at end of file, or :data:`_EXIT_DRAIN_GRACE` after the agent exited when a
    process it started still holds the pipe. ``poll()``, not ``select()``, so a large fd
    number cannot fail it (see :func:`clauster.pty_keeper.run_keeper`). Closes ``out_fd``.
    Returns ``None`` when the stream ended without a fault.
    """
    poller = select.poll()
    poller.register(out_fd, select.POLLIN)
    # In the binary the keeper is a one-file instance of its own; keep its unpack dir out
    # of an age-based temp cleanup, as the pty keeper does (#1663). Inert off the binary.
    bundle_guard = frozen_bundle.BundleGuard(frozen_bundle.unpack_dir())
    next_stamp = time.monotonic() + frozen_bundle.REFRESH_INTERVAL_SECONDS
    next_trim = time.monotonic() + _STDERR_TRIM_INTERVAL
    trim_fault = False
    exited_at: float | None = None
    try:
        while True:
            if poller.poll(500):
                chunk = os.read(out_fd, _READ_CHUNK)
                if not chunk:
                    return None
                log.append(chunk)
            now = time.monotonic()
            if proc.poll() is not None:
                exited_at = now if exited_at is None else exited_at
                if now - exited_at >= _EXIT_DRAIN_GRACE:
                    return None
            if now >= next_trim:
                next_trim = now + _STDERR_TRIM_INTERVAL
                try:
                    bridge_launch.trim_capture_log(stderr_path)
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


def keeper_command(agent_dir: Path, argv: list[str], *, cwd: Path) -> list[str]:
    """Return the argv that runs a stream keeper for ``argv``.

    Source: ``<python> -m clauster.stream_keeper …``. A frozen binary cannot use ``-m``,
    so it runs itself with :data:`~clauster.procutil.STREAM_KEEPER_SUBCOMMAND`, which
    :func:`clauster.__main__.main` routes here.
    """
    if getattr(sys, "frozen", False):
        launcher = [sys.executable, procutil.STREAM_KEEPER_SUBCOMMAND]
    else:
        launcher = [sys.executable, "-m", "clauster.stream_keeper"]
    return [*launcher, "--dir", str(agent_dir), "--cwd", str(cwd), "--", *argv]


def launch(
    agent_dir: Path,
    argv: list[str],
    *,
    cwd: Path,
    env_overlay: dict[str, str] | None,
) -> subprocess.Popen[bytes]:
    """Make ``agent_dir`` and start a detached stream keeper that runs ``argv`` in it.

    ``agent_dir`` must not exist; its parent must be a Clauster-owned directory. It is made
    ``0700``. The keeper runs in a new session, so it and its agent outlive the caller.
    ``env_overlay`` goes through :func:`clauster.procutil.keeper_launch_env`, which
    scrubs Clauster secrets. The caller reaps the returned process. In the binary it is
    the one-file bootloader, and the keeper's own pid is the one in ``keeper.json``.

    Raises :class:`StreamKeeperError` on Windows or for an argv :func:`check_argv`
    refuses, both before anything is made, and ``OSError`` when the directory, the log or
    the process cannot be made.
    """
    if not is_supported():
        raise StreamKeeperError("the stream keeper needs POSIX; Windows keeps claustrum")
    problem = check_argv(argv)
    if problem is not None:
        raise StreamKeeperError(problem)
    agent_dir.mkdir(mode=_DIR_MODE)
    os.chmod(agent_dir, _DIR_MODE)
    log_fd = _create_file(agent_dir / KEEPER_LOG_NAME)
    try:
        return subprocess.Popen(
            keeper_command(agent_dir, argv, cwd=cwd),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=procutil.keeper_launch_env(env_overlay),
            start_new_session=True,
        )
    finally:
        os.close(log_fd)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m clauster.stream_keeper --dir D -- <agent argv>``."""
    parser = argparse.ArgumentParser(prog="clauster.stream_keeper", description=__doc__)
    parser.add_argument("--dir", required=True, type=Path, help="the agent directory")
    parser.add_argument("--cwd", default=None, help="working directory for the agent")
    parser.add_argument(
        "agent_argv", nargs=argparse.REMAINDER, help="the agent command line, after `--`"
    )
    ns = parser.parse_args(argv)
    agent_argv = ns.agent_argv
    if agent_argv and agent_argv[0] == "--":
        agent_argv = agent_argv[1:]
    if not agent_argv:
        parser.error("no agent argv given after `--`")
    return run_keeper(ns.dir, agent_argv, cwd=ns.cwd)


if __name__ == "__main__":  # pragma: no cover — run through a subprocess in the tests
    sys.exit(main())
