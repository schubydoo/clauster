"""TASK-610: Start, Stop and Resume of a project whose folder hangs must answer at once.

The per-project bridge lock is keyed by the realpath of the project folder. Nothing bounded
that walk, so on a hung mount each action held a default-executor thread until the mount
answered, and then ran. These tests hold ``os.path.realpath`` for one folder on an Event,
the way a FUSE mount that never answers blocks the syscall. On Linux and macOS the flock's
key called it unbounded, so the hold reproduces the bug there. Every action also patches
the spawn or checks the row, so a test without the gate fails on Windows too. Nothing here
needs a real FUSE mount.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clauster import discovery as disc
from clauster import runner_state
from clauster.app import create_app
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.runner import BridgeFolderUnanswered, SessionRunner, UnknownProject
from test_discovery import _HOLD_TIMEOUT, _PROBE_THREAD, _fresh_prober

RUNNING_ID = "aaaa0000-1111-2222-3333-444444444444"
STOPPED_ID = "bbbb0000-1111-2222-3333-444444444444"


class _Hold:
    """Make ``os.path.realpath`` block on an Event for each path at or under ``hung``.

    The hold starts at once, or after ``after`` calls on a held path have answered: a
    folder that answers the first walk and hangs on the next one.
    """

    def __init__(self, monkeypatch, hung: set[Path], *, after: int = 0) -> None:
        self.release = threading.Event()
        self.answered = 0
        self._after = after
        self._roots = [os.fspath(path) for path in hung]
        self._lock = threading.Lock()
        real = os.path.realpath

        def _held(path, *args, **kwargs):
            text = os.fspath(path)
            if any(text == root or text.startswith(root + os.sep) for root in self._roots):
                with self._lock:
                    hang = self.answered >= self._after
                    if not hang:
                        self.answered += 1
                if hang:
                    self.release.wait(timeout=60)  # a test that forgets cannot hang CI
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os.path, "realpath", _held)


def _probe_lanes() -> int:
    return sum(1 for t in threading.enumerate() if t.name == _PROBE_THREAD)


async def _lanes_settle_at(expected: int) -> int:
    """Return the live probe-lane count once it is at most ``expected`` (or the deadline)."""
    deadline = time.monotonic() + 5
    while _probe_lanes() > expected and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return _probe_lanes()


def _runner_with_rows(runner_config) -> SessionRunner:
    """A runner with a RUNNING and a STOPPED standard bridge for ``alpha``."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._instances[RUNNING_ID] = RemoteControlInstance(
        instance_id=RUNNING_ID,
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_pid=999_999,
    )
    runner._instances[STOPPED_ID] = RemoteControlInstance(
        instance_id=STOPPED_ID, project="alpha", label="alpha", status=InstanceStatus.STOPPED
    )
    return runner


def _record_spawns(monkeypatch, runner: SessionRunner) -> list[str]:
    ran: list[str] = []

    async def _spawn_locked(name, **_kwargs):
        ran.append(name)
        raise AssertionError("the spawn must not run")

    monkeypatch.setattr(runner._spawner, "_spawn_locked", _spawn_locked)
    return ran


def _record_lock_keys(monkeypatch) -> list[str | None]:
    """Record the ``key`` of each cross-process lock the runner takes, in order."""
    keys: list[str | None] = []
    real = runner_state.atomicio.cross_process_lock

    def _record(target, *, lock_dir=None, key=None):
        keys.append(key)
        return real(target, lock_dir=lock_dir, key=key)

    monkeypatch.setattr(runner_state.atomicio, "cross_process_lock", _record)
    return keys


async def _settle(tasks) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_start_stop_resume_forget_of_a_hung_folder_answer_at_once_and_never_run_late(
    runner_config, projects_root, monkeypatch
):
    _fresh_prober(monkeypatch)
    baseline = await _lanes_settle_at(0)
    runner = _runner_with_rows(runner_config)
    ran = _record_spawns(monkeypatch, runner)
    hold = _Hold(monkeypatch, {projects_root / "alpha"})
    actions = {
        "start": runner.spawn_detailed("alpha"),
        "stop": runner.stop(RUNNING_ID),
        "resume": runner.resume_detailed(STOPPED_ID),
        "forget": runner.forget(STOPPED_ID),
    }
    # Tasks, not awaits: an HTTP request is not cancelled when its client gives up, so an
    # action that waits for the mount runs once the mount answers.
    tasks = {name: asyncio.create_task(coro) for name, coro in actions.items()}
    started = time.monotonic()
    try:
        _done, pending = await asyncio.wait(tasks.values(), timeout=4 * _HOLD_TIMEOUT)
        elapsed = time.monotonic() - started
        assert not pending, "an action still waits for the hung folder"
        # One bound for the first action; the rest find the folder in the stuck record.
        assert elapsed < 2 * _HOLD_TIMEOUT
        for name, task in tasks.items():
            assert isinstance(task.exception(), BridgeFolderUnanswered), name
            assert "did not answer" in str(task.exception())
        assert await _lanes_settle_at(baseline + 1) == baseline + 1, "one thread per hang"
    finally:
        hold.release.set()
        await _settle(tasks.values())
    # The mount answers now. Nothing that was refused runs late.
    await _lanes_settle_at(baseline)
    await asyncio.sleep(0.05)
    assert ran == []
    running = runner._instances[RUNNING_ID]
    assert running.intentional_stop is False and running.status is InstanceStatus.RUNNING
    assert STOPPED_ID in runner._instances, "the refused forget must not drop the row"


