"""Tests for stream keeper retention (TASK-611.5 AC 5): ended agent folders go after a while.

:func:`clauster.keeper_transport.prune_ended_agents` removes the folder of an agent whose
keeper recorded the end long enough ago, and keeps everything it cannot prove ended: a live
agent (the start-identity gate), an unreadable record, a pid with no identity. It never
follows a symlink and acts only inside a private root. POSIX only, like the keeper; the
Windows refusal is tested on every OS by patching :func:`clauster.stream_keeper.is_supported`.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from fastapi.testclient import TestClient

from clauster import keeper_transport, procutil, stream_keeper
from clauster.app import create_app
from clauster.config import load_config
from clauster.hosted import HostedTransportError
from clauster.keeper_transport import prune_ended_agents
from clauster.models import InstanceStatus

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="stream keeper is POSIX-only")

_DAY = 86400.0
_OLD = time.time() - 10 * _DAY


@pytest.fixture
def dead_pid() -> int:
    """A pid whose process ran and was reaped, so nothing runs under it now."""
    return _reaped_pid()


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen]:
    """A live process whose cmdline passes the hosted-agent gate."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "claude", "stream-json"],
        start_new_session=True,
    )
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "stream-keeper"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    return root


def _ended_record(dead_pid: int, **over: Any) -> dict[str, Any]:
    record = {
        "state": "exited",
        "exit_code": 0,
        "end_offset": 10,
        "keeper_pid": dead_pid,
        "keeper_proc_start": 1.0,
        "keeper_start_ticks": 1,
        "agent_pid": dead_pid,
        "agent_proc_start": 1.0,
        "agent_start_ticks": 1,
    }
    record.update(over)
    return record


def _age(agent_dir: Path, mtime: float = _OLD) -> None:
    """Set the mtime of every entry in ``agent_dir`` and of the folder, never following links."""
    for entry in agent_dir.iterdir():
        os.utime(entry, (mtime, mtime), follow_symlinks=False)
    os.utime(agent_dir, (mtime, mtime))


def _agent(root: Path, name: str, record: dict[str, Any] | None, *, mtime: float = _OLD) -> Path:
    agent_dir = root / name
    agent_dir.mkdir(mode=0o700)
    os.chmod(agent_dir, 0o700)
    (agent_dir / "stdout.0.log").write_bytes(b"unredacted output\n")
    if record is not None:
        (agent_dir / stream_keeper.SIDECAR_NAME).write_bytes(json.dumps(record).encode())
    _age(agent_dir, mtime)
    return agent_dir


def _reaped_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@posix_only
def test_an_ended_folder_goes_only_after_the_age(tmp_path, dead_pid):
    root = _root(tmp_path)
    old = _agent(root, "old", _ended_record(dead_pid))
    recent = _agent(root, "recent", _ended_record(dead_pid), mtime=time.time())
    errored = _agent(root, "errored", _ended_record(dead_pid, state="error"))
    assert prune_ended_agents(root, protected=(), max_age_seconds=7 * _DAY) == 2
    assert not old.exists() and not errored.exists()
    assert recent.is_dir()
    # The bound is the age: the recent folder goes once it is older than the limit.
    assert (
        prune_ended_agents(
            root, protected=(), max_age_seconds=7 * _DAY, now=time.time() + 8 * _DAY
        )
        == 1
    )
    assert not recent.exists()


@posix_only
@pytest.mark.parametrize("state", ["unknown", None])
def test_a_folder_whose_record_says_no_known_state_is_kept(tmp_path, dead_pid, state):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid, state=state))
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
@pytest.mark.parametrize("state", ["starting", "running"])
def test_a_keeper_that_died_mid_run_has_its_folder_removed(tmp_path, dead_pid, state):
    # A reboot or an OOM kill: the record never said "exited". Both pids are proven gone.
    root = _root(tmp_path)
    died = _agent(root, "died", _ended_record(dead_pid, state=state))
    # Without a keeper pid nothing proves that the keeper is gone, so the folder stays.
    unknown = _agent(
        root,
        "nokeeper",
        _ended_record(dead_pid, state=state, keeper_pid=None),
    )
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1
    assert not died.exists()
    assert unknown.is_dir()


