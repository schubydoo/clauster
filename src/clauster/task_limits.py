"""Read cgroup task-limit counters for ``clauster doctor``, the crash reason and the alert.

The kernel counts every fork that a cgroup's ``pids.max`` refuses, in the ``max`` line of
``pids.events``. That counter is the only record of a short burst, because the task count is
back to normal by the time anyone looks. This module only reads cgroups. Every function
returns ``None`` when the data does not exist, for example on macOS or Windows, so a caller
makes no claim without evidence.

The kernel keeps the counter until the cgroup is recreated, usually at a reboot, so an old
refusal looks the same as a new one. Clauster therefore stores the counters as a baseline in
its own state dir when it stops cleanly, and doctor compares the counter with it. A baseline
that is missing, unreadable, or from another cgroup is no baseline, so doctor shows every
refusal again.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from . import atomicio, bridge_scope

try:
    import fcntl  # POSIX only; the baseline is a Linux feature.
except ImportError:
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_ROOT = Path("/proc")
BASELINE_FILE = "task-limit-baseline.json"
_LOCK_FILE = "task-limit-baseline.lock"


@dataclass(frozen=True)
class TaskEventCount:
    """The refused-fork counters of one live bridge's cgroup and of its parent."""

    pid: int
    cgroup: Path
    own: int
    parent: int | None


def refused_forks(cgroup: Path) -> int | None:
    """Return the ``max`` counter of ``pids.events``, or ``None`` when it cannot be read."""
    try:
        text = (cgroup / "pids.events").read_text(encoding="ascii")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "max" and parts[1].isascii() and parts[1].isdigit():
            return int(parts[1])
    return None


def cgroup_path(relative: str) -> Path | None:
    """Return the sysfs folder of a cgroup path, refusing one outside the cgroup root."""
    if not relative.startswith("/") or ".." in PurePosixPath(relative).parts:
        return None
    return _CGROUP_ROOT / relative.lstrip("/")


def cgroup_of(pid: int) -> Path | None:
    """Return the cgroup v2 folder of ``pid``, or ``None`` when the process has none."""
    try:
        text = (_PROC_ROOT / str(pid) / "cgroup").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        if line.startswith("0::"):
            return cgroup_path(line[3:])
    return None


def snapshot(pid: int) -> TaskEventCount | None:
    """Record the counters of a live bridge, as the baseline for a later crash."""
    cgroup = cgroup_of(pid)
    if cgroup is None:
        return None
    own = refused_forks(cgroup)
    if own is None:
        return None
    return TaskEventCount(pid, cgroup, own, refused_forks(cgroup.parent))


def crash_note(base: TaskEventCount) -> str | None:
    """Return the reason text when a limit refused forks after ``base`` was taken.

    The bridge's own cgroup gives a "likely" cause: a rise shows that its limit was hit near
    the crash, but does not prove the cause. A scope disappears when its last process exits,
    and then only the parent slice has a count. That count includes sibling scopes, so the
    text says only that the limit can belong to this bridge or to another one.
    """
    now = refused_forks(base.cgroup)
    if now is not None:
        refused = now - base.own
        ending = "shortly before this bridge exited. This is the likely cause."
    else:
        parent = refused_forks(base.cgroup.parent)
        if parent is None or base.parent is None:
            return None
        refused = parent - base.parent
        ending = (
            "shortly before this bridge exited. The limit can belong to this bridge or to "
            "another bridge, so this is a possible cause."
        )
    if refused <= 0:
        return None
    return (
        f"A task limit refused {refused} new process or thread "
        f"start{'' if refused == 1 else 's'} {ending}"
    )


def running_refusals(before: TaskEventCount, now: TaskEventCount) -> int:
    """Return the forks that the scope of a running bridge refused between two snapshots.

    Only a bridge in its own scope under the bridge slice counts. An unscoped bridge shares
    the service cgroup with Clauster and every other unscoped bridge, so a rise there does
    not belong to this bridge. A different pid or cgroup is another process, so it gives 0.
    """
    if (
        before.pid != now.pid
        or before.cgroup != now.cgroup
        or now.cgroup.parent.name != bridge_scope.BRIDGE_SLICE
    ):
        return 0
    return max(now.own - before.own, 0)


def running_note(refused: int) -> str:
    """Return the card text for ``refused`` forks that a limit refused while the bridge ran."""
    return (
        f"A task limit refused {refused} new process or thread "
        f"start{'' if refused == 1 else 's'} while this bridge was running. "
        "The bridge or its sessions can fail."
    )


def bridge_slice() -> Path:  # pragma: skip-on-win
    """Return the sysfs folder of the slice that holds every bridge scope of this user."""
    uid = bridge_scope._uid()
    return (
        _CGROUP_ROOT
        / "user.slice"
        / f"user-{uid}.slice"
        / f"user@{uid}.service"
        / bridge_scope.BRIDGE_SLICE
    )


def bridge_slice_refused() -> int | None:  # pragma: skip-on-win
    """Return the refused forks of all bridge scopes, which outlive any single scope."""
    return refused_forks(bridge_slice())


