"""Config-only launch/argv helpers for the standard and pty bridges (part of #1157).

:class:`BridgeLaunch` is the first collaborator extracted from
:class:`~clauster.runner.SessionRunner` (issue #1157). It builds the two bridge
argvs and launches the detached bridge / keeper subprocesses. It reads
configuration and paths ONLY — it owns no bridge registry and no locks, so
``SessionRunner`` keeps sole ownership of those. Its one piece of mutable state
is ``_log_seq``, a per-instance monotonic counter guaranteeing unique log stems;
correctness therefore depends on the runner holding EXACTLY ONE ``BridgeLaunch``
(built once in ``SessionRunner.__init__`` as ``self._launch``). Do not construct a
second instance per spawn — a fresh counter restarts at 0 and two same-millisecond
spawns could collide on ``<name>-<ms>-1.log``, which the ``O_EXCL`` pre-create then
fails. The runner delegates the moved methods to the single instance, preserving
the exact public signatures the tests call directly.

The two bridge modes stay separate here exactly as they were on the runner and as
``AGENTS.md`` requires: :meth:`BridgeLaunch._build_cmd` / :meth:`BridgeLaunch._popen`
serve the standard (``claude remote-control`` subcommand) bridge, while
:meth:`BridgeLaunch._build_pty_bridge_argv` / :meth:`BridgeLaunch._keeper_launch_cmd`
/ :meth:`BridgeLaunch._popen_keeper` serve the pty keeper (``claude --remote-control``
flag form). They share no builder — do not unify them.
"""

from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

from . import bridge_scope, procutil, rex_launcher
from .claude_cli import ClaudeNotFound, resolve_binary
from .config import (
    INHERIT_PERMISSION_MODE,
    ClausterConfig,
    PermissionMode,
    SpawnMode,
)

_log = logging.getLogger("clauster.bridge_launch")

#: The scope probe of the current spawn. A context variable because ``asyncio.to_thread`` copies
#: it into the launch worker, so each spawn uses its own result and the worker never probes.
_SCOPE_SUPPORT: ContextVar[bridge_scope.ScopeSupport | None] = ContextVar(
    "clauster_scope_support", default=None
)

#: The size cap of a standard bridge's captured stdout+stderr, its ``.stderr.log`` (TASK-592), is
#: ``logs.stderr_log_max_size_mb`` (TASK-597). The ``claude remote-control`` status screen redraws
#: on stdout for as long as the bridge runs, so without a cap one long-lived bridge wrote hundreds
#: of MB there.
#: How much of the start of the file a trim keeps, cut back to the last full line: the
#: bridge's startup output, which is where a failed start leaves its reason.
STDERR_LOG_KEEP_HEAD_BYTES = 64 * 1024
#: The first line of a capture file that :func:`open_capture_fd` opened. :func:`trim_capture_log`
#: cuts only a file that starts with it: a file another writer holds without append semantics
#: (a bridge an older Clauster started) would grow back to its old size with zeros after a cut.
CAPTURE_HEADER = b"[clauster] stdout and stderr of this bridge (append-only, size-capped)\n"
_TRIM_NOTE_PREFIX = b"[clauster] This log reached its"
#: How much of the start of a bridge debug log a rotation keeps in the live file, cut back to the
#: last full line (TASK-599). The bridge names its environment, session and bridge ids there
#: while it starts, and the bridge-log socket reads this much of the head to learn the ids it
#: masks (``routes.websockets._LOG_HEAD_BYTES``), so a socket opened after a rotation masks the
#: same ids as one opened before it.
DEBUG_LOG_KEEP_HEAD_BYTES = 256 * 1024
_ROTATE_NOTE_PREFIX = b"[clauster] This debug log reached its"
#: Bytes read past the kept head, enough for a whole rotation note and the byte after it.
_NOTE_SLACK = 1024

# Win32 access and creation constants for `_append_fd`. `_winapi` exports only some.
_FILE_APPEND_DATA = 0x0004
_FILE_READ_ATTRIBUTES = 0x0080
_SYNCHRONIZE = 0x00100000
_FILE_SHARE_READ = 0x0001
_FILE_SHARE_WRITE = 0x0002
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x0080


