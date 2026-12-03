"""TASK-602: a live bridge or session in a hung folder must not block the event loop.

TASK-586 bounded discovery's own probes. These tests cover the other places that
resolve a session's working directory or a project path: the reconcile join, the poll
loop's prune inputs, the runner's session views, the adopt and take-over gates, the
pointer clears, the config check of ``projects_root``, and ``clauster doctor``.

Each test holds a real pathlib call on an Event, as ``tests/test_discovery.py`` does, so
nothing depends on a short real timeout. A held call that is not bounded blocks until
the helper's 60 s safety release, and the time assertions then fail.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from clauster import discovery as disc
from clauster import inspector, pointers
from clauster.config import load_config
from clauster.models import (
    Attribution,
    InstanceStatus,
    RemoteControlInstance,
    WorkingSession,
)
from clauster.ops import FAIL, OK, WARN, run_doctor
from clauster.runner import SessionRunner
from test_discovery import _HOLD_TIMEOUT, _fresh_prober, _hold


def _session(pid: int, cwd: Path, attribution=Attribution.UNTRACKED) -> WorkingSession:
    return WorkingSession(
        pid=pid,
        cwd=cwd,
        kind="interactive",
        started_at=pid,
        local_uuid=f"uuid-{pid}",
        attribution=attribution,
    )


class _FakePtr:
    """Stand-in for a live Anthropic bridge-pointer.json."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.proc_start = "1000"
        self.environment_id = "env_x"
        self.session_id = "session_x"


# ----- inspector.reconcile: the join the poll loop runs on the event loop ---------------


def test_reconcile_leaves_a_hung_session_cwd_untracked_and_waits_once(tmp_path, monkeypatch):
    _fresh_prober(monkeypatch)
    alpha = tmp_path / "alpha"
    alpha.mkdir()
    hung = tmp_path / "mnt" / "hung"
    hung.mkdir(parents=True)
    release, calls = _hold(monkeypatch, type(hung), "resolve", {hung})
    try:
        for attempt in range(3):
            sessions = [_session(1, alpha), _session(2, hung), _session(3, hung / "sub")]
            started = time.monotonic()
            inspector.reconcile(sessions, {alpha: ["i-a"]})
            elapsed = time.monotonic() - started
            # The first call waits one bound for the hung cwd; later calls skip it, and
            # the path under it, at once.
            assert elapsed < (2 * _HOLD_TIMEOUT if attempt == 0 else _HOLD_TIMEOUT / 2)
            assert [s.attribution for s in sessions] == [
                Attribution.TRACKED,
                Attribution.UNTRACKED,  # not EXTERNAL: no prune evidence, no adopt offer
                Attribution.UNTRACKED,
            ]
            assert sessions[0].parent_instance == "i-a"
        assert calls["n"] == 1
    finally:
        release.set()


@pytest.mark.parametrize("arm", ["managed", "hosted", "worktree"])
def test_reconcile_hung_root_claims_nothing_and_waits_once(tmp_path, monkeypatch, arm):
    # A managed, hosted or worktree root that does not answer claims no session. The
    # healthy sessions still attribute, and the call is bounded.
    _fresh_prober(monkeypatch)
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    root = tmp_path / "hungroot"
    for path in (alpha, beta, root):
        path.mkdir()
    held = root / inspector._WORKTREE_SUBDIR if arm == "worktree" else root
    release, calls = _hold(monkeypatch, type(root), "resolve", {held})
    kwargs: dict = {
        "managed": {"managed_cwds": {alpha: ["i-a"], root: ["i-h"]}},
        "hosted": {"managed_cwds": {alpha: ["i-a"]}, "hosted_cwds": {root: "h-1"}},
        "worktree": {"managed_cwds": {alpha: ["i-a"]}, "worktree_roots": {root: ["i-w"]}},
    }[arm]
    try:
        sessions = [_session(1, alpha), _session(2, beta)]
        started = time.monotonic()
        inspector.reconcile(sessions, **kwargs)
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert [s.attribution for s in sessions] == [Attribution.TRACKED, Attribution.EXTERNAL]
        assert calls["n"] == 1
    finally:
        release.set()