@posix_only
def test_a_protected_folder_is_kept_whatever_its_age(tmp_path, dead_pid):
    # A hosted row that has not read its agent's end yet still needs the folder.
    root = _root(tmp_path)
    agent_dir = _agent(root, "row1", _ended_record(dead_pid))
    assert prune_ended_agents(root, protected={"row1"}, max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    assert prune_ended_agents(root, protected={"other"}, max_age_seconds=_DAY) == 1  # control
    assert not agent_dir.exists()


@posix_only
def test_a_new_file_in_the_folder_restarts_the_age(tmp_path, dead_pid):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))
    fresh = agent_dir / "stdout.1.log"
    fresh.write_bytes(b"late output\n")
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    _age(agent_dir)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control


@posix_only
def test_a_write_to_an_old_file_restarts_the_age(tmp_path, dead_pid):
    # An append changes the file's mtime but not the folder's.
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))
    with (agent_dir / "stdout.0.log").open("ab") as log:
        log.write(b"more\n")
    assert os.lstat(agent_dir).st_mtime == pytest.approx(_OLD)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
def test_a_live_agent_keeps_its_folder_until_it_is_gone(tmp_path, dead_pid, sleeper):
    # The same start-identity gate as the transport's kill. A record that says "exited"
    # while its agent still runs as recorded is kept.
    root = _root(tmp_path)
    proc_start, ticks = procutil.proc_start_pair(sleeper.pid)
    record = _ended_record(
        dead_pid,
        agent_pid=sleeper.pid,
        agent_proc_start=proc_start,
        agent_start_ticks=ticks,
        boot_id=procutil.proc_boot_id(),
    )
    agent_dir = _agent(root, "live", record)
    assert keeper_transport.live_agent_pid(record) == sleeper.pid  # the gate sees it live
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    sleeper.kill()
    sleeper.wait()
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control
    assert not agent_dir.exists()


@posix_only
@pytest.mark.parametrize("state", ["exited", "running"])
def test_a_live_keeper_keeps_its_folder(tmp_path, dead_pid, monkeypatch, state):
    # Only the keeper's pid answers live, so only the keeper check can keep the folder.
    keeper_pid = _reaped_pid()
    assert keeper_pid != dead_pid
    root = _root(tmp_path)
    agent_dir = _agent(root, "k1", _ended_record(dead_pid, state=state, keeper_pid=keeper_pid))
    real = procutil.hosted_agent_gone
    monkeypatch.setattr(
        procutil,
        "hosted_agent_gone",
        lambda pid, *a, **k: pid != keeper_pid and real(pid, *a, **k),
    )
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    monkeypatch.setattr(procutil, "hosted_agent_gone", real)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control


@posix_only
def test_a_process_that_cannot_be_inspected_is_not_proven_gone(tmp_path, monkeypatch):
    # "Not provably live" is not "gone": an AccessDenied keeps the folder (fail closed).

    root = _root(tmp_path)
    agent_dir = _agent(root, "denied", _ended_record(os.getpid()))

    def _denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(procutil.psutil, "Process", _denied)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
def test_a_reboot_since_the_record_proves_both_gone(tmp_path, monkeypatch):
    # Our own pid answers "live" to every other check, so only the boot id can remove it.
    root = _root(tmp_path)
    proc_start, ticks = procutil.proc_start_pair(os.getpid())
    me = {"proc_start": proc_start, "start_ticks": ticks}
    record = _ended_record(
        os.getpid(),
        boot_id="boot-before",
        **{f"{side}_{key}": value for side in ("agent", "keeper") for key, value in me.items()},
    )
    agent_dir = _agent(root, "rebooted", record)
    monkeypatch.setattr(procutil, "proc_boot_id", lambda: "boot-before")
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0  # same boot
    monkeypatch.setattr(procutil, "proc_boot_id", lambda: None)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0  # unknown now
    monkeypatch.setattr(procutil, "proc_boot_id", lambda: "boot-after")
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1
    assert not agent_dir.exists()


@posix_only
def test_a_root_of_another_user_or_without_a_uid_is_left_alone(tmp_path, dead_pid, monkeypatch):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))
    real = os.geteuid
    monkeypatch.setattr(keeper_transport.os, "geteuid", lambda: real() + 1)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    monkeypatch.delattr(keeper_transport.os, "geteuid")
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    monkeypatch.undo()
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control