def _append_fd(path: Path, *, create: bool) -> int:
    """Open ``path`` write-only so that every write goes to the end of the file.

    POSIX gets this from ``O_APPEND``, which a child that inherits the descriptor shares. On
    Windows, the C runtime only emulates ``O_APPEND`` in the process that opened the file, so
    the handle is opened with ``FILE_APPEND_DATA`` and without ``FILE_WRITE_DATA``: the OS then
    appends every write, also a child's. ``create`` makes a missing file, and keeps an existing
    one as it is on both OSes; without it a missing file raises ``FileNotFoundError``.
    """
    if sys.platform == "win32":
        import _winapi
        import msvcrt

        handle = _winapi.CreateFile(
            str(path),
            _FILE_APPEND_DATA | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            0,
            _OPEN_ALWAYS if create else _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            0,
        )
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_APPEND)
        except OSError:
            _winapi.CloseHandle(handle)
            raise
    flags = os.O_WRONLY | os.O_APPEND
    if create:
        flags |= os.O_CREAT
    return os.open(path, flags, 0o666)


def open_capture_fd(path: Path) -> int:
    """Open the bridge's ``.stderr.log`` append-only and write :data:`CAPTURE_HEADER` to it.

    :func:`trim_capture_log` cuts the file while the detached bridge still holds it open. Only
    an append-only descriptor then writes after the cut. A plain one keeps writing at its old
    offset, so the file grows back to its old size with a hole or zeros in front. Each spawn has
    a unique log stem, so the file is new. If it were not, the header would land after the old
    content and the trim would leave that file alone, which fails safe.
    """
    fd = _append_fd(path, create=True)
    try:
        if os.write(fd, CAPTURE_HEADER) != len(CAPTURE_HEADER):
            # A short write (disk full) leaves a partial header: fail the spawn cleanly.
            raise OSError("could not write the stderr-log header")
    except OSError:
        os.close(fd)
        raise
    return fd


def trim_capture_log(path: Path, *, max_bytes: int) -> bool:
    """Cut a ``.stderr.log`` over ``max_bytes`` back to its head, and return whether it did.

    Keeps the first full lines up to ``STDERR_LOG_KEEP_HEAD_BYTES``, or the lines before an
    earlier note, and adds a note that output was removed. The bridge appends its new output
    after that (:func:`open_capture_fd`), so the file holds the startup output and the latest
    output. A file that does not start with :data:`CAPTURE_HEADER` is left alone. Raises
    ``OSError`` when the file cannot be read or cut; a missing file raises
    ``FileNotFoundError``.
    """
    if path.stat().st_size <= max_bytes:
        return False
    with path.open("rb") as fh:
        head = fh.read(STDERR_LOG_KEEP_HEAD_BYTES)
    if not head.startswith(CAPTURE_HEADER):
        return False
    # Cut where an earlier trim's note starts, so notes do not stack, or else at a line end,
    # so the kept head ends with no half line, escape, or credential id. (Output the bridge
    # appends between a cut and its note can still leave a short fragment before that note.)
    # The header ends with a line end, so the cut never removes it.
    keep = head.find(_TRIM_NOTE_PREFIX, len(CAPTURE_HEADER))
    if keep == -1:
        keep = head.rfind(b"\n") + 1
    os.truncate(path, keep)
    note = (
        f"{_TRIM_NOTE_PREFIX.decode()} {max_bytes // 1024} KiB limit. "
        "Output between the first lines and this line was removed.\n"
    )
    # No create: a file that retention deleted after the cut stays deleted. Append-only, so
    # the note cannot write over output the bridge appended after the cut.
    fd = _append_fd(path, create=False)
    try:
        os.write(fd, note.encode())
    finally:
        os.close(fd)
    return True


def rotated_log_path(path: Path, n: int) -> Path:
    """Return rotated copy ``n`` of the debug log ``path``: ``<stem>.<n>.log``."""
    return path.with_name(f"{path.stem}.{n}{path.suffix}")


def _drop_rotated_above(path: Path, keep: int) -> None:
    """Delete the rotated copies of ``path`` numbered above ``keep``.

    Also removes copies an earlier, larger ``logs.keep_rotated`` left behind.
    """
    copy_re = re.compile(rf"{re.escape(path.stem)}\.(\d+){re.escape(path.suffix)}")
    for p in path.parent.glob(f"{glob.escape(path.stem)}.*{path.suffix}"):
        m = copy_re.fullmatch(p.name)
        if m and int(m.group(1)) > keep:
            p.unlink(missing_ok=True)


class DebugLogNotAppended(OSError):
    """The bridge writes its debug log without append: a cut in place would leave zeros."""