# ----- the poll loop: /healthz keeps answering while a session's folder hangs ------------


def _poll_runner(runner_config, monkeypatch, working) -> SessionRunner:
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.runner.procutil.reap_if_exited", lambda *a, **k: None)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    monkeypatch.setattr("clauster.poll_loop.inspector.list_working_sessions", working)
    monkeypatch.setattr(runner._record, "_emit_lifecycle", lambda *a, **k: None)
    return runner


async def _ticks_with_heartbeat(coro_factory, n: int) -> tuple[list[float], float]:
    """Run ``n`` awaited ticks beside a heartbeat; return tick times and the worst gap.

    The heartbeat stands for /healthz: it needs the loop every 10 ms. A tick that holds
    the loop shows as a gap of that length.
    """
    gaps: list[float] = []
    stop = asyncio.Event()

    async def _beat() -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(_beat())
    ticks: list[float] = []
    try:
        for _ in range(n):
            started = time.monotonic()
            await coro_factory()
            ticks.append(time.monotonic() - started)
    finally:
        stop.set()
        await beat
    return ticks, max(gaps, default=0.0)


async def test_poll_with_a_session_in_a_hung_folder_keeps_the_loop_free(
    runner_config, tmp_path, monkeypatch
):
    # AC 1: an external session whose cwd is on a hung mount. The poll tick, the
    # /api/sessions view and the heartbeat all keep going; the session is not shown.
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    hung = tmp_path / "mnt" / "hung"
    hung.mkdir(parents=True)
    alpha = config.projects_root / "alpha"
    sessions = [_session(10, alpha), _session(11, hung)]
    runner = _poll_runner(
        runner_config, monkeypatch, lambda *a, **k: [s.model_copy() for s in sessions]
    )
    runner._discovered()  # warm discovery before the hold, as a running server has
    release, calls = _hold(monkeypatch, type(hung), "resolve", {hung})
    try:
        ticks, worst = await _ticks_with_heartbeat(runner.poll_once, 4)
        assert ticks[0] < 2 * _HOLD_TIMEOUT
        assert all(tick < _HOLD_TIMEOUT / 2 for tick in ticks[1:])
        # The loop was held at most one bound, once, never for the 60 s the hold lasts.
        assert worst < 1.5 * _HOLD_TIMEOUT  # one bound, never two
        by_pid = {s.pid: s.attribution for s in runner._sessions}
        assert by_pid == {10: Attribution.EXTERNAL, 11: Attribution.UNTRACKED}
        started = time.monotonic()
        assert set(runner.external_sessions_by_project()) == {"alpha"}
        assert time.monotonic() - started < _HOLD_TIMEOUT / 2
        assert calls["n"] == 1
    finally:
        release.set()


async def test_prune_evidence_from_a_hung_cwd_is_bounded_and_prunes_nothing(
    runner_config, monkeypatch
):
    # The cwd answers during reconcile, then hangs before the prune reads it in its
    # worker. The worker must not hold the tick, and an unanswered cwd is no evidence:
    # the stopped card stays.
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    alpha = config.projects_root / "alpha"
    runner = _poll_runner(runner_config, monkeypatch, lambda *a, **k: [_session(20, alpha)])
    runner._discovered()
    card = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STOPPED)
    runner._instances[card.instance_id] = card
    armed = threading.Event()
    release = threading.Event()
    real_resolve = type(alpha).resolve

    def _resolve(self, *args, **kwargs):
        if armed.is_set() and self == alpha:
            release.wait(timeout=60)
        return real_resolve(self, *args, **kwargs)

    def _owner(pid):
        armed.set()  # the folder hangs from here on
        return 777  # an unmanaged bridge: evidence, if its cwd could be read

    monkeypatch.setattr(type(alpha), "resolve", _resolve)
    monkeypatch.setattr("clauster.poll_loop.procutil.bridge_ancestor", _owner)
    try:
        started = time.monotonic()
        await runner.poll_once()
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert card.instance_id in runner._instances
    finally:
        release.set()