async def test_the_lock_walks_the_folder_once_and_bounded(runner_config, monkeypatch):
    # The key walk answers, then the folder hangs. The flock uses that walk's result, so
    # taking the lock touches nothing in the folder. Before, the flock walked it again,
    # unbounded, in a default-executor thread, and the action ran when the mount answered.
    _fresh_prober(monkeypatch)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    hold = _Hold(monkeypatch, {config.projects_root / "alpha"}, after=1)
    try:

        async def _enter() -> None:
            async with runner._bridge_flock("alpha"):
                pass

        await asyncio.wait_for(_enter(), 2 * _HOLD_TIMEOUT)
        assert hold.answered == 1, "fixture: the key walk answered"
    finally:
        hold.release.set()


async def test_a_folder_that_hangs_after_the_first_walk_is_still_refused_in_time(
    runner_config, projects_root, monkeypatch
):
    # The walk before the spawn lock answers, and the folder hangs before the lock key is
    # taken. The key walk is bounded too, so the Start, and the Stop queued behind it, are
    # refused and do not run when the mount answers.
    _fresh_prober(monkeypatch)
    runner = _runner_with_rows(runner_config)
    ran = _record_spawns(monkeypatch, runner)
    hold = _Hold(monkeypatch, {projects_root / "alpha"}, after=1)
    tasks = [
        asyncio.create_task(runner.spawn_detailed("alpha")),
        asyncio.create_task(runner.stop(RUNNING_ID)),
    ]
    try:
        _done, pending = await asyncio.wait(tasks, timeout=4 * _HOLD_TIMEOUT)
        assert not pending, "an action still waits for the hung folder"
        assert hold.answered == 1, "fixture: the first walk answered"
        assert all(isinstance(t.exception(), BridgeFolderUnanswered) for t in tasks)
    finally:
        hold.release.set()
        await _settle(tasks)
    await asyncio.sleep(0.05)
    assert ran == []
    assert runner._instances[RUNNING_ID].intentional_stop is False


async def test_an_action_queued_behind_one_that_hung_in_the_section_is_refused(
    runner_config, projects_root, monkeypatch
):
    # A Start passed the gate and then hung inside the section (a launch in the folder,
    # say), so it holds the spawn lock until the mount answers. A Stop that comes later
    # must not queue on that lock and run late: it is refused before the lock.
    _fresh_prober(monkeypatch)
    runner = _runner_with_rows(runner_config)
    inside, leave = asyncio.Event(), asyncio.Event()

    async def _spawn_locked(name, **_kwargs):
        inside.set()
        await leave.wait()  # the hung launch
        raise AssertionError("not reached in this test")

    monkeypatch.setattr(runner._spawner, "_spawn_locked", _spawn_locked)
    start = asyncio.create_task(runner.spawn_detailed("alpha"))
    await asyncio.wait_for(inside.wait(), 5)
    hold = _Hold(monkeypatch, {projects_root / "alpha"})
    stop = asyncio.create_task(runner.stop(RUNNING_ID))
    try:
        _done, pending = await asyncio.wait([stop], timeout=4 * _HOLD_TIMEOUT)
        assert not pending, "the Stop queued behind the hung Start"
        assert isinstance(stop.exception(), BridgeFolderUnanswered)
    finally:
        hold.release.set()
        await _settle([start, stop])
    assert runner._instances[RUNNING_ID].intentional_stop is False