def _rotation_cut(head: bytes) -> int:
    """Return where a rotation cuts the live log, given its first bytes ``head``.

    ``head`` holds :data:`DEBUG_LOG_KEEP_HEAD_BYTES` plus :data:`_NOTE_SLACK`, so an earlier
    note that starts inside the kept head is seen whole, with the byte after it. The cut is at
    the start of that note, so notes do not stack, or else after the last full line of the
    kept head. Raises :class:`DebugLogNotAppended` when zeros follow that earlier note: the
    writer kept its old offset after the last cut (a ``claude`` that does not append), and a
    further cut would only repeat that.
    """
    if head.startswith(_ROTATE_NOTE_PREFIX):
        at = 0
    else:
        # A note that starts inside the kept head may end past it.
        limit = DEBUG_LOG_KEEP_HEAD_BYTES + len(_ROTATE_NOTE_PREFIX) + 1
        at = head.find(b"\n" + _ROTATE_NOTE_PREFIX, 0, limit) + 1
        if not at:
            return head.rfind(b"\n", 0, DEBUG_LOG_KEEP_HEAD_BYTES) + 1
    note_end = head.find(b"\n", at)
    if note_end != -1 and head[note_end + 1 : note_end + 2] == b"\x00":
        raise DebugLogNotAppended("the bridge does not append to its debug log")
    return at


def partial_copy_path(path: Path) -> Path:
    """Return the name a rotation copies ``path`` to before the copy is complete."""
    return path.with_name(f"{path.stem}.part{path.suffix}")


def _shift_in(path: Path, keep_rotated: int) -> None:
    """Make copy ``0`` of ``path`` its copy ``1``, and keep at most ``keep_rotated`` copies.

    Each copy ``n`` moves to ``n + 1``, after the copies that would pass ``keep_rotated`` are
    deleted. ``keep_rotated`` must be at least ``1``.
    """
    _drop_rotated_above(path, keep_rotated - 1)
    for n in range(keep_rotated - 1, -1, -1):
        try:
            os.replace(rotated_log_path(path, n), rotated_log_path(path, n + 1))
        except FileNotFoundError:
            continue


def rotate_debug_log(path: Path, *, max_bytes: int, keep_rotated: int) -> bool:
    """Rotate a bridge debug log over ``max_bytes``, and return whether it did (TASK-599).

    Copies the whole file to a new ``0600`` copy (it is the verbatim log), first under
    :func:`partial_copy_path` and then, once complete, as copy ``<stem>.0.log``. Then cuts the
    live file back to its first full lines up to :data:`DEBUG_LOG_KEEP_HEAD_BYTES`, or the
    lines before an earlier note, moves each copy ``n`` to ``n + 1`` (so the new copy is
    ``<stem>.1.log``), deletes the copies that would pass ``keep_rotated``, and adds a note.
    ``keep_rotated`` of ``0`` keeps no copy and only cuts.

    No failure costs output that ``keep_rotated`` keeps. A failed copy or cut leaves the live
    log whole and moves no older copy: the partial copy, or the copy the cut did not happen
    for, is deleted. A failed move after the cut leaves the complete copy ``0``, which the next
    rotation moves in first. Only a partial copy is ever deleted as one.

    The live file keeps its inode, so it stays ``0600``. A cut in place works because the
    ``claude`` CLI opens its ``--debug-file`` with ``O_APPEND`` for each write (claude 2.1.336,
    measured with strace), so the bridge writes after the note. A line it writes between the
    end of the copy and the cut is lost. Raises :class:`DebugLogNotAppended` when the log
    shows that its writer does not append, ``OSError`` when a file cannot be read, copied, cut
    or moved, and ``FileNotFoundError`` for a missing log.
    """
    if path.stat().st_size <= max_bytes:
        return False
    copy0 = rotated_log_path(path, 0)
    if keep_rotated and copy0.exists():
        _shift_in(path, keep_rotated)  # a complete copy that a failed move left behind
    part = partial_copy_path(path)
    # O_EXCL after the unlink refuses a file or symlink that appears in between.
    part.unlink(missing_ok=True)
    with path.open("rb") as src:
        head = src.read(DEBUG_LOG_KEEP_HEAD_BYTES + _NOTE_SLACK)
        keep = _rotation_cut(head)
        if keep_rotated:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            try:
                with os.fdopen(os.open(part, flags, 0o600), "wb") as dst:
                    src.seek(0)
                    shutil.copyfileobj(src, dst)
            except BaseException:
                part.unlink(missing_ok=True)
                raise
    if keep_rotated:
        os.replace(part, copy0)
    try:
        os.truncate(path, keep)
    except BaseException:
        # The live log still holds all of it: this copy would only duplicate it later.
        copy0.unlink(missing_ok=True)
        raise
    if keep_rotated:
        _shift_in(path, keep_rotated)
    else:
        _drop_rotated_above(path, -1)
    where = (
        f"was moved to {rotated_log_path(path, 1).name}, which a later rotation renumbers"
        if keep_rotated
        else "was removed"
    )
    note = (
        f"{_ROTATE_NOTE_PREFIX.decode()} {max_bytes // 1024} KiB rotation size. "
        f"Output between the first lines and this line {where}.\n"
    )
    # No create: a log that retention deleted after the cut stays deleted.
    fd = _append_fd(path, create=False)
    try:
        os.write(fd, note.encode())
    finally:
        os.close(fd)
    return True