async def test_prune_project_cwd_on_a_hung_folder_is_bounded_on_the_loop(
    runner_config, monkeypatch
):
    # A project folder that hangs between two discovery scans (the cache is still
    # warm): the prune's project-cwd map runs on the loop and must skip it.
    _fresh_prober(monkeypatch)
    monkeypatch.setattr(disc._DISCOVERY_CACHE, "_ttl", 3600.0)
    config = runner_config[0]
    alpha = config.projects_root / "alpha"
    runner = _poll_runner(runner_config, monkeypatch, lambda *a, **k: [])
    runner._discovered()
    card = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STOPPED)
    runner._instances[card.instance_id] = card
    release, calls = _hold(monkeypatch, type(alpha), "resolve", {alpha})
    try:
        ticks, worst = await _ticks_with_heartbeat(runner.poll_once, 3)
        assert ticks[0] < 2 * _HOLD_TIMEOUT
        assert all(tick < _HOLD_TIMEOUT / 2 for tick in ticks[1:])
        assert worst < 1.5 * _HOLD_TIMEOUT  # one bound, never two
        assert calls["n"] == 1
        assert card.instance_id in runner._instances
    finally:
        release.set()


def _prune_setup(runner_config, monkeypatch) -> tuple[SessionRunner, RemoteControlInstance]:
    """Return a runner with a STOPPED alpha card and an unmanaged bridge's session at alpha."""
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    alpha = config.projects_root / "alpha"
    runner = _poll_runner(runner_config, monkeypatch, lambda *a, **k: [_session(20, alpha)])
    card = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STOPPED)
    runner._instances[card.instance_id] = card
    monkeypatch.setattr("clauster.poll_loop.procutil.bridge_ancestor", lambda pid: 777)
    return runner, card


async def test_prune_control_an_unmanaged_bridge_at_the_cwd_prunes_the_card(
    runner_config, monkeypatch
):
    # The control for the two tests below: with every path answering, this setup prunes.
    runner, card = _prune_setup(runner_config, monkeypatch)
    await runner.poll_once()
    assert card.instance_id not in runner._instances


@pytest.mark.parametrize("unanswered_in", ["evidence worker", "project cwd on the loop"])
async def test_each_prune_guard_alone_keeps_the_card(runner_config, monkeypatch, unanswered_in):
    # Each prune input stands on its own: an unanswered session cwd is no evidence, and
    # an unanswered project folder is no candidate. Only one of the two drops the path,
    # so neither guard can hide behind the other's shared stuck record.
    from clauster import poll_loop

    runner, card = _prune_setup(runner_config, monkeypatch)
    real = poll_loop.resolve_paths
    loop_thread = threading.get_ident()  # the event loop runs this test's coroutine

    def _resolve(paths):
        answers = real(paths)
        in_worker = threading.get_ident() != loop_thread
        return {} if in_worker == (unanswered_in == "evidence worker") else answers

    monkeypatch.setattr(poll_loop, "resolve_paths", _resolve)
    await runner.poll_once()
    assert card.instance_id in runner._instances


# ----- the runner's views, called from routes on the event loop -------------------------


def test_external_sessions_skip_a_hung_project_and_a_hung_cwd(runner_config, monkeypatch):
    _fresh_prober(monkeypatch)
    monkeypatch.setattr(disc._DISCOVERY_CACHE, "_ttl", 3600.0)
    config = runner_config[0]
    root = config.projects_root
    runner = SessionRunner(config, claude_json=runner_config[1])
    runner._discovered()
    runner._sessions = [
        _session(1, root / "alpha", Attribution.EXTERNAL),
        _session(2, root / "beta", Attribution.EXTERNAL),  # beta's folder hangs
        _session(3, root / "gamma" / "deep", Attribution.EXTERNAL),  # this cwd hangs
    ]
    held = {root / "beta", root / "gamma" / "deep"}
    release, calls = _hold(monkeypatch, type(root), "resolve", held)
    try:
        for attempt in range(2):
            started = time.monotonic()
            grouped = runner.external_sessions_by_project()
            elapsed = time.monotonic() - started
            # Two hung paths, one bound each, on the first call only.
            assert elapsed < (3 * _HOLD_TIMEOUT if attempt == 0 else _HOLD_TIMEOUT / 2)
            assert {name: [s.pid for s in ss] for name, ss in grouped.items()} == {"alpha": [1]}
        assert calls["n"] == 2
    finally:
        release.set()