@dataclass(frozen=True)
class Baseline:
    """The refused-fork counter of one cgroup when Clauster stored it, and that time."""

    count: int
    taken_at: datetime


def _identity(cgroup: Path) -> str | None:
    """Return a value that changes when ``cgroup`` is recreated, or ``None`` when unreadable.

    Each new cgroup folder gets a new inode number during one boot. The boot id separates two
    boots, because a number can come back after a reboot.
    """
    try:
        boot = (_PROC_ROOT / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="ascii")
        inode = cgroup.stat().st_ino
    except (OSError, ValueError):
        return None
    boot = boot.strip()
    return f"{boot}:{inode}" if boot else None


def own_cgroups() -> list[Path]:
    """Return the cgroups whose counters doctor reports: this process's and the bridge slice."""
    if not sys.platform.startswith("linux"):
        return []
    own = cgroup_of(os.getpid())
    return [own, bridge_slice()] if own is not None else [bridge_slice()]


def _baseline_path(state_dir: Path) -> Path:
    """Return the baseline file in ``state_dir``.

    The model's default ``~/.clauster`` is not expanded by its validator, so expand here, as
    the database code does. Otherwise the file would land in the current directory.
    """
    return state_dir.expanduser() / BASELINE_FILE


def record_baselines(state_dir: Path, cgroups: Iterable[Path], *, now: datetime) -> None:
    """Store the current counter of each readable cgroup as the baseline that doctor uses.

    The file replaces the older one atomically. A failed write logs and keeps the older file,
    and an older baseline can only show more refusals, never fewer.
    """
    entries: dict[str, dict[str, object]] = {}
    for cgroup in cgroups:
        count = refused_forks(cgroup)
        identity = _identity(cgroup)
        if count is not None and identity is not None:
            entries[cgroup.as_posix()] = {
                "count": count,
                "identity": identity,
                "taken_at": now.isoformat(timespec="seconds"),
            }
    if not entries:
        return
    try:
        atomicio.atomic_write_text(_baseline_path(state_dir), json.dumps(entries, indent=2))
    except OSError as exc:
        logger.warning("could not store the task-limit baseline in %s: %s", state_dir, exc)


class BaselineWriter:
    """The lock that makes this process the only writer of the baseline in a state dir.

    The kernel releases a ``flock`` when the process ends, also after a crash, so a crashed
    writer never blocks the next start.
    """

    def __init__(self, state_dir: Path, fd: int) -> None:
        """Hold ``fd``, an open lock file under ``state_dir`` with an exclusive ``flock``."""
        self.state_dir = state_dir
        self._fd = fd

    def release(self) -> None:
        """Close the lock file, which releases the lock."""
        os.close(self._fd)


def claim_baseline(state_dir: Path) -> BaselineWriter | None:
    """Take the baseline writer lock of ``state_dir``, or return ``None`` when that fails.

    Another Clauster process on the same ``state_dir`` holds the lock while it runs, for
    example the service while someone starts ``clauster run`` with the same config. That
    second process must not write: uvicorn runs its shutdown even when it fails to bind, and
    a write there would hide the refusals of the service.
    """
    if fcntl is None or not sys.platform.startswith("linux"):
        return None
    lock = state_dir.expanduser() / _LOCK_FILE
    try:
        atomicio.ensure_private_dir(lock.parent)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        logger.warning("could not open the task-limit baseline lock %s: %s", lock, exc)
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            logger.warning(
                "another Clauster process writes the task-limit baseline in %s; this one does not",
                state_dir,
            )
        else:
            logger.warning("could not lock the task-limit baseline lock %s: %s", lock, exc)
        return None
    return BaselineWriter(state_dir, fd)


def finish_baselines(writer: BaselineWriter | None, *, store: bool) -> None:
    """Store the counts at a clean Clauster stop when ``store`` is set, then release the lock.

    This is the point where Clauster takes the refusals so far as seen. A crash skips it, so
    the next start keeps the older baseline and still warns. A start never writes, so a host
    without a file warns about the full count until its first clean stop. The caller passes
    ``store=False`` when the server never served, for example when it could not bind its port:
    nobody could see the refusals then.
    """
    if writer is None:
        return
    try:
        if store:
            record_baselines(writer.state_dir, own_cgroups(), now=datetime.now(UTC))
    finally:
        writer.release()


def baseline_for(state_dir: Path, cgroup: Path) -> Baseline | None:
    """Return the stored baseline of ``cgroup``, or ``None`` when there is no usable one.

    A recreated cgroup starts its counter again at 0, so every refusal that it counts is newer
    than any baseline. An unreadable identity is no identity, so it matches nothing.
    """
    try:
        data = json.loads(_baseline_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    entry = data.get(cgroup.as_posix()) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    count, identity, taken_at = entry.get("count"), entry.get("identity"), entry.get("taken_at")
    if type(count) is not int or count < 0 or not isinstance(taken_at, str):
        return None
    current = _identity(cgroup)
    if current is None or identity != current:
        return None
    try:
        taken = datetime.fromisoformat(taken_at)
    except ValueError:
        return None
    return Baseline(count, taken)