@posix_only
@pytest.mark.parametrize("prefix", ["agent", "keeper"])
def test_a_pid_without_a_start_identity_is_unknown_and_kept(tmp_path, dead_pid, prefix):
    root = _root(tmp_path)
    record = _ended_record(
        dead_pid, **{f"{prefix}_proc_start": None, f"{prefix}_start_ticks": None}
    )
    agent_dir = _agent(root, "noid", record)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
@pytest.mark.parametrize("prefix", ["agent", "keeper"])
@pytest.mark.parametrize("pid", ["4242", 4242.5, True])
def test_a_pid_that_is_not_a_whole_number_is_kept(tmp_path, dead_pid, prefix, pid):
    root = _root(tmp_path)
    agent_dir = _agent(root, "badpid", _ended_record(dead_pid, **{f"{prefix}_pid": pid}))
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
def test_a_record_with_no_pids_names_no_process(tmp_path):
    # A keeper fault before the agent started: nothing can run, so the folder goes.
    root = _root(tmp_path)
    agent_dir = _agent(root, "nopid", {"state": "error"})
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1
    assert not agent_dir.exists()


@posix_only
def test_an_unreadable_or_missing_record_keeps_the_folder(tmp_path, dead_pid, caplog):
    root = _root(tmp_path)
    missing = _agent(root, "missing", None)
    broken = _agent(root, "broken", None)
    (broken / stream_keeper.SIDECAR_NAME).write_bytes(b"{not json")
    _age(broken)
    listed = _agent(root, "listed", None)
    (listed / stream_keeper.SIDECAR_NAME).write_bytes(b"[1, 2]")
    _age(listed)
    with caplog.at_level(logging.WARNING, logger="clauster.keeper_transport"):
        assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert missing.is_dir() and broken.is_dir() and listed.is_dir()
    assert "kept broken" in caplog.text
    assert str(tmp_path) not in caplog.text  # names, never paths


@posix_only
def test_a_symlink_is_never_followed_or_removed(tmp_path, dead_pid):
    root = _root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _agent(outside, "victim", _ended_record(dead_pid))
    (root / "link").symlink_to(target, target_is_directory=True)
    # A record that is a symlink to an old ended record is not read either.
    agent_dir = _agent(root, "linked-record", None)
    (agent_dir / stream_keeper.SIDECAR_NAME).symlink_to(target / stream_keeper.SIDECAR_NAME)
    _age(agent_dir)  # the link itself is old too, so only the symlink rule keeps the folder
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert (root / "link").is_symlink() and target.is_dir() and agent_dir.is_dir()


@posix_only
def test_only_process_id_names_are_looked_at(tmp_path, dead_pid):
    root = _root(tmp_path)
    hidden = _agent(root, ".hidden", _ended_record(dead_pid))
    spaced = _agent(root, "a b", _ended_record(dead_pid))
    (root / "notes.txt").write_bytes(b"x")
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert hidden.is_dir() and spaced.is_dir() and (root / "notes.txt").is_file()


@posix_only
def test_a_root_that_is_not_private_or_is_a_symlink_is_left_alone(tmp_path, dead_pid, caplog):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))
    os.chmod(root, 0o755)  # noqa: S103 - the case under test
    with caplog.at_level(logging.WARNING, logger="clauster.keeper_transport"):
        assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert "not a private directory" in caplog.text
    assert agent_dir.is_dir()
    os.chmod(root, 0o700)
    link = tmp_path / "root-link"
    link.symlink_to(root, target_is_directory=True)
    assert prune_ended_agents(link, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control


@posix_only
def test_a_foreign_agent_folder_is_kept(tmp_path, dead_pid):
    root = _root(tmp_path)
    agent_dir = _agent(root, "open", _ended_record(dead_pid))
    os.chmod(agent_dir, 0o755)  # noqa: S103 - not a private folder of this user
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()


@posix_only
def test_a_failed_removal_is_logged_and_the_rest_goes_on(tmp_path, dead_pid, monkeypatch, caplog):
    root = _root(tmp_path)
    first = _agent(root, "a1", _ended_record(dead_pid))
    second = _agent(root, "a2", _ended_record(dead_pid))
    real = keeper_transport.shutil.rmtree

    def _rmtree(path, *args, **kwargs):
        if Path(path).name == "a1":
            raise PermissionError(13, "Permission denied")
        real(path, *args, **kwargs)

    monkeypatch.setattr(keeper_transport.shutil, "rmtree", _rmtree)
    with caplog.at_level(logging.WARNING, logger="clauster.keeper_transport"):
        assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1
    assert first.is_dir() and not second.exists()
    assert "kept a1 (Permission denied)" in caplog.text


def test_nothing_is_removed_without_a_root(tmp_path):
    root = tmp_path / "stream-keeper"
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0


@posix_only
def test_nothing_is_removed_without_an_age_or_a_keeper(tmp_path, dead_pid, monkeypatch):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: False)
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert agent_dir.is_dir()
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    assert prune_ended_agents(root, protected=(), max_age_seconds=0) == 0
    assert agent_dir.is_dir()
    assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 1  # the control
    assert not agent_dir.exists()