@pytest.mark.parametrize("hang", ["root", "cwd"])
def test_live_session_uuids_bounded_and_not_live(runner_config, monkeypatch, hang):
    # A worktree session is live only by real containment. A root or a cwd that does
    # not answer claims nothing: the session reads as not live (the documented safe
    # direction, the picker only ever forks).
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    project = config.projects_root / "alpha"
    worktree = project / pointers.WORKTREE_SUBDIR / "wt1"
    worktree.mkdir(parents=True)
    runner = SessionRunner(config, claude_json=runner_config[1])
    runner._sessions = [_session(1, project), _session(2, worktree)]
    assert runner.live_session_uuids(project) == {"uuid-1", "uuid-2"}
    release, calls = _hold(
        monkeypatch, type(project), "resolve", {project if hang == "root" else worktree}
    )
    try:
        for attempt in range(2):
            started = time.monotonic()
            live = runner.live_session_uuids(project)
            elapsed = time.monotonic() - started
            assert elapsed < (2 * _HOLD_TIMEOUT if attempt == 0 else _HOLD_TIMEOUT / 2)
            assert live == {"uuid-1"}  # the exact-cwd session needs no resolve
        assert calls["n"] == 1
    finally:
        release.set()


@pytest.mark.parametrize("side", ["bridge cwd", "project folder", "both"])
def test_adoptable_skips_a_hung_bridge_cwd(runner_config, tmp_path, monkeypatch, side):
    # Called in a worker: a hung cwd must not hold a default-executor thread, and an
    # unanswered cwd is not adoptable (fail closed). "both": the bridge's cwd IS the
    # project folder, the common case, so neither side answers. Two missing answers
    # must never compare equal. "project folder": the bridge's cwd answers and resolves
    # to the project folder, which does not answer; one answer alone must never match.
    _fresh_prober(monkeypatch)
    monkeypatch.setattr(disc._DISCOVERY_CACHE, "_ttl", 3600.0)
    config = runner_config[0]
    runner = SessionRunner(config, claude_json=runner_config[1])
    runner._discovered()
    alpha = config.projects_root / "alpha"
    runner._sessions = [_session(11, alpha, Attribution.EXTERNAL)]
    hung = tmp_path / "mnt" / "hung"
    hung.mkdir(parents=True)
    cwd = {"path": alpha}
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: _FakePtr(11))
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr("clauster.runner.procutil.proc_cwd", lambda pid: cwd["path"])
    assert runner.adoptable_external_projects() == {"alpha"}
    if side == "bridge cwd":
        cwd["path"] = hung
    # The grouping is tested above; here only the attribution compare may meet the hang.
    grouped = runner.external_sessions_by_project()
    monkeypatch.setattr(runner, "external_sessions_by_project", lambda: grouped)
    if side == "project folder":
        # Another spelling of alpha: only the missing project answer can refuse it. Not
        # lexically under alpha, so no probe order lets the prober skip it as stuck.
        (alpha.parent / "x").mkdir()
        cwd["path"] = alpha.parent / "x" / ".." / "alpha"
        assert runner.adoptable_external_projects() == {"alpha"}
    held = {alpha} if side == "project folder" else {cwd["path"]}
    release, calls = _hold(monkeypatch, type(hung), "resolve", held)
    try:
        started = time.monotonic()
        assert runner.adoptable_external_projects() == set()
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert calls["n"] == 1
    finally:
        release.set()