async def test_waiting_actions_do_not_use_up_the_default_executor(
    runner_config, projects_root, monkeypatch
):
    # Before the fix each Start held one default-executor thread in the flock's realpath
    # until the mount answered. Each project has its own spawn lock, so with two workers
    # the third Start, and every other to_thread in the process, then waited too.
    _fresh_prober(monkeypatch)
    baseline = await _lanes_settle_at(0)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    ran = _record_spawns(monkeypatch, runner)
    loop = asyncio.get_running_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(executor)
    names = ["alpha", "beta", "gamma"]
    hold = _Hold(monkeypatch, {projects_root / name for name in names})
    tasks = [asyncio.create_task(runner.spawn_detailed(name)) for name in names]
    try:
        _done, pending = await asyncio.wait(tasks, timeout=6 * _HOLD_TIMEOUT)
        assert not pending, "a Start still waits for the hung folder"
        assert all(isinstance(t.exception(), BridgeFolderUnanswered) for t in tasks)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 1.0) == "free"
        lanes = await _lanes_settle_at(baseline + len(names))
        assert lanes == baseline + len(names), "one probe thread per hung folder"
        # A second round finds each folder in the stuck record: no wait, no new thread.
        started = time.monotonic()
        for name in names:
            with pytest.raises(BridgeFolderUnanswered):
                await runner.spawn_detailed(name)
        assert time.monotonic() - started < _HOLD_TIMEOUT / 2
        assert _probe_lanes() == lanes
    finally:
        hold.release.set()
        await _settle(tasks)
        executor.shutdown(wait=False)
    assert ran == []


async def test_a_hung_projects_root_costs_one_wait_and_one_thread(
    runner_config, projects_root, monkeypatch
):
    # The gate probes the parent first on the same lane, so a hung projects_root is
    # recorded once and every project under it is refused at once.
    _fresh_prober(monkeypatch)
    baseline = await _lanes_settle_at(0)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    ran = _record_spawns(monkeypatch, runner)
    hold = _Hold(monkeypatch, {projects_root})
    try:
        started = time.monotonic()
        for name in ["alpha", "beta", "gamma"]:
            with pytest.raises(BridgeFolderUnanswered):
                await runner.spawn_detailed(name)
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert await _lanes_settle_at(baseline + 1) == baseline + 1
    finally:
        hold.release.set()
    await _lanes_settle_at(baseline)
    assert ran == []


async def test_a_folder_that_answers_again_takes_the_lock_again(runner_config, monkeypatch):
    # The refusal lasts only while the folder hangs: once its probe returns, the stuck
    # record expires and the next action takes the lock as before.
    _fresh_prober(monkeypatch)
    baseline = await _lanes_settle_at(0)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    hold = _Hold(monkeypatch, {config.projects_root / "alpha"})
    try:
        with pytest.raises(BridgeFolderUnanswered):
            async with runner._bridge_flock("alpha"):
                raise AssertionError("the lock must not be taken")
    finally:
        hold.release.set()
    assert await _lanes_settle_at(baseline) == baseline
    entered = False
    async with runner._bridge_flock("alpha"):
        entered = True
    assert entered


def test_the_lock_key_is_the_one_other_processes_derive(runner_config):
    # The flock gets the bounded walk's result as its key. It must name the same lock file
    # as `atomicio._lock_key`, which a CLI process that predates this change still uses.
    from clauster import atomicio

    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    target = (config.projects_root / "alpha").expanduser()
    assert runner._registry._folder_key("alpha") == atomicio._lock_key(target)


def test_a_name_with_a_nul_byte_is_not_a_hang(runner_config):
    # realpath raises ValueError for it. That is not a hang, so the pre-lock check lets
    # it through, and the flock reports it as it did before.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._registry._refuse_hung_folder("ab\x00cd")
    assert runner._registry._folder_key("ab\x00cd") is None


def test_a_nul_byte_name_is_not_walked_where_realpath_accepts_it(runner_config, monkeypatch):
    # On Windows, realpath returns a NUL path instead of raising ValueError (CI, 3.11 + 3.14).
    walked: list[Path] = []

    def _accepts(path):
        walked.append(path)
        return str(path)

    monkeypatch.setattr(runner_state, "bounded_realpath", _accepts)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    assert runner._registry._folder_key("ab\x00cd") is None
    assert walked == []


def test_a_realpath_value_error_is_not_a_hang(runner_config, monkeypatch):
    def _raises(path):
        raise ValueError("malformed")

    monkeypatch.setattr(runner_state, "bounded_realpath", _raises)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    assert runner._registry._folder_key("alpha") is None


@pytest.mark.parametrize("name", ["/mnt/hung/a/x", "..", "a/../../b", "ab\x00cd", ""])
async def test_a_request_name_is_validated_before_any_walk(runner_config, monkeypatch, name):
    # Spawn and adopt take the name from the request. An absolute or ``..`` name must not
    # walk a folder outside projects_root on the event loop: it is the old 404, at once.
    walked: list[Path] = []
    monkeypatch.setattr(runner_state, "bounded_realpath", lambda path: walked.append(path))
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    with pytest.raises(UnknownProject, match="invalid project name"):
        await runner.spawn(name)
    with pytest.raises(UnknownProject, match="invalid project name"):
        await runner.adopt(name)
    with pytest.raises(UnknownProject, match="invalid project name"):
        await runner.trust_project(name)  # the resolver's own check still guards trust
    assert walked == []