_DIRECT_ON = "hosted:\n  enabled: true\n"
_CLAUSTRUM_ON = (
    "hosted:\n  enabled: true\n  transport: claustrum\nclaustrum:\n  socket_path: {sock}\n"
)


def _wait(condition: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)


async def _no_daemon(self: Any) -> None:
    return None


@posix_only
def test_the_app_prunes_at_startup_with_the_logs_age(write_config, tmp_path, dead_pid):
    state = tmp_path / "state"
    state.mkdir()
    root = _root(state)
    gone = _agent(root, "old", _ended_record(dead_pid))
    kept = _agent(root, "recent", _ended_record(dead_pid), mtime=time.time())
    config = load_config(
        write_config(f"state_dir: {state}\n{_DIRECT_ON}logs:\n  retention_max_age_days: 7\n")
    )
    with TestClient(create_app(config)):
        _wait(lambda: not gone.exists())
    assert not gone.exists()
    assert kept.is_dir()


@posix_only
@pytest.mark.parametrize(
    ("hosted", "age", "runs"),
    [
        (_DIRECT_ON, 7, True),  # the control
        (_DIRECT_ON, 0, False),  # an age of 0 keeps every folder
        ("", 7, False),  # Direct Sessions off: the rows are not loaded
        pytest.param(_CLAUSTRUM_ON, 7, False, id="claustrum"),  # another transport
    ],
)
def test_retention_runs_only_with_an_age_and_the_keeper_in_use(
    write_config, tmp_path, monkeypatch, request, hosted, age, runs
):
    calls: list[Path] = []
    monkeypatch.setattr(
        "clauster.app.prune_ended_agents", lambda root, **kw: calls.append(root) or 0
    )
    # No claustrum daemon starts in this test: its connect-or-spawn does nothing.
    monkeypatch.setattr("clauster.app.ClaustrumDaemon.ensure", _no_daemon)
    state = tmp_path / "state"
    # A short mkdtemp folder, not tmp_path: macOS tmp_path alone can pass the 104-byte
    # AF_UNIX limit, and the claustrum config refuses a socket path over it.
    sock_dir = Path(tempfile.mkdtemp(prefix="kr-"))
    request.addfinalizer(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
    hosted = hosted.format(sock=sock_dir / "c.sock")
    config = load_config(
        write_config(f"state_dir: {state}\n{hosted}logs:\n  retention_max_age_days: {age}\n")
    )
    with TestClient(create_app(config)):
        if runs:
            _wait(lambda: calls)
        else:
            time.sleep(0.2)
    assert calls == ([state / "stream-keeper"] if runs else [])


@posix_only
def test_retention_keeps_the_folder_of_every_listed_row(write_config, tmp_path, monkeypatch):
    seen: list[Any] = []
    monkeypatch.setattr(
        "clauster.app.prune_ended_agents", lambda root, **kw: seen.append(kw["protected"]) or 0
    )

    def _row(pid: str | None, status: InstanceStatus, *, orphan: bool = False) -> Any:
        # agent_pid and project too, because the poll loop reads the same rows.
        return SimpleNamespace(
            claustrum_process_id=pid,
            is_orphan=orphan,
            status=status,
            agent_pid=None,
            project="not-a-project",
        )

    rows = [
        _row("run", InstanceStatus.RUNNING),
        _row("err", InstanceStatus.ERROR),
        _row("orph", InstanceStatus.STOPPED, orphan=True),
        _row("done", InstanceStatus.STOPPED),
        _row("crash", InstanceStatus.CRASHED),
        _row(None, InstanceStatus.RUNNING),
    ]
    monkeypatch.setattr("clauster.hosted.HostedManager.list_instances", lambda self: rows)
    config = load_config(write_config(f"state_dir: {tmp_path / 'state'}\n{_DIRECT_ON}"))
    with TestClient(create_app(config)):
        _wait(lambda: seen)
    # A stopped or crashed row is reattached at the next start, which reads its folder.
    assert seen and seen[0] == frozenset({"run", "err", "orph", "done", "crash"})


@posix_only
def test_a_failed_startup_restore_runs_no_retention(write_config, tmp_path, monkeypatch):
    # Without the rows, nothing says which folders a session still needs (fail closed).

    calls: list[Path] = []
    monkeypatch.setattr(
        "clauster.app.prune_ended_agents", lambda root, **kw: calls.append(root) or 0
    )

    async def _refused(self, *args, **kwargs):
        raise HostedTransportError("refused")

    monkeypatch.setattr("clauster.hosted.HostedManager.reattach_all", _refused)
    config = load_config(write_config(f"state_dir: {tmp_path / 'state'}\n{_DIRECT_ON}"))
    with TestClient(create_app(config)):
        time.sleep(0.2)
    assert calls == []


@posix_only
def test_an_unreadable_hosted_store_runs_no_retention(write_config, tmp_path, monkeypatch):
    # The startup restore goes on with no rows when the database read fails. No rows from
    # a failed read do not protect the folder of a stopped row that is still stored.
    calls: list[Path] = []
    monkeypatch.setattr(
        "clauster.app.prune_ended_agents", lambda root, **kw: calls.append(root) or 0
    )

    def _failed(self):
        raise OSError("hosted-state load failed: boom")

    monkeypatch.setattr("clauster.db.stores.HostedStateStore.load", lambda self: {})
    monkeypatch.setattr("clauster.db.stores.HostedStateStore.load_strict", _failed)
    config = load_config(write_config(f"state_dir: {tmp_path / 'state'}\n{_DIRECT_ON}"))
    with TestClient(create_app(config)) as client:
        time.sleep(0.2)
        assert client.app.state.hosted.restored is True  # startup went on
    assert calls == []


@posix_only
def test_retention_runs_again_after_the_interval(write_config, tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(
        "clauster.app.prune_ended_agents", lambda root, **kw: calls.append(root) or 0
    )
    monkeypatch.setattr("clauster.app._KEEPER_RETENTION_INTERVAL", 0.01)
    config = load_config(write_config(f"state_dir: {tmp_path / 'state'}\n{_DIRECT_ON}"))
    with TestClient(create_app(config)):
        _wait(lambda: len(calls) >= 3)
    assert len(calls) >= 3


@posix_only
def test_a_root_that_cannot_be_listed_removes_nothing(tmp_path, dead_pid, monkeypatch, caplog):
    root = _root(tmp_path)
    agent_dir = _agent(root, "a1", _ended_record(dead_pid))

    def _denied(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(keeper_transport.os, "listdir", _denied)
    with caplog.at_level(logging.WARNING, logger="clauster.keeper_transport"):
        assert prune_ended_agents(root, protected=(), max_age_seconds=_DAY) == 0
    assert "cannot list the root (Permission denied)" in caplog.text
    assert agent_dir.is_dir()


@posix_only
def test_a_retention_fault_logs_and_keeps_the_app_up(write_config, tmp_path, monkeypatch, caplog):
    ran: list[Path] = []

    def _boom(root, **kw):
        ran.append(root)
        raise RuntimeError("unexpected")

    monkeypatch.setattr("clauster.app.prune_ended_agents", _boom)
    config = load_config(write_config(f"state_dir: {tmp_path / 'state'}\n{_DIRECT_ON}"))
    with (
        caplog.at_level(logging.WARNING, logger="clauster.app"),
        TestClient(create_app(config)) as client,
    ):
        _wait(lambda: "retention failed" in caplog.text)
        assert client.get("/healthz").status_code == 200
    assert ran == [tmp_path / "state" / "stream-keeper"]
    assert "stream keeper retention failed: RuntimeError" in caplog.text