@pytest.mark.parametrize("side", ["bridge cwd", "project folder", "both"])
async def test_reattach_take_over_refuses_a_hung_folder(
    runner_config, tmp_path, monkeypatch, side
):
    # adopt() and the standard spawn path run this take-over on the event loop. A live
    # standard bridge whose folder does not answer cannot be attributed, but it is
    # there: the take-over refuses (it never reads as "no bridge"), with no second wait.
    from clauster.runner import AdoptionUnavailable, BridgeFolderUnanswered, SpawnError

    _fresh_prober(monkeypatch)
    config = runner_config[0]
    runner = SessionRunner(config, claude_json=runner_config[1])
    proj = runner._resolve_project("alpha")
    hung = tmp_path / "mnt" / "hung"
    hung.mkdir(parents=True)
    bridge_cwd = proj.path if side == "both" else hung
    held = {proj.path} if side == "project folder" else {bridge_cwd}
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: _FakePtr())
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr("clauster.runner.procutil.proc_cwd", lambda pid: bridge_cwd)
    release, calls = _hold(monkeypatch, type(hung), "resolve", held)

    async def _refused() -> None:
        with pytest.raises(BridgeFolderUnanswered, match="did not answer"):
            await runner._reattach_external_standard(proj)

    try:
        ticks, worst = await _ticks_with_heartbeat(_refused, 2)
        assert ticks[0] < 2 * _HOLD_TIMEOUT
        assert ticks[1] < _HOLD_TIMEOUT / 2
        assert worst < 1.5 * _HOLD_TIMEOUT  # one bound, never two
        assert runner.get_instance_for_project("alpha") is None
        assert calls["n"] == 1
    finally:
        release.set()
    # The adopt route catches AdoptionUnavailable, the spawn routes SpawnError: both 409.
    assert issubclass(BridgeFolderUnanswered, AdoptionUnavailable)
    assert issubclass(BridgeFolderUnanswered, SpawnError)


async def test_standard_spawn_refuses_while_the_live_bridge_folder_hangs(
    runner_config, tmp_path, monkeypatch
):
    # The cross-process idempotency check of a standard spawn: a live bridge whose
    # folder does not answer must not read as "nothing there", or the spawn would
    # start a second standard bridge beside it once the mount answers.
    from clauster.runner import BridgeFolderUnanswered

    _fresh_prober(monkeypatch)
    config = runner_config[0]
    runner = SessionRunner(config, claude_json=runner_config[1])
    hung = tmp_path / "mnt" / "hung"
    hung.mkdir(parents=True)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: _FakePtr())
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr("clauster.runner.procutil.proc_cwd", lambda pid: hung)

    def _no_popen(*_a, **_k):
        raise AssertionError("must not start a second bridge beside a live one")

    monkeypatch.setattr(runner._launch, "_popen", _no_popen)
    release, calls = _hold(monkeypatch, type(hung), "resolve", {hung})
    try:
        with pytest.raises(BridgeFolderUnanswered):
            await runner.spawn_detailed("alpha")
        assert runner.get_instance_for_project("alpha") is None
        # The refusal releases the spawn lock and the bridge flock: a retry gets the
        # same refusal at once instead of queueing behind the first attempt.
        assert not runner._spawn_lock_for("alpha").locked()
        with pytest.raises(BridgeFolderUnanswered):
            await asyncio.wait_for(runner.spawn_detailed("alpha"), _HOLD_TIMEOUT)
        assert calls["n"] == 1  # the retry skipped the stuck folder, no second wait
    finally:
        release.set()


# ----- pointer clears on forget and on a poisoned reattach -------------------------------


async def test_forget_on_a_hung_project_folder_is_bounded(runner_config, monkeypatch, caplog):
    # Only the pointer-clear resolve is held here. On POSIX the bridge flock's key also
    # resolves the folder (atomicio._lock_key), unbounded and off the loop: a real hung
    # folder holds forget there, as docs/troubleshooting.md says.
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    runner = SessionRunner(config, claude_json=runner_config[1])
    runner._registry._store.save({"iid": {"project_name": "alpha"}})
    alpha = config.projects_root / "alpha"
    cleared: list = []
    monkeypatch.setattr("clauster.pointers.clear_pointer", lambda *a, **k: cleared.append(a))
    release, calls = _hold(monkeypatch, type(alpha), "resolve", {alpha})
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="clauster.runner"):
            await runner.forget("iid")
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert "iid" not in runner._persisted  # the record is dropped either way
        assert cleared == []  # the pointer stays, as for any filesystem hiccup
        assert "did not answer" in caplog.text
        assert calls["n"] == 1
    finally:
        release.set()


