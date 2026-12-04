"""TASK-610: Start, Stop and Resume of a project whose folder hangs must answer at once.

The per-project bridge lock is keyed by the realpath of the project folder. Nothing bounded
that walk, so on a hung mount each action held a default-executor thread until the mount
answered, and then ran. These tests hold ``os.path.realpath`` for one folder on an Event,
the way a FUSE mount that never answers blocks the syscall. The flock's key and the bounded
gate both call it, so the same hold reproduces the bug without the gate. Nothing here needs
a real FUSE mount, so every OS runs it.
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
from clauster.runner import BridgeFolderUnanswered, SessionRunner
from test_discovery import _HOLD_TIMEOUT, _PROBE_THREAD, _fresh_prober

RUNNING_ID = "aaaa0000-1111-2222-3333-444444444444"
STOPPED_ID = "bbbb0000-1111-2222-3333-444444444444"


def _hold_realpath(monkeypatch, hung: set[Path]) -> threading.Event:
    """Make ``os.path.realpath`` block on an Event for each path at or under ``hung``."""
    release = threading.Event()
    real = os.path.realpath
    roots = [os.fspath(path) for path in hung]

    def _held(path, *args, **kwargs):
        text = os.fspath(path)
        if any(text == root or text.startswith(root + os.sep) for root in roots):
            release.wait(timeout=60)  # a test that forgets to release cannot hang CI
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", _held)
    return release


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


async def test_start_stop_resume_forget_of_a_hung_folder_answer_at_once_and_never_run_late(
    runner_config, projects_root, monkeypatch
):
    _fresh_prober(monkeypatch)
    runner = _runner_with_rows(runner_config)
    ran: list[str] = []

    async def _spawn_locked(name, **_kwargs):
        ran.append(f"spawn {name}")
        raise AssertionError("the spawn must not run")

    monkeypatch.setattr(runner._spawner, "_spawn_locked", _spawn_locked)
    release = _hold_realpath(monkeypatch, {projects_root / "alpha"})
    actions = {
        "start": runner.spawn_detailed("alpha"),
        "stop": runner.stop(RUNNING_ID),
        "resume": runner.resume_detailed(STOPPED_ID),
        "forget": runner.forget(STOPPED_ID),
    }
    # Tasks, not awaits: an HTTP request is not cancelled when its client gives up, so an
    # action that waits for the mount runs once the mount answers. The four share one
    # per-project lock, so they run one after another.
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
        assert await _lanes_settle_at(1) == 1, "one probe thread per hung folder"
    finally:
        release.set()
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
    # The mount answers now. Nothing that was refused runs late.
    assert await _lanes_settle_at(0) == 0
    await asyncio.sleep(0.05)
    assert ran == []
    running = runner._instances[RUNNING_ID]
    assert running.intentional_stop is False and running.status is InstanceStatus.RUNNING
    assert STOPPED_ID in runner._instances, "the refused forget must not drop the row"


async def test_waiting_actions_do_not_use_up_the_default_executor(
    runner_config, projects_root, monkeypatch
):
    # A hung projects_root hangs every project at once. Each project has its own spawn
    # lock, so before the fix each Start held one default-executor thread in the flock's
    # realpath until the mount answered. With two workers, the third Start and every other
    # to_thread in the process then waited too.
    _fresh_prober(monkeypatch)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    async def _spawn_locked(name, **_kwargs):
        raise AssertionError("the spawn must not run")

    monkeypatch.setattr(runner._spawner, "_spawn_locked", _spawn_locked)
    loop = asyncio.get_running_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(executor)
    names = ["alpha", "beta", "gamma"]
    release = _hold_realpath(monkeypatch, {projects_root / name for name in names})
    tasks = [asyncio.create_task(runner.spawn_detailed(name)) for name in names]
    try:
        _done, pending = await asyncio.wait(tasks, timeout=6 * _HOLD_TIMEOUT)
        assert not pending, "a Start still waits for the hung folder"
        assert all(isinstance(t.exception(), BridgeFolderUnanswered) for t in tasks)
        # The executor is free again: the bounded gate gave its threads back.
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 1.0) == "free"
        lanes = await _lanes_settle_at(len(names))
        assert lanes == len(names), "one probe thread per hung folder, outside the executor"
        # A second round finds each folder in the stuck record: no wait, no new thread.
        started = time.monotonic()
        for name in names:
            with pytest.raises(BridgeFolderUnanswered):
                await runner.spawn_detailed(name)
        assert time.monotonic() - started < _HOLD_TIMEOUT / 2
        assert _probe_lanes() == lanes
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert await _lanes_settle_at(0) == 0


async def test_a_folder_that_answers_again_takes_the_lock_again(runner_config, monkeypatch):
    # The refusal lasts only while the folder hangs: once its probe returns, the stuck
    # record expires and the next action takes the lock as before.
    _fresh_prober(monkeypatch)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    release = _hold_realpath(monkeypatch, {config.projects_root / "alpha"})
    try:
        with pytest.raises(BridgeFolderUnanswered):
            async with runner._bridge_flock("alpha"):
                raise AssertionError("the lock must not be taken")
    finally:
        release.set()
    await _lanes_settle_at(0)
    entered = False
    async with runner._bridge_flock("alpha"):
        entered = True
    assert entered


def test_the_lifecycle_routes_answer_409_for_a_hung_folder(runner_config, monkeypatch):
    # The routes map the refusal to 409, never a 500. Spawn, resume and adopt already
    # mapped BridgeFolderUnanswered; stop, restart and forget did not.
    monkeypatch.setattr(runner_state, "path_answers", lambda _path: False)
    config, _claude_json = runner_config
    runner = _runner_with_rows(runner_config)
    with TestClient(create_app(config, runner=runner)) as client:
        calls = {
            "start": client.post("/api/instances", json={"project": "alpha"}),
            "stop": client.delete(f"/api/instances/{RUNNING_ID}"),
            "restart": client.post(f"/api/instances/{RUNNING_ID}/restart"),
            "resume": client.post(f"/api/instances/{STOPPED_ID}/resume"),
            "forget": client.post(f"/api/instances/{STOPPED_ID}/forget"),
        }
        for name, response in calls.items():
            assert response.status_code == 409, (name, response.text)
            assert "did not answer" in response.json()["detail"], name
    assert runner._instances[RUNNING_ID].intentional_stop is False


def test_path_answers_is_true_for_a_missing_path_and_false_under_a_stuck_one(
    tmp_path, monkeypatch
):
    # A non-strict realpath does not raise on a missing component, so a path that does
    # not exist (the forget fallback keys the lock by an instance id) still answers.
    prober = _fresh_prober(monkeypatch)
    assert disc.path_answers(tmp_path / "no-such-project") is True
    hung = tmp_path / "hung"
    release = _hold_realpath(monkeypatch, {hung})
    try:
        assert disc.path_answers(hung) is False
        assert prober.stuck_paths() == [hung]
        started = time.monotonic()
        assert disc.path_answers(hung / "sub") is False
        assert time.monotonic() - started < _HOLD_TIMEOUT / 2
    finally:
        release.set()