@pytest.mark.parametrize(
    ("segment", "instance_id"), [("%2E%2E", ".."), ("..%5C..", "..\\.."), ("deadbeef", "deadbeef")]
)
def test_forget_of_an_unknown_id_walks_no_folder_and_answers_404(
    runner_config, monkeypatch, segment, instance_id
):
    # With no record that names a project, forget locks by the id from the URL. That id
    # names no folder. A ``..`` must not walk outside projects_root on the event loop, and
    # a hung projects_root must not turn the 404 for an unknown id into a 409.
    walked: list[Path] = []

    def _hung(path):
        walked.append(path)
        return None

    monkeypatch.setattr(runner_state, "bounded_realpath", _hung)
    keys = _record_lock_keys(monkeypatch)
    config, _claude_json = runner_config
    runner = _runner_with_rows(runner_config)
    with TestClient(create_app(config, runner=runner)) as client:
        response = client.post(f"/api/instances/{segment}/forget")
    assert response.status_code == 404, response.text
    assert repr(instance_id) in response.json()["detail"]  # the decoded id reached forget
    assert walked == []
    # It still takes the cross-process lock. The store lock passes no key, so skip it.
    assert [key for key in keys if key is not None] == [f"instance-id:{instance_id}"]


async def test_forget_of_a_known_project_takes_that_project_s_lock(runner_config, monkeypatch):
    # A record that names a project locks the project folder's key, so a forget still
    # excludes a stop, resume or spawn of that project in another process.
    keys = _record_lock_keys(monkeypatch)
    config, _claude_json = runner_config
    runner = _runner_with_rows(runner_config)
    await runner.forget(STOPPED_ID)
    assert STOPPED_ID not in runner._instances
    assert keys[0] == os.path.normcase(os.path.realpath(config.projects_root / "alpha"))


async def test_a_bare_id_forget_locks_by_the_id_and_never_by_a_folder(runner_config, monkeypatch):
    # Two processes that forget the same id lock the same file. The key is not a path, so
    # it can never equal the key of a project folder.
    keys = _record_lock_keys(monkeypatch)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    async with runner._registry._instance_flock(".."):
        pass
    assert keys == ["instance-id:.."]


def test_the_lifecycle_routes_answer_409_for_a_hung_folder(runner_config, monkeypatch):
    # The routes map the refusal to 409, never a 500. Spawn, resume and adopt already
    # mapped BridgeFolderUnanswered; stop, restart and forget did not.
    monkeypatch.setattr(runner_state, "bounded_realpath", lambda _path: None)
    config, _claude_json = runner_config
    runner = _runner_with_rows(runner_config)
    with TestClient(create_app(config, runner=runner)) as client:
        calls = {
            "start": client.post("/api/instances", json={"project": "alpha"}),
            "stop": client.delete(f"/api/instances/{RUNNING_ID}"),
            "restart": client.post(f"/api/instances/{RUNNING_ID}/restart"),
            "resume": client.post(f"/api/instances/{STOPPED_ID}/resume"),
            "forget": client.post(f"/api/instances/{STOPPED_ID}/forget"),
            "adopt": client.post("/api/projects/beta/adopt"),
        }
        for name, response in calls.items():
            assert response.status_code == 409, (name, response.text)
            assert "did not answer" in response.json()["detail"], name
    assert runner._instances[RUNNING_ID].intentional_stop is False


async def test_bounded_realpath_answers_a_missing_path_and_skips_a_stuck_one(
    tmp_path, monkeypatch
):
    # A non-strict realpath does not raise on a missing component, so a path that does
    # not exist (the forget fallback keys the lock by an instance id) still answers.
    prober = _fresh_prober(monkeypatch)
    baseline = await _lanes_settle_at(0)
    missing = tmp_path / "no-such-project"
    assert disc.bounded_realpath(missing) == os.path.realpath(missing)
    hung = tmp_path / "hung"
    hold = _Hold(monkeypatch, {hung})
    try:
        assert disc.bounded_realpath(hung) is None
        assert prober.stuck_paths() == [hung]
        started = time.monotonic()
        assert disc.bounded_realpath(hung / "sub") is None
        assert time.monotonic() - started < _HOLD_TIMEOUT / 2
    finally:
        hold.release.set()
    assert await _lanes_settle_at(baseline) == baseline