async def test_heal_poisoned_reattach_on_a_hung_folder_is_bounded(
    runner_config, monkeypatch, caplog
):
    _fresh_prober(monkeypatch)
    config = runner_config[0]
    runner = SessionRunner(config, claude_json=runner_config[1])
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    alpha = config.projects_root / "alpha"
    cleared: list = []
    monkeypatch.setattr("clauster.pointers.clear_pointer", lambda *a, **k: cleared.append(a))
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)

    class _Exited:
        pid = 4242

        def poll(self):
            return 0

    release, calls = _hold(monkeypatch, type(alpha), "resolve", {alpha})
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="clauster.runner"):
            await runner._heal_poisoned_reattach(inst, _Exited(), alpha, "archived")
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert cleared == []
        assert "could not clear poisoned bridge-pointer" in caplog.text
        assert calls["n"] == 1
    finally:
        release.set()


# ----- config validation and clauster doctor (AC 2) --------------------------------------


def test_config_load_fails_fast_on_a_hung_projects_root(write_config, projects_root, monkeypatch):
    _fresh_prober(monkeypatch)
    cfg = write_config()
    assert load_config(str(cfg)).projects_root == projects_root
    release, calls = _hold(monkeypatch, type(projects_root), "is_dir", {projects_root})
    try:
        for attempt in range(2):
            started = time.monotonic()
            with pytest.raises(ValidationError, match="projects_root did not answer"):
                load_config(str(cfg))
            elapsed = time.monotonic() - started
            assert elapsed < (2 * _HOLD_TIMEOUT if attempt == 0 else _HOLD_TIMEOUT / 2)
        assert calls["n"] == 1
    finally:
        release.set()


def test_doctor_reports_a_hung_projects_root_instead_of_hanging(
    write_config, projects_root, tmp_path, monkeypatch
):
    _fresh_prober(monkeypatch)
    cfg = str(write_config(f"state_dir: {tmp_path}/.cstate\n"))
    release, calls = _hold(monkeypatch, type(projects_root), "is_dir", {projects_root})
    try:
        for attempt in range(2):
            started = time.monotonic()
            checks, ok = run_doctor(cfg, check_port=False)
            elapsed = time.monotonic() - started
            assert elapsed < (2 * _HOLD_TIMEOUT if attempt == 0 else _HOLD_TIMEOUT / 2)
            assert ok is False
            by = {c.name: c for c in checks}
            assert by["config"].status == FAIL
            assert "did not answer" in by["config"].detail
        assert calls["n"] == 1
    finally:
        release.set()


def test_doctor_rows_when_projects_root_hangs_after_the_config_loaded(
    write_config, projects_root, tmp_path, monkeypatch
):
    # The root answers while the config loads, then hangs: the projects_root row FAILs
    # after one bound, and the scan rows say they did not run instead of a false OK.
    _fresh_prober(monkeypatch)
    cfg = str(write_config(f"state_dir: {tmp_path}/.cstate\n"))
    armed = threading.Event()
    release = threading.Event()
    real_is_dir = type(projects_root).is_dir

    def _is_dir(self):
        if armed.is_set() and self == projects_root:
            release.wait(timeout=60)
        return real_is_dir(self)

    real_load = load_config

    def _load_then_hang(path):
        config = real_load(path)
        armed.set()
        return config

    monkeypatch.setattr(type(projects_root), "is_dir", _is_dir)
    monkeypatch.setattr("clauster.ops.load_config", _load_then_hang)
    try:
        started = time.monotonic()
        checks, ok = run_doctor(cfg, check_port=False)
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        by = {c.name: c for c in checks}
        assert by["config"].status == OK
        assert by["projects_root"].status == FAIL
        assert "did not answer" in by["projects_root"].detail
        assert by["workspace-trust"].status == WARN
        assert "not scanned" in by["workspace-trust"].detail
        assert by["bundle-env"].status == WARN
        assert "not scanned" in by["bundle-env"].detail
        assert ok is False
    finally:
        release.set()