class BridgeLaunch:
    """Build bridge argv and launch detached bridge/keeper subprocesses (config-only)."""

    def __init__(
        self,
        *,
        config: ClausterConfig,
        binary: str,
        log_dir: Path,
        stderr_path_for: Callable[[Path], Path],
    ) -> None:
        """Bind to config, the configured binary, the log dir, and the stderr-path helper.

        ``stderr_path_for`` is :meth:`SessionRunner._stderr_path_for`, kept on the
        runner (its non-launch callers still use it) and injected here so :meth:`_popen`
        has a single source of truth for the captured-stderr sibling path.
        """
        self._config = config
        self._binary = binary
        self._log_dir = log_dir
        self._stderr_path_for = stderr_path_for
        # Monotonic spawn counter → unique log filenames even for two same-ms spawns.
        self._log_seq = 0

    def _unique_log_path(self, name: str) -> Path:
        """Return a log path unique to this spawn, so no two spawns can share a stem."""
        self._log_dir.mkdir(parents=True, exist_ok=True)
        # Unique per spawn so the parser never reads a previous run's markers — AND so the
        # 0600 O_EXCL pre-create can't FileExistsError. The millisecond timestamp alone
        # collides for two same-project spawns in the same ms (and a retry on it wouldn't
        # advance the clock), so a monotonic per-runner counter guarantees a fresh path
        # every call. _unique_log_path only runs on the event loop, so the bump is safe.
        self._log_seq += 1
        return self._log_dir / f"{name}-{int(time.time() * 1000)}-{self._log_seq}.log"

    def _build_cmd(
        self,
        log_path: Path,
        name: str,
        spawn_mode: SpawnMode,
        permission_mode: PermissionMode,
        *,
        create_session: bool = True,
    ) -> list[str]:
        """Build the `claude remote-control` argv. Pure (no side effects) so it's unit-testable.

        ``name`` becomes ``--name`` verbatim — the caller (:meth:`_spawn_locked`) has
        already resolved it to either the operator's custom bridge name or the
        project name (#780, via :func:`_normalize_custom_name`).

        ``create_session=False`` adds ``--no-create-session-in-dir``, so the bridge does not
        pre-create a session in its folder (Force restart, gated on
        ``instance_defaults.allow_force_restart``). The CLI accepts it in every spawn
        mode; it refuses it only with ``--session-id`` / ``--continue``, which this
        subcommand argv never carries. On claude 2.1.327 the same switch also stops the
        bridge reading or writing ``bridge-pointer.json``, so it never reuses the folder's
        old environment: Force restart archives that environment first.

        It never emits ``--sandbox`` / ``--no-sandbox``: Claude Code 2.1.300 removed both
        from ``claude remote-control`` and exits on either (see
        ``config.SANDBOX_REMOVED_NOTE``). A session is sandboxed by ``sandbox.enabled``
        in a Claude Code settings file, which the bridge reads on its own.
        """
        defaults = self._config.instance_defaults
        cmd = [
            self._binary,
            "remote-control",
            "--name",
            name,
            "--debug-file",
            str(log_path),
            "--spawn",
            spawn_mode,
        ]
        # "inherit" (#1231) is Clauster's own sentinel, never a claude mode string: emit
        # NO --permission-mode at all so the session starts in its own default and carries
        # none of the flag's spawn-time system-prompt effect. Every other value is one of
        # the six real modes, already screened by _validate_spawn_options.
        if permission_mode != INHERIT_PERMISSION_MODE:
            cmd += ["--permission-mode", permission_mode]
        # Brand auto-generated session names when configured. Multi-session modes only
        # (same-dir/worktree) — `session` is single-session, so the prefix is out of scope.
        if defaults.session_name_prefix and spawn_mode in ("same-dir", "worktree"):
            cmd += ["--remote-control-session-name-prefix", defaults.session_name_prefix]
        # --capacity caps concurrent sessions inside a same-dir/worktree bridge; it does
        # not apply to the single-session `session` spawn mode, so don't pass it there.
        if spawn_mode in ("same-dir", "worktree"):
            cmd += ["--capacity", str(defaults.capacity)]
        # Permanent opt-in observability toggle: detailed connection/session logging
        # for the standard bridge (every spawn mode). Gated on config, never
        # unconditional; off by default. The pty bridge is never passed --verbose.
        if defaults.verbose:
            cmd += ["--verbose"]
        if not create_session:
            cmd += ["--no-create-session-in-dir"]
        return cmd

    def _bridge_env_overlay(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Build the config-driven env overlay (``claude.path_append`` / ``claude.env``).

        Returns an ``extra`` mapping for :func:`procutil.child_env`, merging the
        operator's ``claude.env`` and a ``PATH`` extended by ``claude.path_append``
        (plus, when ``claude.node_from_nvm`` is on, nvm's resolved ``default`` node
        bin dir *prepended* so it wins over a distro node — see
        :func:`procutil.resolve_nvm_default_node_bin_dir` and issues #792 / #1018)
        with any caller ``extra`` (e.g. resume-recap flags). Passing
        it through ``child_env`` re-scrubs Clauster secrets, so config can never
        re-introduce a scrubbed credential name.
        """
        claude = self._config.claude
        path_append = list(claude.path_append)
        path_prepend: list[str] = []
        if claude.node_from_nvm:
            # Process-memoized (procutil.cached_…): the resolver shells bash (up to its
            # timeout on a slow $NVM_DIR), so the spawn path and the doctor panel share ONE
            # probe rather than re-shelling per spawn/request (#792, Greptile #803/#859).
            nvm_bin_dir = procutil.cached_nvm_default_node_bin_dir()
            if nvm_bin_dir:
                # PREPEND, not append (#1018): appending landed nvm's dir AFTER the
                # inherited service PATH, so a distro `/usr/bin/node` earlier on PATH
                # shadowed nvm's `default` node — reintroducing the exact resolution
                # failure node_from_nvm exists to fix, now with a WRONG node. The whole
                # point of the knob is to use nvm's node, so it must win.
                path_prepend.append(nvm_bin_dir)
        return procutil.bridge_env_overlay(
            path_append=path_append, path_prepend=path_prepend, env=claude.env, extra=extra
        )

    def rex_bridge_env(self) -> dict[str, str]:
        """Return the whole environment a Rex-launched pty bridge starts with (TASK-636).

        The same scrubbed environment a keeper-launched bridge gets: Clauster's own, minus its
        secrets (and, in the binary, its runtime variables), with the ``claude.path_append``,
        ``claude.node_from_nvm`` and ``claude.env`` overlay on top. The WHOLE environment, not
        only the overlay, because Rex applies a terminal's ``env`` on top of the Rex server's
        environment: with the overlay alone, a bridge would get the Rex server's ``HOME``
        rather than the one Clauster runs with. A variable that only the Rex server has still
        reaches the bridge, so the bridge can see more than a keeper bridge does.
        """
        return procutil.child_env(self._bridge_env_overlay())

    def rex_client(
        self, env: dict[str, str] | None = None, *, timeout: float | None = None
    ) -> rex_launcher.RexClient:
        """Return a :class:`~clauster.rex_launcher.RexClient` for ``rex`` on the bridge's PATH.

        Raises :class:`~clauster.rex_launcher.RexError` when ``rex`` is missing or the platform
        is Windows. ``env`` is :meth:`rex_bridge_env` when the caller already built it.
        Each ``rex`` call runs with Clauster's own scrubbed environment, plus ``REX_SERVER`` and
        ``XDG_RUNTIME_DIR`` when ``claude.env`` sets them: ``rex`` finds the user's server
        socket from them, and a system service often has neither of its own.
        """
        bridge_env = env if env is not None else self.rex_bridge_env()
        call_env = procutil.child_env()
        for name in ("REX_SERVER", "XDG_RUNTIME_DIR"):
            if name in self._config.claude.env:
                call_env[name] = self._config.claude.env[name]
        if timeout is None:
            return rex_launcher.RexClient.resolve(path=bridge_env.get("PATH"), env=call_env)
        return rex_launcher.RexClient.resolve(
            path=bridge_env.get("PATH"), env=call_env, timeout=timeout
        )

    def close_rex_tab(self, session_id: str, block_id: str) -> None:
        """Close a Rex-launched bridge's tab after its stop, if the tab is still there.

        Best-effort and never raising, so it cannot fail a stop that already ended the bridge.
        A failure is logged, and the tab then stays until a person closes it.
        """
        try:
            client = self.rex_client(timeout=rex_launcher.PROBE_TIMEOUT)
            if block_id in client.block_ids(session_id):
                client.close_tab(session_id, block_id)
        except rex_launcher.RexError as exc:
            _log.warning("could not close Rex tab %s after the stop: %s", block_id, exc)

    def rex_tab_closed(self, session_id: str, block_id: str) -> bool:
        """Whether a person closed a Rex-launched bridge's tab (see ``RexClient.tab_closed``)."""
        try:
            client = self.rex_client(timeout=rex_launcher.PROBE_TIMEOUT)
        except rex_launcher.RexError as exc:
            _log.info("could not ask Rex whether tab %s was closed: %s", block_id, exc)
            return False
        return client.tab_closed(session_id, block_id)

    @staticmethod
    def prepare_scope() -> bridge_scope.ScopeSupport:
        """Probe scope support before a launch, in its own cancellable step.

        The probe can take seconds. The launch worker cannot be cancelled once it runs, so a
        probe inside it would let a cancelled spawn still start a bridge with no registry row.
        """
        return bridge_scope.probe_scope_support()

    def scope_problem(self, support: bridge_scope.ScopeSupport) -> str | None:
        """Return why this spawn will have no task limit, or ``None`` when it will have one."""
        try:
            binary = resolve_binary(self._binary)
        except ClaudeNotFound:
            binary = self._binary  # the launch reports this failure itself
        problem = bridge_scope.binary_problem(binary)
        return problem or (None if support.available else support.detail)

    @staticmethod
    def use_scope_support(support: bridge_scope.ScopeSupport) -> None:
        """Give the launch of the current spawn this probe result. Call it on the event loop."""
        _SCOPE_SUPPORT.set(support)

    def _scoped_argv(self, argv: list[str], cwd: Path) -> list[str]:
        """Apply ``bridge_task_limit``, keeping the bridge's own ``XDG_RUNTIME_DIR``."""
        runtime_dir = self._config.claude.env.get(
            "XDG_RUNTIME_DIR", os.environ.get("XDG_RUNTIME_DIR")
        )
        return bridge_scope.scoped_argv(
            argv,
            limit=self._config.instance_defaults.bridge_task_limit,
            project=cwd.name,
            bridge_runtime_dir=runtime_dir,
            support=_SCOPE_SUPPORT.get(),
        )

    def _popen(
        self,
        cwd: Path,
        log_path: Path,
        name: str,
        spawn_mode: SpawnMode,
        permission_mode: PermissionMode,
        debug_path: Path | None = None,
        *,
        create_session: bool = True,
    ) -> subprocess.Popen:
        """Launch the detached bridge subprocess with a resolved binary and scrubbed env."""
        # The bridge writes its --debug-file to `debug_path` (the private raw parse-
        # source when on-disk redaction is on); the captured-stderr sibling stays keyed
        # off the public `log_path`. They coincide when redaction is off.
        cmd = self._build_cmd(
            debug_path or log_path,
            name,
            spawn_mode,
            permission_mode,
            create_session=create_session,
        )
        # Exec the RESOLVED absolute path, not the bare configured name: Windows
        # CreateProcess only auto-appends .exe (never the .cmd/.ps1 shim npm installs
        # for `claude`), so a bare name that the version probe resolves via
        # shutil.which would fail to spawn here. Also pins the binary we validated.
        cmd[0] = resolve_binary(cmd[0])
        cmd = self._scoped_argv(cmd, cwd)
        # Always build the child env from the SCRUBBED base (procutil.child_env)
        # so the bridge — which runs project-controlled code — can never read a
        # Clauster secret (session signing key, password hash) from its own
        # os.environ. When resume-recap is enabled, flag it in the bridge's env:
        # the detached bridge's child sessions inherit this, and the SessionStart
        # hook (wired into ~/.claude/settings.json) acts only when it is set — so
        # the recap never fires for the user's non-Clauster sessions sharing that
        # config. The recap flags overlay AFTER scrubbing, so they are never lost.
        recap_env: dict[str, str] = {}
        if self._config.claude.resume_recap:
            recap_env = {
                "CLAUSTER_RESUME_RECAP": "1",
                "CLAUSTER_RESUME_RECAP_MAX_CHARS": str(self._config.claude.resume_recap_max_chars),
            }
        # Overlay the operator's PATH/env extensions (claude.path_append/claude.env)
        # on top of the recap flags; child_env re-scrubs secrets so config can never
        # re-introduce a scrubbed credential name.
        popen_env = procutil.child_env(self._bridge_env_overlay(recap_env))
        # Capture stdout+stderr to a file so a failed start leaves a diagnosable
        # reason behind (the bridge logs the *why* there, not to --debug-file).
        # The detached child inherits its own dup of the fd, so the parent closes
        # its copy right after spawn; the child keeps writing. Append-only, so the
        # poll loop's size cap can cut the file under the live bridge (TASK-592).
        err_fh = open_capture_fd(self._stderr_path_for(log_path))
        try:
            # Detach the bridge into its own session/group so it survives a clauster
            # restart and a SIGINT to clauster never propagates to it. On Windows,
            # CREATE_NEW_PROCESS_GROUP additionally makes the bridge addressable by a
            # CTRL_BREAK_EVENT for graceful stop (POSIX uses start_new_session); stdin
            # is detached so a wrapping cmd.exe never blocks on an interactive prompt.
            if sys.platform == "win32":
                return subprocess.Popen(
                    cmd,
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=err_fh,
                    stderr=subprocess.STDOUT,
                    env=popen_env,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                )
            return subprocess.Popen(  # pragma: skip-on-win
                cmd,
                cwd=str(cwd),
                stdout=err_fh,
                stderr=subprocess.STDOUT,
                env=popen_env,
                start_new_session=True,
            )
        finally:
            os.close(err_fh)

    def _build_pty_bridge_argv(
        self,
        log_path: Path,
        name: str,
        permission_mode: PermissionMode,
        *,
        resume: bool,
        resume_session_id: str | None = None,
        worktree_name: str | None = None,
    ) -> list[str]:
        """Build the flag-form bridge argv (`claude --remote-control …`). Pure/testable.

        Unlike the subcommand (`_build_cmd`), the flag form is a single interactive
        session — no `--spawn`/`--capacity`. ``--continue`` (on resume) is what makes
        the restarted session restore its prior conversation context.
        ``resume_session_id`` (#303, fresh spawns only — the ``resume`` revive path
        takes precedence and never carries one, enforced upstream) forks an
        operator-picked PAST conversation into this NEW session:
        ``--resume <uuid> --fork-session`` — fork mints a fresh session id, so the
        picked conversation itself is never clobbered (probed on claude 2.1.211).
        ``worktree_name`` (spawn_mode="worktree", #779) adds ``--worktree <name>`` so
        claude runs the session in its own git worktree under
        ``<repo>/.claude/worktrees/<name>`` — a repeated name REUSES that worktree
        (empirically verified), so the same instance's resume (``--continue`` +
        the same name, stable via its instance_id) restores the conversation IN it.
        """
        argv = [
            self._binary,
            "--remote-control",
            name,
            "--debug-file",
            str(log_path),
        ]
        # Same "inherit" sentinel handling as the subcommand form (#1231) — kept here
        # rather than factored out, because the two bridge argvs stay deliberately
        # separate (they share no builder).
        if permission_mode != INHERIT_PERMISSION_MODE:
            argv += ["--permission-mode", permission_mode]
        if worktree_name is not None:
            argv += ["--worktree", worktree_name]
        if resume:
            argv.append("--continue")
        elif resume_session_id is not None:
            argv += ["--resume", resume_session_id, "--fork-session"]
        return argv

    @staticmethod
    def _keeper_launch_cmd(
        sidecar: Path,
        cwd: Path,
        bridge_argv: list[str],
        screen_sidecar: Path | None = None,
        *,
        state_dir: Path,
    ) -> list[str]:
        """Wrap the bridge argv in a PTY-keeper launcher.

        Source/venv: ``<python> -P -m clauster.pty_keeper …``. ``-P`` keeps the working
        directory off the keeper's ``sys.path`` (TASK-616, see :meth:`_popen_keeper`). A
        frozen (PyInstaller) binary can't use ``-m`` — ``sys.executable`` is the clauster
        binary, whose argparse rejects it — so it re-invokes itself with the hidden
        :data:`~clauster.procutil.KEEPER_SUBCOMMAND` (routed in
        :func:`clauster.__main__.main`, mirroring the recap hook). Its bootloader puts only
        the bundle on ``sys.path``, never the working directory.

        ``--state-dir`` is passed so the keeper can add the managed ``<state_dir>/deps``
        directory to its ``sys.path`` before it builds the pyte screen (#1486). The keeper
        is dispatched before the server's own ``add_deps_dir_to_sys_path``, so without this
        a ``clauster deps install pty``'d pyte never loads in the frozen binary's keeper.
        """
        if getattr(sys, "frozen", False):
            launcher = [sys.executable, procutil.KEEPER_SUBCOMMAND]
        else:
            launcher = [sys.executable, "-P", "-m", "clauster.pty_keeper"]
        cmd = [
            *launcher,
            "--sidecar",
            str(sidecar),
            "--cwd",
            str(cwd),
            "--state-dir",
            str(state_dir),
        ]
        if screen_sidecar is not None:
            cmd += ["--screen-sidecar", str(screen_sidecar)]
        cmd += ["--", *bridge_argv]
        return cmd

    def _popen_keeper(
        self,
        cwd: Path,
        sidecar: Path,
        bridge_argv: list[str],
        screen_sidecar: Path | None = None,
        *,
        state_dir: Path,
    ) -> subprocess.Popen:
        """Launch the PTY keeper detached so it outlives a Clauster restart.

        Same detached pattern as the subcommand `_popen` (own session/process group,
        stdout+stderr to a file), plus stdin detached on EVERY platform — `_popen` does
        that only on Windows. The keeper, not Clauster, holds the bridge's terminal, so
        it survives independently and keeps the bridge alive.

        ``state_dir`` is threaded to the keeper so a side-installed ``pyte`` loads (#1486).
        Only the bridge goes into a task-limit scope. The keeper stays outside it, so a
        bridge at its limit cannot take the keeper's PTY down with it.

        The keeper's working directory is the sidecar's directory, and only the bridge runs
        in ``cwd`` (the keeper passes ``--cwd`` to it). ``python -m`` puts the working
        directory first on ``sys.path``, so with the project as the keeper's working
        directory a project file such as ``json.py`` ran inside the keeper (TASK-616). The
        ``-P`` flag keeps it off as well, and a relative ``PYTHONPATH`` entry now resolves in
        a directory clauster owns.
        """
        # The keeper no longer starts in the project, so a relative path would resolve
        # somewhere else. Make each one absolute against this process's directory, which
        # is also where this process reads the sidecar.
        cwd = Path(os.path.abspath(cwd))
        sidecar = Path(os.path.abspath(sidecar))
        if screen_sidecar is not None:
            screen_sidecar = Path(os.path.abspath(screen_sidecar))
        state_dir = Path(os.path.abspath(state_dir))
        keeper_cwd = str(sidecar.parent)
        bridge_argv = self._scoped_argv(bridge_argv, cwd)
        cmd = self._keeper_launch_cmd(
            sidecar, cwd, bridge_argv, screen_sidecar, state_dir=state_dir
        )
        keeper_log = sidecar.with_suffix(".log")  # the keeper's own stdout/stderr
        err_fh = keeper_log.open("wb")
        try:
            # Overlay the operator's PATH/env extensions onto the KEEPER's env: the
            # keeper inherits them into its own os.environ and re-emits them (still
            # secret-scrubbed) when it spawns the bridge via child_env(), so the pty
            # bridge gets the same extended PATH/env as the standard path. In the
            # standalone binary on POSIX the keeper starts as a fresh one-file instance with
            # its own unpack dir, so the returned Popen is its bootloader, not the keeper
            # itself (keeper_launch_env, TASK-503).
            keeper_env = procutil.keeper_launch_env(self._bridge_env_overlay())
            # Detach the keeper so it outlives a Clauster restart. POSIX: its own session
            # (setsid). Windows: DETACHED_PROCESS drops the shared console so a clauster
            # exit / CTRL can't reach it, plus CREATE_NEW_PROCESS_GROUP for a clean group
            # (start_new_session is a POSIX no-op there).
            if sys.platform == "win32":
                return subprocess.Popen(
                    cmd,
                    cwd=keeper_cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=err_fh,
                    stderr=subprocess.STDOUT,
                    env=keeper_env,
                    creationflags=(
                        subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                    ),
                )
            return subprocess.Popen(  # pragma: skip-on-win
                cmd,
                cwd=keeper_cwd,
                stdin=subprocess.DEVNULL,
                stdout=err_fh,
                stderr=subprocess.STDOUT,
                env=keeper_env,
                start_new_session=True,
            )
        finally:
            err_fh.close()
