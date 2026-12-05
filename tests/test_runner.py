from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

import psutil
import pytest

from clauster import bridge_log, inspector, pointers, procutil, spawn_coordinator, task_limits
from clauster.claude_json import ClaudeJsonUnparseable
from clauster.db.persistence import Persistence
from clauster.models import (
    Attribution,
    InstanceStatus,
    RemoteControlInstance,
    WorkingSession,
)
from clauster.rediscovery import Rediscovery
from clauster.runner import (
    _STALE_POINTER_TTL_SECONDS,
    AdoptionUnavailable,
    CapacityExceeded,
    InstanceStillLive,
    InvalidSpawnOption,
    NotTrusted,
    SessionRunner,
    SpawnError,
    UnknownProject,
)
from clauster.session_ends import LinkEvidence
from clauster.trust import is_trusted
from conftest import _raise_cancelled

# Fixed instance_id UUIDs for seeding StateStore (keyed by instance_id since #777).
_IID_ALPHA = "aaaaaaaa-0000-0000-0000-000000000001"
_IID_ALPHA2 = "aaaaaaaa-0000-0000-0000-000000000002"


def _make_runner(runner_config) -> SessionRunner:
    config, claude_json = runner_config
    return SessionRunner(config, claude_json=claude_json)


@contextlib.contextmanager
def _db_persistence(state_dir):
    """Yield a ``Persistence`` on ``state_dir``, disposing its engine on exit.

    A separate ``SessionRunner`` builds its own engine on the SAME SQLite file under
    ``state_dir`` (WAL + busy-timeout make concurrent engines safe), so it observes
    what the test wrote. Disposing on exit keeps a pooled connection from being GC'd
    undisposed (the ResourceWarning) or left holding the SQLite file open.
    """
    persistence = Persistence(state_dir)
    try:
        yield persistence
    finally:
        persistence.dispose()


def _db_save(state_dir, records):
    """Seed ``records`` into a DB-backed StateStore on ``state_dir``, then dispose."""
    with _db_persistence(state_dir) as persistence:
        persistence.state_store().save(records)


async def test_persist_tolerates_store_write_failure(runner_config, monkeypatch, caplog):
    # The state store is non-authoritative: a save OSError (disk full, revoked perms)
    # must not turn a successful spawn/stop into a 500. It degrades to a stale on-disk
    # record with a logged warning, and _last_saved is left unadvanced so the next
    # persist retries — mirroring hosted._persist's best-effort contract (#420).
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)

    def _boom(_subset):
        raise OSError("disk full")

    monkeypatch.setattr(runner._registry._store, "save", _boom)

    with caplog.at_level("WARNING"):
        inst = await runner.spawn("alpha")  # spawn persists AFTER launch → save raises → swallowed
    assert inst.status is InstanceStatus.RUNNING  # spawn still succeeded, not a 500
    assert runner._last_saved is None  # not marked saved → next persist retries
    assert any("could not persist" in r.message for r in caplog.records)

    # stop() persists intentional_stop=True BEFORE signalling — a save failure there
    # must not abort the stop or drop the signal. Capture in a fresh block so the
    # stop-path warning is asserted independently of the spawn-path one.
    caplog.clear()
    with caplog.at_level("WARNING"):
        stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert stopped.intentional_stop is True
    assert any("could not persist" in r.message for r in caplog.records)


async def test_persist_serializes_concurrent_callers(runner_config, monkeypatch):
    # The startup-watch / stop / poll loop can each call _persist on the same event
    # loop. The DB store's per-row prune raises StaleDataError if a racing writer
    # already removed the row, so _persist must hold _persist_lock — making each save
    # atomic. Prove it: a save that yields the loop mid-write must never overlap a
    # second concurrent save (#471).
    import time as _time

    runner = _make_runner(runner_config)

    in_flight = 0
    max_overlap = 0
    saves = 0

    def _slow_save(_subset):
        nonlocal in_flight, max_overlap, saves
        in_flight += 1
        max_overlap = max(max_overlap, in_flight)
        saves += 1
        try:
            # asyncio.to_thread runs this on a worker thread; this sleep overlaps the
            # event loop, so a second _persist would interleave here if the lock were
            # absent — _slow_save would re-enter and in_flight would reach 2.
            _time.sleep(0.02)
        finally:
            in_flight -= 1

    monkeypatch.setattr(runner._registry._store, "save", _slow_save)

    # Each persist must compute a *distinct* subset that differs from _last_saved, or
    # the no-change early-return short-circuits before the save. Drive that directly so
    # the test doesn't fight _persist's own _persisted/_last_saved writeback. Patch on
    # `_registry` (the RunnerState collaborator that OWNS `_persist_subset` since #1157): the
    # runner's `_persist_subset` is a thin delegator, but `_persist`'s internal call reaches
    # the collaborator's own method, so the class/instance-level runner patch would be bypassed.
    subsets = iter([{"alpha": {"label": "one"}}, {"beta": {"label": "two"}}])
    monkeypatch.setattr(runner._registry, "_persist_subset", lambda: next(subsets))

    await asyncio.gather(runner._persist(), runner._persist())

    assert saves == 2  # both callers produced a distinct subset and actually saved
    assert max_overlap == 1  # the lock kept the two saves from overlapping


def test_state_hub_proxies_the_single_runner_state(runner_config):
    # #1157: the registry / crash tally / metrics cache / startup-watch tasks and the
    # persist mirror (_persisted/_row_backed/_last_saved) live on ONE RunnerState; the
    # runner's like-named attributes are thin proxies onto it. Guard the load-bearing
    # single-instance invariant: a second hub (or a diverged dict) would let spawn write
    # one registry while poll/persist read another, silently. Also confirm each seam
    # setter writes THROUGH to the collaborator every reader shares.
    from clauster.runner_state import RunnerState

    runner = _make_runner(runner_config)
    assert isinstance(runner._registry, RunnerState)
    assert runner._instances is runner._registry._instances
    assert runner._procs is runner._registry._procs
    assert runner._startup_watches is runner._registry._startup_watches
    assert runner._crash_counts is runner._registry._crash_counts
    assert runner._metrics_cache is runner._registry._metrics_cache
    assert runner._persisted is runner._registry._persisted
    assert runner._row_backed is runner._registry._row_backed

    fresh_metrics: dict[str, dict] = {"iid": {"procs": 1}}
    runner._metrics_cache = fresh_metrics  # the metrics loop reassigns it wholesale
    assert runner._registry._metrics_cache is fresh_metrics  # setter wrote through
    fresh_persisted = {"iid": {"project_name": "alpha"}}
    runner._persisted = fresh_persisted  # forget's one outside write reassigns the base
    assert runner._registry._persisted is fresh_persisted


async def test_lock_facade_delegators_enter_the_runner_state_managers(runner_config):
    # #1157: the spawn/stop/forget/adopt/resume sites still take the locks off the runner
    # (`_spawn_lock_for` / `_bridge_flock` / `_store_flock` / `_flock`), now thin delegators
    # onto the ONE RunnerState. Drive each to completion so the façade seam is exercised end
    # to end — the store-wide flock and the raw `_flock` no longer have a happy-path caller on
    # the runner (the persist path uses RunnerState's own), so cover them here.
    runner = _make_runner(runner_config)
    assert runner._spawn_lock_for("alpha") is runner._registry._spawn_lock_for("alpha")
    async with runner._bridge_flock("alpha"):
        pass
    async with runner._store_flock():
        pass
    async with runner._flock((runner._config.state_dir / "facade-probe").expanduser()):
        pass


async def test_rediscover_persist_false_skips_state_write(runner_config, monkeypatch):
    # The headless read CLI (#775) calls rediscover(persist=False): it reattaches into
    # the in-memory registry but must NEVER write the shared state store, so a
    # `clauster status` run beside the live service can't clobber its state.json.
    runner = _make_runner(runner_config)
    calls = {"n": 0}

    async def spy_persist():
        calls["n"] += 1

    monkeypatch.setattr(runner._registry, "_persist", spy_persist)
    await runner.rediscover(persist=False)
    assert calls["n"] == 0  # read-only: no write
    await runner.rediscover()  # the default still persists
    assert calls["n"] == 1


def _db_load(state_dir):
    """Return the persisted StateStore records on ``state_dir``, then dispose."""
    with _db_persistence(state_dir) as persistence:
        return persistence.state_store().load()


async def test_spawn_ready_then_stop(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert inst.environment_id == "env_01TESTENVAAAAAAAAAAAAAAAA"
    assert inst.starter_session_id == "session_01TESTSTARTERAAAAAAAAAA"
    assert inst.bridge_id == "11111111-2222-3333-4444-555555555555"
    assert inst.url and inst.url.endswith("env_01TESTENVAAAAAAAAAAAAAAAA")
    assert runner.running_count() == 1

    stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert stopped.intentional_stop is True
    assert runner.running_count() == 0


async def test_forget_drops_stopped_bridge_from_memory_and_disk(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    await runner.stop(inst.instance_id)
    assert runner.get_instance_for_project("alpha") is not None  # a stopped, resumable card

    await runner.forget(inst.instance_id)
    assert runner.get_instance_for_project("alpha") is None
    assert "alpha" not in runner._persisted  # dropped from the overlay base too
    # On disk: a fresh runner loads no record, so rediscover can't resurrect a card.
    assert "alpha" not in SessionRunner(config, claude_json=claude_json)._persisted


async def test_forget_drops_persisted_only_record(runner_config, monkeypatch):
    # A record that lives only in the persisted overlay (no in-memory instance) — e.g.
    # a stopped card not rebuilt as an instance — must still be forgettable: the method
    # skips the liveness block and just drops it from the overlay + disk.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    await runner.stop(inst.instance_id)
    runner._instances.pop(inst.instance_id)  # keep only the persisted overlay
    assert inst.instance_id in runner._persisted

    await runner.forget(inst.instance_id)
    assert inst.instance_id not in runner._persisted


async def test_forget_clears_pointer_with_relative_projects_root(runner_config, monkeypatch):
    # Greptile #868 P1: with a RELATIVE projects_root, forget must resolve to the bridge's
    # real (absolute) cwd so the pointer directory matches — otherwise the stale pointer
    # survives and the next launch reattaches it. Fails without the .resolve() in forget().
    config, claude_json = runner_config
    monkeypatch.chdir(config.projects_root.parent)
    rel_config = config.model_copy(update={"projects_root": Path(config.projects_root.name)})
    runner = SessionRunner(rel_config, claude_json=claude_json)
    # Seed through the store, not the in-memory cache: forget refreshes its merge
    # base from the DB at entry (#949), so a record must exist there to be found.
    runner._registry._store.save({"iid": {"project_name": "alpha"}})

    proj_abs = (rel_config.projects_root / "alpha").resolve()
    pdir = runner._claude_projects_dir / pointers.sanitize_cwd(proj_abs)
    pdir.mkdir(parents=True, exist_ok=True)
    pointer = pdir / "bridge-pointer.json"
    pointer.write_text(
        json.dumps(
            {
                "sessionId": "session_x",
                "environmentId": "env_x",
                "source": "standalone",
                "pid": 81750,
                "procStart": "2590192",
            }
        )
    )
    await runner.forget("iid")
    assert _anchor_dropped(pointer)


async def test_forget_without_project_name_skips_pointer_clear(runner_config, monkeypatch):
    # A legacy/malformed persisted record with no "project_name" is still forgettable;
    # the pointer clear is simply skipped (no project path to resolve). The DB store's
    # FK can't hold such a row, so stub the refresh source (#949: forget re-loads its
    # merge base from the store at entry) to hand back the legacy shape directly.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr(runner._registry._store, "load_strict", lambda: {"iid": {}})
    await runner.forget("iid")
    assert "iid" not in runner._persisted


async def test_forget_tolerates_live_pointer(runner_config, monkeypatch):
    # If the pointer somehow still looks live, forget leaves it (never yanks a live anchor)
    # but still drops the record — the clear is best-effort, not fatal.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    await runner.stop(inst.instance_id)

    def _raise_live(*_a, **_k):
        raise pointers.PointerStillLive("still live")

    monkeypatch.setattr("clauster.pointers.clear_pointer", _raise_live)
    await runner.forget(inst.instance_id)
    assert inst.instance_id not in runner._persisted


async def test_forget_tolerates_pointer_clear_oserror(runner_config, monkeypatch):
    # A filesystem hiccup clearing the pointer is logged, not raised — forget still drops
    # the record (it's already been removed from state.json by this point).
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    await runner.stop(inst.instance_id)

    def _raise_oserror(*_a, **_k):
        raise OSError("io error")

    monkeypatch.setattr("clauster.pointers.clear_pointer", _raise_oserror)
    await runner.forget(inst.instance_id)
    assert inst.instance_id not in runner._persisted


# ----- TASK-591: a spawn keeps the preserved anchor ----------------------------------


def _write_nonlive_pointer(runner: SessionRunner, project_name: str) -> Path:
    """Write a well-formed, non-live bridge-pointer.json at the project's resolved dir."""
    proj = (runner._config.projects_root / project_name).resolve()
    pdir = runner._claude_projects_dir / pointers.sanitize_cwd(proj)
    pdir.mkdir(parents=True, exist_ok=True)
    pointer = pdir / "bridge-pointer.json"
    pointer.write_text(
        json.dumps(
            {
                "sessionId": "session_x",
                "environmentId": "env_x",
                "source": "standalone",
                "pid": 81750,  # long-dead PID -> not live
                "procStart": "2590192",
            }
        )
    )
    return pointer


def _anchor_dropped(pointer: Path) -> bool:
    """Whether ``clear_pointer`` dropped the session anchor but KEPT the environment (#1580)."""
    data = json.loads(pointer.read_text())
    return data["sessionId"] == "" and data["environmentId"] == "env_x"


def _anchor_kept(pointer: Path) -> bool:
    """Whether the pointer still carries its original session anchor (left untouched)."""
    return pointer.exists() and json.loads(pointer.read_text())["sessionId"] == "session_x"


def _anchor_reads_as_archived(claude_json: Path, monkeypatch) -> list[str]:
    """Make any anchor probe read the session as archived; return the log of requests.

    Writes the OAuth token and organization that a ``/v1/code/sessions`` probe loads (next
    to ``claude_json``, where the removed pre-spawn check looked), and answers every HTTPS
    request with an archived session. A spawn that still probed the anchor would clear the
    pointer, so the returned list of request paths must stay empty. A probe that loaded
    credentials from somewhere else (such as the defaults of ``load_credentials``) would
    find none and send no request, so the empty list only proves there was no probe that
    could read these credentials.
    """
    creds = claude_json.parent / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))
    data = json.loads(claude_json.read_text())
    data["oauthAccount"] = {"organizationUuid": "org-x"}
    claude_json.write_text(json.dumps(data))
    requests: list[str] = []

    class _Resp:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"status": "archived"}).encode()

    class _Conn:
        def __init__(self, *_a, **_k) -> None:
            pass

        def request(self, _method, path, *_a, **_k) -> None:
            requests.append(path)

        def getresponse(self) -> _Resp:
            return _Resp()

        def close(self) -> None:
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", _Conn)
    return requests


@pytest.mark.parametrize("session_id", ["session_x", ""])
async def test_spawn_keeps_a_preserved_pointer_whose_anchor_reads_archived(
    runner_config, monkeypatch, session_id
):
    # TASK-591: on current Claude Code a bridge recovers from an archived or deleted anchor
    # by itself, and clearing the anchor before the start made it add a blank second
    # session. A spawn must leave the preserved pointer, its sessionId included, as it was.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    # The "" case pins the shape clear_pointer leaves (environment kept, no anchor). The old
    # check skipped it too, so only the "session_x" case failed before TASK-591.
    if not session_id:
        pointer.write_text(json.dumps({**json.loads(pointer.read_text()), "sessionId": ""}))
    before = pointer.read_bytes()
    requests = _anchor_reads_as_archived(claude_json, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert pointer.read_bytes() == before
    assert json.loads(pointer.read_text())["sessionId"] == session_id
    assert requests == [], "a spawn must not probe the anchor session"


# ----- TASK-598: Restart/Resume clear a dead anchor that is alone ---------------------


def _sessions_api(claude_json: Path, monkeypatch, *, others: list[dict]) -> list[str]:
    """Answer the anchor as archived and list ``others``; return the log of request paths.

    Writes the login the check reads next to ``claude_json`` and fakes the HTTPS layer, so
    the real ``anchor_check`` client runs end to end with no network.
    """
    creds = claude_json.parent / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))
    data = json.loads(claude_json.read_text())
    data["oauthAccount"] = {"organizationUuid": "org-x"}
    claude_json.write_text(json.dumps(data))
    requests: list[str] = []

    class _Resp:
        def __init__(self, body: dict) -> None:
            self.status = 200
            self._body = body

        def read(self) -> bytes:
            return json.dumps(self._body).encode()

    class _Conn:
        def __init__(self, *_a, **_k) -> None:
            self._path = ""

        def request(self, _method, path, *_a, **_k) -> None:
            requests.append(path)
            self._path = path

        def getresponse(self) -> _Resp:
            if self._path.startswith("/v1/code/sessions?"):
                return _Resp({"data": others})
            return _Resp({"response_shape": {"status": "archived"}})

        def close(self) -> None:
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", _Conn)
    return requests


async def _stopped_bridge_with_dead_pointer(runner_config, monkeypatch):
    """Start and stop a standard bridge, then leave a non-live pointer with an anchor."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    await runner.stop(inst.instance_id)
    # No shutdown log is read: a killed bridge leaves the same non-live pointer (AC 6).
    pointer = _write_nonlive_pointer(runner, "alpha")
    return runner, claude_json, inst, pointer


async def test_resume_clears_a_dead_anchor_that_is_alone_in_its_environment(
    runner_config, monkeypatch
):
    runner, claude_json, inst, pointer = await _stopped_bridge_with_dead_pointer(
        runner_config, monkeypatch
    )
    requests = _sessions_api(
        claude_json,
        monkeypatch,
        others=[{"id": "cse_y", "status": "active", "environment_id": "env_y"}],
    )
    resumed = await runner.resume(inst.instance_id)
    assert resumed.status is InstanceStatus.RUNNING
    assert requests[0] == "/v1/code/sessions/cse_x"
    assert requests[1].startswith("/v1/code/sessions?limit=100")
    assert _anchor_dropped(pointer)
    await runner.stop(resumed.instance_id)


@pytest.mark.parametrize("status", ["active", "idle"])
async def test_resume_keeps_the_anchor_when_another_session_is_open(
    runner_config, monkeypatch, status
):
    runner, claude_json, inst, pointer = await _stopped_bridge_with_dead_pointer(
        runner_config, monkeypatch
    )
    other = {"id": "cse_b", "status": status, "environment_id": "env_x"}
    requests = _sessions_api(claude_json, monkeypatch, others=[other])
    resumed = await runner.resume(inst.instance_id)
    assert resumed.status is InstanceStatus.RUNNING
    assert len(requests) == 2
    assert _anchor_kept(pointer)
    await runner.stop(resumed.instance_id)


async def test_resume_goes_on_when_the_api_reply_is_cut(runner_config, monkeypatch):
    # http.client.IncompleteRead is not an OSError. A Restart already stopped the old
    # bridge, so the check must not turn it into a failed start.
    runner, claude_json, inst, pointer = await _stopped_bridge_with_dead_pointer(
        runner_config, monkeypatch
    )
    _sessions_api(claude_json, monkeypatch, others=[])

    def _cut(*_a, **_k):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr("http.client.HTTPSConnection.getresponse", _cut, raising=False)
    resumed = await runner.resume(inst.instance_id)
    assert resumed.status is InstanceStatus.RUNNING
    assert _anchor_kept(pointer)
    await runner.stop(resumed.instance_id)


async def test_resume_goes_on_when_the_check_fails_unexpectedly(
    runner_config, monkeypatch, caplog
):
    runner, _claude_json, inst, pointer = await _stopped_bridge_with_dead_pointer(
        runner_config, monkeypatch
    )

    def _boom(*_a, **_k):
        raise RuntimeError("https://api.example/v1/code/sessions/cse_SECRET")

    monkeypatch.setattr("clauster.anchor_check.clear_dead_anchor", _boom)
    resumed = await runner.resume(inst.instance_id)
    assert resumed.status is InstanceStatus.RUNNING
    assert _anchor_kept(pointer)
    assert "dead-anchor check" in caplog.text and "RuntimeError" in caplog.text
    assert "cse_SECRET" not in caplog.text
    await runner.stop(resumed.instance_id)


async def test_force_restart_resume_does_not_check_the_anchor(runner_config, monkeypatch):
    runner, claude_json, inst, pointer = await _stopped_bridge_with_dead_pointer(
        runner_config, monkeypatch
    )
    requests = _sessions_api(claude_json, monkeypatch, others=[])
    outcome = await runner.resume_detailed(inst.instance_id, create_session=False)
    assert outcome.instance.status is InstanceStatus.RUNNING
    assert requests == []
    assert _anchor_kept(pointer)
    await runner.stop(outcome.instance.instance_id)


# ----- #867 L3: poisoned-reattach detection + heal --------------------------------


class _FakeProc:
    """Minimal subprocess.Popen stand-in for the startup-watch tests."""

    def __init__(self, *, alive: bool = True, pid: int = 999999) -> None:
        self._alive = alive
        self.pid = pid
        self.killed = False

    def poll(self):
        return None if self._alive else 0

    def kill(self) -> None:
        self.killed = True
        self._alive = False

    def wait(self, timeout=None):
        self._alive = False
        return 0


def test_apply_markers_poison_beats_running(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    markers = bridge_log.BridgeMarkers(
        environment_id="env_x", poll_loop_started=True, poison_reason="archived"
    )
    runner._apply_markers(inst, markers, _FakeProc(alive=True))
    assert inst.status is InstanceStatus.ERROR  # poison surfaces, not a misleading RUNNING


async def test_heal_poisoned_reattach_stops_and_clears(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    pointer = _write_nonlive_pointer(runner, "alpha")
    stopped: list = []
    monkeypatch.setattr(runner, "_signal_stop", lambda pid, **_k: stopped.append(pid))
    proc = _FakeProc(alive=False, pid=4242)  # already exited -> no wait
    await runner._heal_poisoned_reattach(inst, proc, config.projects_root / "alpha", "archived")
    assert stopped == [4242]
    assert _anchor_dropped(pointer)  # stale pointer cleared for a cold restart
    assert "archived" in (inst.error_detail or "")


async def test_heal_force_kills_stuck_bridge(runner_config, monkeypatch):
    monkeypatch.setattr("clauster.runner._POISON_STOP_TIMEOUT", 0.05)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    _write_nonlive_pointer(runner, "alpha")
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)  # SIGINT ignored
    proc = _FakeProc(alive=True)  # never exits gracefully
    await runner._heal_poisoned_reattach(inst, proc, config.projects_root / "alpha", "deleted")
    assert proc.killed  # force-killed so no idle orphan is left


async def test_heal_reaps_the_whole_bridge_tree_on_windows(runner_config, monkeypatch):
    """The poison force-kill reaps DESCENDANTS on Windows, not just the pid we hold.

    On Windows `kill()` IS `terminate()` (both TerminateProcess) and neither touches
    descendants, so when `claude` resolves to a `.cmd`/npm shim — the normal Windows
    install — killing our pid leaves the real bridge running. "Never leave an idle orphan
    bridge behind" was doing exactly that there.
    """
    monkeypatch.setattr("clauster.runner._POISON_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr("clauster.runner.procutil.is_windows", lambda: True)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    _write_nonlive_pointer(runner, "alpha")
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)  # SIGINT ignored
    proc = _FakeProc(alive=True, pid=4242)
    killed: list[int] = []
    killed_before_kill: list[bool] = []
    waited: list[object] = []

    def _record(pid: int, **kw: object) -> None:
        # Capture kill() state AT REAP TIME: asserting that both happened cannot tell the
        # order apart, and the order is load-bearing — killing the shim first can leave the
        # descendants reparented so `children()` no longer finds them.
        killed.append(pid)
        killed_before_kill.append(proc.killed)
        waited.append(kw.get("wait_timeout"))

    monkeypatch.setattr("clauster.runner.procutil.force_kill_tree", _record)
    await runner._heal_poisoned_reattach(inst, proc, config.projects_root / "alpha", "deleted")
    assert killed == [4242], "the bridge's tree must be reaped on Windows"
    assert killed_before_kill == [False], "the reap must run BEFORE kill(), not after"
    from clauster import runner as runner_mod

    assert waited == [runner_mod._TREE_REAP_WAIT], (
        "the reap must WAIT for death: clear_pointer below is gated on the descendant "
        "actually being gone, and kill() is asynchronous"
    )
    assert proc.killed, "the tree kill is prepended to kill(), not a replacement"


async def test_heal_does_not_tree_kill_on_posix(runner_config, monkeypatch):
    """POSIX keeps the plain `kill()` — there the pid we hold IS the bridge."""
    monkeypatch.setattr("clauster.runner._POISON_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr("clauster.runner.procutil.is_windows", lambda: False)
    killed: list[int] = []
    monkeypatch.setattr(
        "clauster.runner.procutil.force_kill_tree", lambda pid, **kw: killed.append(pid)
    )
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    _write_nonlive_pointer(runner, "alpha")
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)
    proc = _FakeProc(alive=True)
    await runner._heal_poisoned_reattach(inst, proc, config.projects_root / "alpha", "deleted")
    assert killed == [], "POSIX must not force-kill the tree"
    assert proc.killed


async def test_heal_survives_a_tree_kill_that_raises(runner_config, monkeypatch):
    """A failing reap must not skip kill(), the wait, or the pointer clear.

    psutil's error family descends from Exception, NOT OSError, so the surrounding
    `except (ProcessLookupError, OSError)` cannot catch it — the reap carries its own
    guard. An escape here would be the worst of the three reap sites: it would leave the
    idle orphan bridge alive AND leave the poisoned pointer in place, which is the exact
    reattach loop `_heal_poisoned_reattach` exists to break.
    """
    monkeypatch.setattr("clauster.runner._POISON_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr("clauster.runner.procutil.is_windows", lambda: True)

    def _boom(pid: int, **kw: object) -> None:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr("clauster.runner.procutil.force_kill_tree", _boom)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    pointer = _write_nonlive_pointer(runner, "alpha")
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)
    proc = _FakeProc(alive=True, pid=4242)
    await runner._heal_poisoned_reattach(inst, proc, config.projects_root / "alpha", "deleted")
    assert proc.killed, "a failed reap must still fall through to kill()"
    assert _anchor_dropped(pointer), "a failed reap must still clear the poisoned pointer"


def test_await_ready_returns_poison_immediately(runner_config, tmp_path):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "b.log"
    log.write_text(
        "[bridge:work] Starting poll loop environmentId=env_01X\n"
        '{"reason":"archived","subtype":"end_session"}\n'
    )
    assert runner._await_ready(log, _FakeProc(alive=True)).poison_reason == "archived"


def test_await_ready_cold_start_skips_grace(runner_config, tmp_path):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "b.log"
    log.write_text(
        "[bridge:init] Created initial session session_01X\n"
        "[bridge:work] Starting poll loop environmentId=env_01X\n"
    )
    markers = runner._await_ready(log, _FakeProc(alive=True))
    assert markers.is_ready and markers.starter_session_id == "session_01X"
    assert markers.poison_reason is None


def test_await_ready_healthy_reattach_after_grace(runner_config, tmp_path, monkeypatch):
    monkeypatch.setattr("clauster.spawn_coordinator._POISON_GRACE", 0.1)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "b.log"
    # reattach: poll loop, no "Created initial session", never poisoned -> grace elapses clean
    log.write_text("[bridge:work] Starting poll loop environmentId=env_01X\n")
    markers = runner._await_ready(log, _FakeProc(alive=True))
    assert markers.is_ready and markers.poison_reason is None


def test_await_ready_catches_poison_during_grace(runner_config, tmp_path, monkeypatch):
    # Poison that appears mid-grace (not present at readiness) is still caught.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    ready = bridge_log.BridgeMarkers(environment_id="env_x", poll_loop_started=True)
    poisoned = bridge_log.BridgeMarkers(
        environment_id="env_x", poll_loop_started=True, poison_reason="archived"
    )
    reads = iter([ready, poisoned])
    monkeypatch.setattr(runner, "_read_markers", lambda *_a: next(reads, poisoned))
    assert (
        runner._await_ready(tmp_path / "b.log", _FakeProc(alive=True)).poison_reason == "archived"
    )


def test_await_ready_proc_exit_during_grace_returns(runner_config, tmp_path, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "b.log"
    log.write_text("[bridge:work] Starting poll loop environmentId=env_01X\n")  # ready reattach
    proc = _FakeProc(alive=True)
    n = {"c": 0}

    def _poll():  # alive for the readiness + first grace check, then exits
        n["c"] += 1
        return None if n["c"] <= 2 else 0

    monkeypatch.setattr(proc, "poll", _poll)
    assert runner._await_ready(log, proc).is_ready


async def test_heal_kill_error_is_swallowed(runner_config, monkeypatch):
    monkeypatch.setattr("clauster.runner._POISON_STOP_TIMEOUT", 0.05)
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    _write_nonlive_pointer(runner, "alpha")
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)

    class _KillBoom(_FakeProc):
        def kill(self):
            raise OSError("already gone")

    await runner._heal_poisoned_reattach(
        inst, _KillBoom(alive=True), config.projects_root / "alpha", "archived"
    )  # a kill error is logged, not raised


async def test_heal_clear_error_is_logged(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.ERROR)
    monkeypatch.setattr(runner, "_signal_stop", lambda *a, **k: None)

    def _boom(*_a, **_k):
        raise OSError("io error")

    monkeypatch.setattr("clauster.pointers.clear_pointer", _boom)
    await runner._heal_poisoned_reattach(
        inst, _FakeProc(alive=False), config.projects_root / "alpha", "deleted"
    )  # clear error logged, not raised


async def test_spawn_poison_marks_error_and_clears_pointer(runner_config, monkeypatch):
    # End-to-end: a spawn whose reattach is poisoned surfaces ERROR and clears the pointer.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    poison = bridge_log.BridgeMarkers(
        environment_id="env_x", poll_loop_started=True, poison_reason="archived"
    )
    monkeypatch.setattr(runner._spawner, "_await_ready", lambda *a, **k: poison)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "archived" in (inst.error_detail or "")
    assert _anchor_dropped(pointer)  # heal cleared the stale pointer for a cold restart


async def test_spawn_launch_failure_keeps_a_redacted_reason(runner_config, monkeypatch, caplog):
    # TASK-515: an exec failure wrote no bridge output, so the exception is the only reason.
    runner = _make_runner(runner_config)
    token = "session_01ABCDEFGHJKMNPQRSTVWXYZ"

    def boom(*_a, **_k):
        raise OSError(f"{'x' * 3000} {token} exec failed")

    monkeypatch.setattr(runner._launch, "_popen", boom)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    detail = inst.error_detail or ""
    assert detail.endswith("exec failed")
    assert token not in detail and len(detail) == 2000
    assert "exec failed" in caplog.text and token not in caplog.text


async def test_forget_refuses_running_bridge(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    with pytest.raises(InstanceStillLive):
        await runner.forget(inst.instance_id)
    assert runner.get_instance_for_project("alpha") is not None  # left intact, never killed
    await runner.stop(inst.instance_id)  # cleanup the fake process


async def test_forget_refuses_when_bridge_process_still_live_despite_status(
    runner_config, monkeypatch
):
    # Defense in depth: a STOPPED status with a still-live process must not be forgotten.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst is not None
    inst.status = InstanceStatus.STOPPED  # lagging status (e.g. a missed poll)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)
    with pytest.raises(InstanceStillLive):
        await runner.forget(inst.instance_id)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    await runner.stop(inst.instance_id)  # cleanup


async def test_forget_refuses_when_keeper_process_still_live(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst is not None
    original_bridge_pid = inst.bridge_pid
    inst.status = InstanceStatus.STOPPED
    inst.bridge_pid = None  # skip the bridge check, exercise the keeper branch
    inst.keeper_pid = 4242
    inst.keeper_proc_start = 12345.0
    inst.keeper_start_ticks = 770579
    # Gated on the (pid, start-identity) match now, not bare "any process alive at this pid"
    # nor cmdline alone: a recycled pid must not strand a record, since forget never kills
    # and there'd be no way out.
    monkeypatch.setattr("clauster.runner.procutil.is_live_keeper", lambda pid, start, **_kw: True)
    try:
        with pytest.raises(InstanceStillLive):
            await runner.forget(inst.instance_id)
    finally:
        inst.bridge_pid = original_bridge_pid
        inst.keeper_pid = None  # clear fake pid so stop() skips _cleanup_keeper(4242)
        await runner.stop(inst.instance_id)


async def test_forget_unknown_project_raises(runner_config):
    with pytest.raises(UnknownProject):
        await _make_runner(runner_config).forget("ghostproj")


async def test_redact_session_url_splits_raw_and_redacted_on_disk(runner_config, monkeypatch):
    # With logs.redact_session_url on, the bridge writes a private 0600 raw debug log
    # (the verbatim parse-source for readiness + the deep link), and the public on-disk
    # bridge log is a redacted mirror of it.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config.logs.redact_session_url = True
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    # Readiness + identifiers still resolve — parsed from the verbatim raw copy.
    assert inst.environment_id == "env_01TESTENVAAAAAAAAAAAAAAAA"
    assert inst.starter_session_id == "session_01TESTSTARTERAAAAAAAAAA"

    raw, public = inst.bridge_raw_log_path, inst.bridge_debug_log_path
    assert raw is not None and public is not None and raw != public

    raw_text = raw.read_text(encoding="utf-8")
    assert "session_01TESTSTARTERAAAAAAAAAA" in raw_text  # raw stays verbatim
    assert "env_01TESTENVAAAAAAAAAAAAAAAA" in raw_text
    if sys.platform != "win32":  # POSIX perms; Windows doesn't honor 0o600
        assert raw.stat().st_mode & 0o077 == 0  # private: no group/other access

    public_text = public.read_text(encoding="utf-8")
    assert "session_01TESTSTARTERAAAAAAAAAA" not in public_text  # public is redacted
    assert "env_01TESTENVAAAAAAAAAAAAAAAA" not in public_text
    assert "_<redacted>" in public_text

    await runner.stop(inst.instance_id)


async def test_no_redaction_keeps_a_single_verbatim_bridge_log(runner_config, monkeypatch):
    # Default (flag off): no split — the bridge log is the single verbatim file, exactly
    # as before. Readers and the WS tail point at the same path.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    assert config.logs.redact_session_url is False
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.bridge_raw_log_path == inst.bridge_debug_log_path
    assert inst.bridge_debug_log_path is not None
    if sys.platform != "win32":  # POSIX perms; Windows doesn't honor 0o600
        # The single verbatim log holds the unredacted session URL, so it is pre-created
        # 0600 (no group/other access) even with redaction off — never left to the
        # bridge's umask-default --debug-file open.
        assert inst.bridge_debug_log_path.stat().st_mode & 0o077 == 0
    assert "session_01TESTSTARTERAAAAAAAAAA" in inst.bridge_debug_log_path.read_text(
        encoding="utf-8"
    )
    await runner.stop(inst.instance_id)


def test_unique_log_path_distinct_within_same_millisecond(runner_config, monkeypatch):
    # Two same-project spawns in the same millisecond must get distinct log paths, so the
    # 0600 O_EXCL pre-create can't FileExistsError (the ms timestamp alone would collide,
    # and a retry on it wouldn't advance the clock).
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.time", lambda: 1_700_000.0)  # frozen clock
    assert runner._unique_log_path("alpha") != runner._unique_log_path("alpha")


def test_flush_redacted_mirror_is_best_effort(runner_config, tmp_path):
    # The mirror flush must never raise on FS trouble (it runs in the poll loop and
    # at spawn): missing raw, an unreadable raw, and an unwritable public are all no-ops.
    runner = _make_runner(runner_config)
    raw, public = tmp_path / "b.raw.log", tmp_path / "b.log"
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_raw_log_path=raw,
        bridge_debug_log_path=public,
    )
    # Raw not written yet -> no-op, no public file created.
    runner._flush_redacted_mirror(inst)
    assert not public.exists()

    # Raw verbatim -> public becomes the redacted mirror.
    raw.write_text("session_01ABCDEFGHIJKLMNOP here\n", encoding="utf-8")
    runner._flush_redacted_mirror(inst)
    assert "session_01ABCDEFGHIJKLMNOP" not in public.read_text(encoding="utf-8")
    assert "session_<redacted>" in public.read_text(encoding="utf-8")

    # Unreadable raw (a directory) -> read OSError branch, no raise.
    bad_raw = tmp_path / "dir.raw.log"
    bad_raw.mkdir()
    inst.bridge_raw_log_path = bad_raw
    runner._flush_redacted_mirror(inst)

    # Unwritable public (a directory) -> write OSError branch, no raise.
    bad_public = tmp_path / "pub.dir"
    bad_public.mkdir()
    inst.bridge_raw_log_path, inst.bridge_debug_log_path = raw, bad_public
    runner._flush_redacted_mirror(inst)


def test_flush_redacted_mirror_noop_when_paths_coincide(runner_config, tmp_path):
    # Redaction off -> raw == public; the verbatim log must be left untouched.
    runner = _make_runner(runner_config)
    p = tmp_path / "b.log"
    p.write_text("session_01ABCDEFGHIJKLMNOP\n", encoding="utf-8")
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_raw_log_path=p,
        bridge_debug_log_path=p,
    )
    runner._flush_redacted_mirror(inst)
    assert "session_01ABCDEFGHIJKLMNOP" in p.read_text(encoding="utf-8")


async def test_stop_releases_proc_handle(runner_config, monkeypatch):
    # The dead Popen handle must be dropped from _procs on stop — it was never
    # removed, leaking dead handles across spawn/stop cycles.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.instance_id in runner._procs
    await runner.stop(inst.instance_id)
    assert inst.instance_id not in runner._procs


async def test_stop_signals_graceful_shutdown(runner_config, monkeypatch):
    # The bridge must receive the graceful stop signal (SIGINT on POSIX,
    # CTRL_BREAK on Windows) and log its shutdown marker before exiting — proves
    # stop() is graceful cross-platform, not a hard kill.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    log_path = inst.bridge_debug_log_path
    assert log_path is not None

    await runner.stop(inst.instance_id)
    assert "[bridge:shutdown]" in log_path.read_text()


async def test_stop_force_kills_when_signal_ignored(runner_config, monkeypatch):
    # If the bridge never clears the liveness check (ignored the signal, or a
    # wrapper process lingers), _await_exit exhausts its grace loop and force-kills.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    pid = inst.bridge_pid

    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)

    killed: list[int] = []
    from clauster import procutil

    real_force = procutil.force_kill_tree
    monkeypatch.setattr(
        "clauster.runner.procutil.force_kill_tree",
        lambda p: (killed.append(p), real_force(p))[0],
    )

    async def _nosleep(_seconds):
        return None

    monkeypatch.setattr("clauster.runner.asyncio.sleep", _nosleep)

    stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert killed == [pid]  # force-kill fallback fired


async def test_spawn_unresolvable_binary_is_error(runner_config):
    # A claude binary that doesn't resolve must fail the instance to ERROR, not
    # leave it stuck in STARTING or raise out of spawn().
    config, claude_json = runner_config
    config.claude.binary = "definitely-not-a-real-claude-xyz"
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR


async def test_spawn_unknown_project_rejected(runner_config):
    runner = _make_runner(runner_config)
    with pytest.raises(UnknownProject):
        await runner.spawn("does-not-exist")


async def test_spawn_is_idempotent_while_running(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha")
    assert first.status is InstanceStatus.RUNNING
    second = await runner.spawn("alpha")  # already running -> returns the same instance
    assert second is first
    assert runner.running_count() == 1
    await runner.stop(first.instance_id)


async def test_concurrent_spawn_launches_one_bridge(runner_config, monkeypatch):
    # Two near-simultaneous spawns of the same project (double-click / retry / two
    # tabs) must not both pass the idempotency check across the awaits and launch
    # two bridges — the second would clobber the first in the registry and orphan
    # an untracked, unreapable process. The per-project lock serializes them.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)

    popen_calls = 0
    real_popen = runner._launch._popen

    def counting_popen(*args, **kwargs):
        nonlocal popen_calls
        popen_calls += 1
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(runner._launch, "_popen", counting_popen)

    first, second = await asyncio.gather(runner.spawn("alpha"), runner.spawn("alpha"))

    assert popen_calls == 1  # exactly one bridge process launched
    assert first is second  # both callers get the same instance
    assert len(runner._procs) == 1  # no orphaned, untracked process
    assert runner.running_count() == 1
    await runner.stop(first.instance_id)


async def test_rediscover_resurrects_dead_bridge_and_retains_metadata(runner_config):
    # A discovered project whose bridge isn't alive at rediscover time (its process
    # died while Clauster was down — e.g. a host reboot) is resurrected as a STOPPED,
    # resumable card from its persisted record, AND keeps that record in state.json
    # (not wiped on the post-rediscover save, which would later resume it with
    # default modes — a silent downgrade).
    config, claude_json = runner_config
    _db_save(
        config.state_dir,
        {
            _IID_ALPHA: {
                "project_name": "alpha",
                "label": "Custom Label",
                "permission_mode": "plan",
                "spawn_mode": "same-dir",
                "resume_mode": "standard",
                "intentional_stop": True,
            }
        },
    )
    runner = SessionRunner(config, claude_json=claude_json)
    await runner.rediscover()  # bridge gone, but a persisted record exists

    inst = runner.get_instance_for_project("alpha")
    assert inst is not None
    assert inst.status is InstanceStatus.STOPPED  # surfaced as a resumable card
    assert inst.bridge_pid is None and inst.keeper_pid is None  # process is gone
    assert inst.permission_mode == "plan"  # persisted modes preserved
    assert inst.resume_mode == "standard"
    assert inst.label == "Custom Label"
    assert inst.intentional_stop is True  # carried through

    reloaded = _db_load(config.state_dir)
    alpha_rec = next(v for v in reloaded.values() if v.get("project_name") == "alpha")
    assert alpha_rec["permission_mode"] == "plan"
    assert alpha_rec["spawn_mode"] == "same-dir"
    assert alpha_rec["resume_mode"] == "standard"
    assert alpha_rec["label"] == "Custom Label"


async def test_rediscover_pty_orphan_resumable_and_skips_unpersisted(runner_config):
    # A "pty" bridge killed by a host reboot returns as a STOPPED card whose
    # resume_mode is preserved, so the UI offers true-resume (--continue restores the
    # conversation) — this is the dogfood bug. A discovered project with NO persisted
    # record is left absent: no phantom card offering to resume nothing.
    config, claude_json = runner_config
    _db_save(
        config.state_dir,
        {
            _IID_ALPHA: {
                "project_name": "alpha",
                "label": "alpha",
                "spawn_mode": "same-dir",
                "resume_mode": "pty",
                "intentional_stop": False,
            }
        },
    )
    runner = SessionRunner(config, claude_json=claude_json)
    await runner.rediscover()

    alpha = runner.get_instance_for_project("alpha")
    assert alpha is not None
    assert alpha.status is InstanceStatus.STOPPED
    assert alpha.resume_mode == "pty"  # true-resume affordance survives the reboot
    assert alpha.intentional_stop is False  # interrupted, not a deliberate stop
    # Discovered but unpersisted -> no phantom.
    assert runner.get_instance_for_project("beta") is None


def test_reattach_pty_from_sidecar_refuses_a_non_pty_row(runner_config, monkeypatch):
    # Defensive guard: the only production caller filters rows on resume_mode=="pty" before
    # handing one over, but a corrupt/hand-edited state.json row must still never adopt a
    # keeper for a standard-mode session. The sidecar scan being skipped is the proof the
    # MODE guard fired — an empty glob would return the same None vacuously.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    scanned: list[str] = []
    # Patch the collaborator's copy: `_reattach_pty_from_sidecar` now lives on `Rediscovery`
    # and scans via `Rediscovery._keeper_sidecars_for`, so a `SessionRunner` patch would never
    # intercept and this guard would pass vacuously (#1157).
    monkeypatch.setattr(
        Rediscovery, "_keeper_sidecars_for", lambda self, n: scanned.append(n) or []
    )
    saved = {"project_name": "alpha", "resume_mode": "standard", "spawn_mode": "same-dir"}
    assert runner._reattach_pty_from_sidecar("alpha", saved, exclude_pids=frozenset()) == []
    assert scanned == []  # returned on the mode guard, before any sidecar was consulted


def test_reattach_pty_from_sidecar_autogenerates_an_instance_id(runner_config, monkeypatch):
    # #1108: the reattach no longer takes an instance_id at all — nothing at this point can
    # say which row owns the keeper the glob found, so the model always mints a fresh one.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 4321,
                "bridge_pid": 5678,
                "bridge_proc_start": 111.0,
                "state": "ready",
            }
        )
    )
    monkeypatch.setattr("clauster.runner.procutil.is_keeper_process", lambda pid: True)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)
    saved = {
        "project_name": "alpha",
        "label": "alpha",
        "spawn_mode": "same-dir",
        "resume_mode": "pty",
        "intentional_stop": False,
    }

    [inst] = runner._reattach_pty_from_sidecar("alpha", saved, exclude_pids=frozenset())

    assert inst.status is InstanceStatus.RUNNING
    assert inst.resume_mode == "pty"
    assert inst.keeper_pid == 4321 and inst.bridge_pid == 5678
    assert inst.instance_id  # non-empty auto-generated id
    assert inst.label == "alpha"  # label/modes still come from the caller's pty row


async def test_stop_instance_without_pid_marks_stopped(runner_config):
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_pid=None,
    )
    runner._instances[fake.instance_id] = fake
    inst = await runner.stop(fake.instance_id)
    assert inst.status is InstanceStatus.STOPPED and inst.intentional_stop is True


async def test_stop_serializes_on_spawn_lock(runner_config):
    # Regression: stop() must take the per-project spawn lock so it can't read bridge_pid=None
    # mid-spawn (while _spawn_locked is suspended in to_thread(_popen)) and orphan the bridge by
    # marking it STOPPED. Hold the lock (standing in for an in-flight spawn) and assert stop()
    # blocks until it's released — without the lock, stop() would complete immediately.
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STARTING,
        bridge_pid=None,
    )
    runner._instances[fake.instance_id] = fake
    lock = runner._spawn_lock_for("alpha")
    await lock.acquire()  # stand in for spawn() holding the lock during to_thread(_popen)
    stop_task = asyncio.create_task(runner.stop(fake.instance_id))
    await asyncio.sleep(0.05)
    assert not stop_task.done()  # blocked on the spawn lock
    assert fake.status is InstanceStatus.STARTING  # not yet stopped
    lock.release()  # spawn finished and released the lock
    # The timeout only guards against a hang; the serialization itself is asserted above.
    # After the release stop() still persists state and hops threads, which took over 1 s on
    # a loaded Windows CI worker, so give it room.
    inst = await asyncio.wait_for(stop_task, timeout=10.0)
    assert inst.status is InstanceStatus.STOPPED


async def test_spawn_path_traversal_rejected(runner_config):
    runner = _make_runner(runner_config)
    # Invalid names never reach Popen (spec §9 path-traversal defense).
    for evil in ("../etc", "a/b", "..", "foo bar"):
        with pytest.raises(UnknownProject):
            await runner.spawn(evil)


async def test_spawn_untrusted_refused(runner_config, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    empty_trust = tmp_path / "untrusted.json"
    empty_trust.write_text("{}")
    runner = SessionRunner(config, claude_json=empty_trust)
    with pytest.raises(NotTrusted):
        await runner.spawn("alpha")


async def test_spawn_trust_true_trusts_untrusted_dir_then_spawns(
    runner_config, tmp_path, monkeypatch
):
    # #775 --trust: an untrusted directory is trusted as part of the spawn instead of
    # raising NotTrusted, and the bridge comes up.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    empty_trust = tmp_path / "untrusted.json"
    empty_trust.write_text("{}")
    runner = SessionRunner(config, claude_json=empty_trust)
    proj = runner._resolve_project("alpha")
    assert not is_trusted(proj.path, empty_trust)

    inst = await runner.spawn("alpha", trust=True)

    assert inst.status is InstanceStatus.RUNNING
    assert is_trusted(proj.path, empty_trust)  # trust was written as part of the spawn


async def test_spawn_copies_a_legacy_backslash_trust_key_to_the_cli_key(
    runner_config, tmp_path, monkeypatch
):
    # TASK-618: clauster's gate counts a legacy Windows `C:\proj` key, but the CLI reads
    # only `C:/proj`, so the bridge would stop at its trust prompt. A spawn without
    # --trust copies the grant under the CLI's key and keeps the legacy entry. The seam
    # drives the Windows key form; the backslash in the root's name gives the legacy key
    # shape on POSIX (on Windows it is two nested directories).
    from clauster import claude_json as claude_json_module

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    monkeypatch.setattr(claude_json_module, "_is_windows", lambda: True)
    config, _ = runner_config
    root = tmp_path / "odd\\root"
    (root / "alpha" / ".git").mkdir(parents=True)
    legacy = str((root / "alpha").resolve())
    assert "\\" in legacy
    legacy_entry = {"hasTrustDialogAccepted": True, "allowedTools": []}
    cj = tmp_path / "legacy.json"
    cj.write_bytes(json.dumps({"projects": {legacy: legacy_entry}}).encode())
    runner = SessionRunner(config.model_copy(update={"projects_root": root}), claude_json=cj)
    invalidations: list[None] = []
    real_invalidate = spawn_coordinator.invalidate_discovery_cache
    monkeypatch.setattr(
        spawn_coordinator,
        "invalidate_discovery_cache",
        lambda: (invalidations.append(None), real_invalidate())[1],
    )

    inst = await runner.spawn("alpha")

    assert inst.status is InstanceStatus.RUNNING
    projects = json.loads(cj.read_bytes())["projects"]
    assert projects[legacy] == legacy_entry  # never deleted or edited
    assert projects[legacy.replace("\\", "/")] == {"hasTrustDialogAccepted": True}
    assert invalidations  # the write is visible to the next discovery read


async def test_spawn_fails_closed_when_the_legacy_trust_copy_cannot_be_written(
    runner_config, tmp_path, monkeypatch
):
    # A plain OSError from the copy (a locked or read-only ~/.claude.json) is a 409 spawn
    # failure with the reason, not a 500.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")

    def _denied(*_args):
        raise PermissionError("access denied")

    monkeypatch.setattr(spawn_coordinator, "migrate_legacy_trust", _denied)
    runner = _make_runner(runner_config)

    with pytest.raises(SpawnError, match="could not update trust for .*access denied"):
        await runner.spawn("alpha")

    assert runner.list_instances() == []


async def test_spawn_fails_closed_when_the_legacy_trust_copy_is_refused(
    runner_config, tmp_path, monkeypatch
):
    # TASK-618: the gate passed on a legacy key, but the strict writer refuses the file
    # (an Infinity the CLI cannot read). The copy cannot land, so the bridge would stop at
    # the CLI's trust prompt: the spawn fails with the reason and the file is unchanged.
    from clauster import claude_json as claude_json_module

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    monkeypatch.setattr(claude_json_module, "_is_windows", lambda: True)
    config, _ = runner_config
    root = tmp_path / "odd\\root"
    (root / "alpha" / ".git").mkdir(parents=True)
    legacy = str((root / "alpha").resolve())
    content = json.dumps(
        {"projects": {legacy: {"hasTrustDialogAccepted": True}}, "n": float("inf")}
    ).encode()
    cj = tmp_path / "legacy.json"
    cj.write_bytes(content)
    runner = SessionRunner(config.model_copy(update={"projects_root": root}), claude_json=cj)

    with pytest.raises(SpawnError, match="could not update trust for"):
        await runner.spawn("alpha")

    assert cj.read_bytes() == content
    assert runner.list_instances() == []


async def test_trust_all_projects_trusts_then_second_call_is_noop(runner_config, tmp_path):
    # trust_all_projects (#1224): the first call grants each discovered project its own
    # key (all become trusted); the second finds nothing untrusted and is a no-op that
    # still returns the full list — covering both branches, incl. the one that skips the
    # cache invalidation.
    config, _ = runner_config
    untrusted = tmp_path / "untrusted.json"
    untrusted.write_text("{}")
    runner = SessionRunner(config, claude_json=untrusted)
    first = await runner.trust_all_projects()
    assert first and all(p.trust_state.value == "trusted" for p in first)
    assert "alpha" in {p.name for p in first}  # the git repo got its own key
    second = await runner.trust_all_projects()  # nothing left untrusted -> no-op branch
    assert all(p.trust_state.value == "trusted" for p in second)
    assert {p.name for p in second} == {p.name for p in first}


async def test_spawn_trust_true_invalid_option_does_not_trust(
    runner_config, tmp_path, monkeypatch
):
    # #775 regression: --trust must be applied AFTER option validation, so a rejected
    # spawn (here a control-char custom name) never leaves the directory trusted.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    empty_trust = tmp_path / "untrusted.json"
    empty_trust.write_text("{}")
    runner = SessionRunner(config, claude_json=empty_trust)
    proj = runner._resolve_project("alpha")

    with pytest.raises(InvalidSpawnOption):
        await runner.spawn("alpha", trust=True, custom_name="bad\x01name")

    assert not is_trusted(proj.path, empty_trust)  # validation failed → no trust side effect


async def test_spawn_trust_true_capacity_full_does_not_trust(runner_config, tmp_path, monkeypatch):
    # #775 regression (Greptile P1, 2nd pass): --trust is applied AFTER the bridge-cap
    # check too, so a start rejected by CapacityExceeded also leaves NO trust side effect.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    config = config.model_copy(deep=True)
    config.instance_defaults.max_bridges = 1
    empty_trust = tmp_path / "untrusted.json"
    empty_trust.write_text("{}")
    runner = SessionRunner(config, claude_json=empty_trust)
    proj = runner._resolve_project("alpha")
    # A live bridge for ANOTHER project already fills the single-bridge cap.
    _seed(runner, "beta", mode="standard", status=InstanceStatus.RUNNING)

    with pytest.raises(CapacityExceeded):
        await runner.spawn("alpha", trust=True)

    assert not is_trusted(proj.path, empty_trust)  # cap rejection → no trust side effect


_TRUNCATED_CLAUDE_JSON = b'{"projects": {"/keep": {"hasTrustDialogAccepted": true}}, "oauthAcc'


async def test_spawn_trust_true_unparseable_claude_json_fails_and_leaves_it_intact(
    runner_config, tmp_path, monkeypatch, caplog
):
    # #1600: a --trust spawn on a truncated ~/.claude.json used to rewrite it with only the
    # trust entry and the remote-control flags. Both writers now refuse: the best-effort
    # remote-control arm warns, the trust write fails the spawn with the reason, and the
    # file is byte-identical. SpawnError, not NotTrusted, whose CLI hint says "pass --trust".
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    config.claude.auto_enable_remote_control = True
    config.claude.resume_recap = False
    broken = tmp_path / "broken.json"
    broken.write_bytes(_TRUNCATED_CLAUDE_JSON)
    runner = SessionRunner(config, claude_json=broken)

    with (
        caplog.at_level("WARNING", logger="clauster.spawn_coordinator"),
        pytest.raises(SpawnError, match="could not trust .*not a valid JSON object") as info,
    ):
        await runner.spawn("alpha", trust=True)

    assert not isinstance(info.value, NotTrusted)
    assert broken.read_bytes() == _TRUNCATED_CLAUDE_JSON
    assert any("could not pre-enable remote control" in r.message for r in caplog.records)
    assert runner.list_instances() == []  # nothing launched


async def test_spawn_without_trust_unparseable_claude_json_is_not_trusted(
    runner_config, tmp_path, monkeypatch
):
    # Without --trust the gate reads the unparseable file as "nothing trusted" and fails
    # closed before either writer runs.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _ = runner_config
    broken = tmp_path / "broken.json"
    broken.write_bytes(_TRUNCATED_CLAUDE_JSON)
    runner = SessionRunner(config, claude_json=broken)

    with pytest.raises(NotTrusted):
        await runner.spawn("alpha")

    assert broken.read_bytes() == _TRUNCATED_CLAUDE_JSON


async def test_trust_all_projects_unparseable_claude_json_writes_nothing(runner_config, tmp_path):
    config, _ = runner_config
    broken = tmp_path / "broken.json"
    broken.write_bytes(_TRUNCATED_CLAUDE_JSON)
    runner = SessionRunner(config, claude_json=broken)

    with pytest.raises(ClaudeJsonUnparseable):
        await runner.trust_all_projects()

    assert broken.read_bytes() == _TRUNCATED_CLAUDE_JSON


async def test_max_bridges_counts_this_projects_own_live_bridge_on_the_other_axis(
    runner_config, monkeypatch
):
    # The tally filtered `inst.project != name`, reasoning that past the idempotency
    # early-return this project cannot already be live. That holds per MODE, not per project:
    # a live pty session does NOT block a standard spawn — the code says so outright, "the
    # two modes are independent axes" — so a project's own interactive sessions contributed
    # 0 to the cap. One project could run unbounded sessions against a cap it never
    # registered against, while the config field promised a refusal that never came.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config = config.model_copy(deep=True)
    config.instance_defaults.max_bridges = 1
    runner = SessionRunner(config, claude_json=claude_json)
    _seed(runner, "alpha", mode="pty", status=InstanceStatus.RUNNING)

    # Standard spawn at the SAME project: not idempotent with the pty session, so it would
    # really launch a second bridge — and that is the one the cap has to refuse.
    with pytest.raises(CapacityExceeded):
        await runner.spawn("alpha", spawn_mode="same-dir")


async def test_max_bridges_ignores_a_stopped_same_project_bridge(runner_config, monkeypatch):
    # The control for the test above: counting same-project bridges must not degrade into
    # counting DEAD ones, or a project could never restart a bridge it had once stopped.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config = config.model_copy(deep=True)
    config.instance_defaults.max_bridges = 1
    runner = SessionRunner(config, claude_json=claude_json)
    _seed(runner, "alpha", mode="pty", status=InstanceStatus.STOPPED)

    inst = await runner.spawn("alpha", spawn_mode="same-dir")  # STOPPED counts for nothing
    await runner.stop(inst.instance_id)


async def test_spawn_crash_is_error(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "crash")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR


async def test_spawn_no_poll_loop_is_error(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "no_marker")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    # markers before the poll loop are still captured
    assert inst.environment_id == "env_01TESTENVAAAAAAAAAAAAAAAA"


async def test_spawn_trust_error_is_error(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "trust_error")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR


def test_apply_markers_status_branches(runner_config):
    """A slow-but-alive bridge stays STARTING (not a false 'Failed to start');
    only a dead proc or a trust rejection is a terminal ERROR."""
    runner = _make_runner(runner_config)

    def proc(alive: bool) -> subprocess.Popen:
        class _Proc:
            def poll(self):
                return None if alive else 0

        return cast(subprocess.Popen, _Proc())

    def fresh():
        return RemoteControlInstance(project="x", label="x", status=InstanceStatus.STARTING)

    ready = bridge_log.BridgeMarkers(poll_loop_started=True, environment_id="env_x")
    assert ready.is_ready

    # ready + alive -> RUNNING
    i = fresh()
    runner._apply_markers(i, ready, proc(alive=True))
    assert i.status is InstanceStatus.RUNNING

    # alive but no ready marker yet -> stays STARTING (slow start, not a failure)
    i = fresh()
    runner._apply_markers(i, bridge_log.BridgeMarkers(), proc(alive=True))
    assert i.status is InstanceStatus.STARTING

    # exited before readiness -> ERROR (genuine, terminal)
    i = fresh()
    runner._apply_markers(i, bridge_log.BridgeMarkers(), proc(alive=False))
    assert i.status is InstanceStatus.ERROR

    # trust rejected even while alive -> ERROR
    i = fresh()
    runner._apply_markers(i, bridge_log.BridgeMarkers(trust_error=True), proc(alive=True))
    assert i.status is InstanceStatus.ERROR


async def test_watch_startup_alive_unregistered_becomes_error(runner_config, monkeypatch):
    """Regression: a bridge that launches but never registers an environment
    (e.g. it can't authenticate to the controller) stays alive yet uncontrollable.
    It must never be reported RUNNING — it stays STARTING, then fails to ERROR."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")  # alive, never registers
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 0.3  # tiny grace so the test is fast
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING  # NOT a false RUNNING
    assert inst.url is None and inst.environment_id is None
    watch = runner._startup_watches[inst.instance_id]

    await watch
    assert inst.status is InstanceStatus.ERROR  # honest: alive but never usable
    assert inst.url is None and inst.environment_id is None
    assert runner.running_count() == 0
    # No stderr from this bridge, so the card gets Clauster's own reason (TASK-544).
    assert "did not register" in (inst.error_detail or "")

    await runner.stop(inst.instance_id)  # clean up the still-idling fake bridge


async def test_watch_startup_grace_starts_after_the_readiness_wait(runner_config, monkeypatch):
    """TASK-585: the documented budget is the readiness wait plus the grace.

    The docs used to name the grace alone, while a bridge that never registered read ERROR
    about 15 s plus the grace after the spawn. This pins the budget the docs now state.
    """
    from clauster import spawn_coordinator

    assert spawn_coordinator._READY_TIMEOUT == 15.0  # the wait the docs name
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")  # alive, never registers
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 1.0)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 1.0
    runner = SessionRunner(config, claude_json=claude_json)

    started = time.monotonic()
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    await runner._startup_watches[inst.instance_id]
    elapsed = time.monotonic() - started

    assert inst.status is InstanceStatus.ERROR
    assert elapsed >= 2.0  # the wait, then the whole grace
    assert elapsed < 30  # a hang guard, not a speed bound
    assert "within 1 seconds" in (inst.error_detail or "")

    await runner.stop(inst.instance_id)


async def test_watch_startup_promotes_on_late_registration(runner_config, monkeypatch):
    """A genuinely slow bridge that registers *after* the synchronous readiness
    wait is promoted to RUNNING by the watch — but only once it actually has an
    environment, never on liveness alone."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "0.5")  # registers ~0.5s in, after the wait
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING  # not ready within the 0.2s wait
    assert inst.url is None
    watch = runner._startup_watches[inst.instance_id]

    await watch
    assert inst.status is InstanceStatus.RUNNING
    assert inst.environment_id == "env_01TESTENVAAAAAAAAAAAAAAAA"
    assert inst.url and inst.url.endswith("env_01TESTENVAAAAAAAAAAAAAAAA")

    await runner.stop(inst.instance_id)


async def test_watch_startup_marks_crashed_if_bridge_dies(runner_config, monkeypatch):
    """If a STARTING bridge dies before registering, the watch defers to the same
    rule as the poll loop: an unintended same-dir exit is CRASHED."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30  # long; we kill it well before grace
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    watch = runner._startup_watches[inst.instance_id]

    runner._procs[inst.instance_id].kill()  # die during startup (cross-platform hard kill)
    await watch
    assert inst.status is InstanceStatus.CRASHED


async def test_startup_watch_done_callback_logs_task_exception(runner_config, monkeypatch, caplog):
    # The startup-watch's done-callback logs (never swallows) an unexpected exception
    # raised by _watch_startup, keyed by instance_id (#777). Force the watch coroutine
    # to raise and assert the warning fires with the instance_id.
    runner = _make_runner(runner_config)

    async def _boom(_instance_id: str) -> None:
        raise RuntimeError("watch exploded")

    monkeypatch.setattr(runner._spawner, "_watch_startup", _boom)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._start_startup_watch("iid-xyz")
        task = runner._startup_watches["iid-xyz"]
        with contextlib.suppress(RuntimeError):
            await task  # let the coroutine raise; the done-callback then logs it
        await asyncio.sleep(0)  # let the done-callback run
    assert any(
        "startup-watch for iid-xyz failed" in r.message and "watch exploded" in r.message
        for r in caplog.records
    )


async def test_spawn_auto_enables_remote_control(runner_config, monkeypatch):
    """Before launching a bridge, the runner marks remote control acknowledged in
    ~/.claude.json (hasUsedRemoteControl/remoteDialogSeen) so the bridge skips the
    interactive enable prompt a detached-stdin bridge could never answer."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    assert "hasUsedRemoteControl" not in json.loads(claude_json.read_text())

    inst = await runner.spawn("alpha")
    after = json.loads(claude_json.read_text())
    assert after["hasUsedRemoteControl"] is True
    assert after["remoteDialogSeen"] is True
    assert after["projects"]  # existing trust entries preserved

    await runner.stop(inst.instance_id)


async def test_spawn_auto_enable_can_be_disabled(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config.claude.auto_enable_remote_control = False
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert "hasUsedRemoteControl" not in json.loads(claude_json.read_text())

    await runner.stop(inst.instance_id)


async def test_stop_unknown_instance_raises(runner_config):
    runner = _make_runner(runner_config)
    with pytest.raises(UnknownProject):
        await runner.stop("00000000-0000-0000-0000-000000000000")  # never spawned


async def test_stop_raises_if_forgotten_after_lock_acquire(runner_config, monkeypatch):
    # TOCTOU defense: stop() re-looks-up the instance INSIDE the per-project lock so a
    # concurrent forget() between the first lookup and the lock can't leave it signalling
    # a de-registered instance. Simulate that race — drop the row as the lock is taken —
    # and assert the inner guard raises UnknownProject rather than proceeding on a stale ref.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    iid = inst.instance_id

    real_lock_for = runner._spawn_lock_for

    def _evicting_lock_for(name):
        # Stand in for a concurrent forget() landing between stop()'s first lookup and
        # its re-lookup under the lock: remove the registry row here.
        runner._instances.pop(iid, None)
        return real_lock_for(name)

    monkeypatch.setattr(runner, "_spawn_lock_for", _evicting_lock_for)
    with pytest.raises(UnknownProject):
        await runner.stop(iid)


def test_external_sessions_by_project(runner_config):
    config, claude_json = runner_config
    runner = _make_runner(runner_config)
    root = config.projects_root

    def session(pid, rel, attribution):
        return WorkingSession(
            pid=pid,
            cwd=root / rel,
            kind="interactive",
            started_at=pid,
            local_uuid=f"uuid-{pid}",
            attribution=attribution,
        )

    runner._sessions = [
        session(111, "alpha", Attribution.EXTERNAL),  # surfaced
        session(222, "alpha", Attribution.EXTERNAL),  # grouped with the first
        session(333, "beta", Attribution.TRACKED),  # managed -> excluded
        session(444, "nope", Attribution.EXTERNAL),  # not a discovered project -> excluded
    ]

    grouped = runner.external_sessions_by_project()
    assert set(grouped) == {"alpha"}
    assert sorted(s.pid for s in grouped["alpha"]) == [111, 222]


def test_external_sessions_empty_when_none(runner_config):
    runner = _make_runner(runner_config)
    assert runner.external_sessions_by_project() == {}


def test_tracked_sessions_by_instance_groups_and_orders(runner_config):
    """A standard bridge's N live sessions group under its instance, ordered stably (#570)."""
    runner = _make_runner(runner_config)

    def session(pid, parent, started_at, uuid, attribution=Attribution.TRACKED):
        return WorkingSession(
            pid=pid,
            cwd=Path("/tmp") / (parent or "x"),
            kind="interactive",
            started_at=started_at,
            local_uuid=uuid,
            parent_instance=parent,
            attribution=attribution,
        )

    runner._sessions = [
        session(3, "alpha", 300, "uuid-c"),
        session(1, "alpha", 100, "uuid-a"),
        session(2, "alpha", 200, "uuid-b"),
        session(9, "beta", 50, "uuid-z"),
        # excluded: not tracked, or tracked-but-unattributed
        session(4, "alpha", 400, "uuid-d", attribution=Attribution.EXTERNAL),
        session(5, None, 500, "uuid-e"),
    ]

    grouped = runner.tracked_sessions_by_instance()
    assert set(grouped) == {"alpha", "beta"}
    # ordered by (started_at, local_uuid) — stable across polls
    assert [s.local_uuid for s in grouped["alpha"]] == ["uuid-a", "uuid-b", "uuid-c"]
    assert [s.pid for s in grouped["beta"]] == [9]


def test_tracked_sessions_stable_order_on_tie(runner_config):
    """Equal started_at falls back to local_uuid so the render order never flickers (#570)."""
    runner = _make_runner(runner_config)
    runner._sessions = [
        WorkingSession(
            pid=2,
            cwd=Path("/tmp/a"),
            kind="interactive",
            started_at=100,
            local_uuid="uuid-b",
            parent_instance="alpha",
            attribution=Attribution.TRACKED,
        ),
        WorkingSession(
            pid=1,
            cwd=Path("/tmp/a"),
            kind="interactive",
            started_at=100,
            local_uuid="uuid-a",
            parent_instance="alpha",
            attribution=Attribution.TRACKED,
        ),
    ]
    grouped = runner.tracked_sessions_by_instance()
    assert [s.local_uuid for s in grouped["alpha"]] == ["uuid-a", "uuid-b"]


def test_tracked_sessions_empty_when_none(runner_config):
    runner = _make_runner(runner_config)
    assert runner.tracked_sessions_by_instance() == {}


def test_live_session_uuids_matches_by_sanitized_cwd(runner_config):
    """live_session_uuids returns local_uuids of sessions writing into a project's dir (#614)."""
    config, _ = runner_config
    runner = _make_runner(runner_config)
    root = config.projects_root

    def session(uuid, rel, attribution=Attribution.TRACKED):
        return WorkingSession(
            pid=hash(uuid) & 0xFFFF,
            cwd=root / rel,
            kind="interactive",
            started_at=1,
            local_uuid=uuid,
            attribution=attribution,
        )

    runner._sessions = [
        session("u-bridge", "alpha"),  # under alpha -> live for alpha
        session("u-ext", "alpha", attribution=Attribution.EXTERNAL),  # any kind, same dir -> live
        session("u-beta", "beta"),  # different project -> not live for alpha
    ]
    assert runner.live_session_uuids(root / "alpha") == {"u-bridge", "u-ext"}
    assert runner.live_session_uuids(root / "beta") == {"u-beta"}
    assert runner.live_session_uuids(root / "gamma") == set()


def test_live_session_uuids_includes_worktree_sessions(runner_config):
    """A worktree session counts live for its project, in lockstep with the listing (#1020).

    usage.transcript_paths_for now lists worktree transcripts, so this must count them live.
    If it did not, a RUNNING worktree session would render as a dormant conversation and the
    Conversation (fork) picker's `!live && turn_count > 0` filter would surface it — the precise
    situation that filter exists to prevent.
    """
    config, _ = runner_config
    runner = _make_runner(runner_config)
    root = config.projects_root

    def session(uuid, cwd):
        return WorkingSession(
            pid=hash(uuid) & 0xFFFF,
            cwd=cwd,
            kind="interactive",
            started_at=1,
            local_uuid=uuid,
            attribution=Attribution.TRACKED,
        )

    (root / "alpha" / ".claude" / "worktrees" / "sess-1").mkdir(parents=True, exist_ok=True)
    (root / "alpha" / ".claude" / "worktrees-foo" / "sess-2").mkdir(parents=True, exist_ok=True)
    (root / "alpha" / "subdir").mkdir(parents=True, exist_ok=True)

    runner._sessions = [
        session("u-root", root / "alpha"),
        session("u-wt", root / "alpha" / ".claude" / "worktrees" / "sess-1"),
        # Greptile P1: this cwd sanitizes into the project's worktree prefix, so the
        # transcript scan LISTS it — matching liveness on `.claude/worktrees` containment
        # instead left it dormant, and the picker's `!live && turn_count > 0` filter would
        # then offer a RUNNING session as forkable. The two sides must use one rule.
        session("u-wt-lookalike", root / "alpha" / ".claude" / "worktrees-foo" / "sess-2"),
        # Under the project but NOT in the worktree-prefix family: a stray hand-run
        # `claude` must still not be claimed.
        session("u-stray", root / "alpha" / "subdir"),
    ]
    assert runner.live_session_uuids(root / "alpha") == {"u-root", "u-wt", "u-wt-lookalike"}


def test_live_session_uuids_empty_when_no_sessions(runner_config):
    config, _ = runner_config
    runner = _make_runner(runner_config)
    assert runner.live_session_uuids(config.projects_root / "alpha") == set()


# -- external-session adoption (FE-4b, #330) ---------------------------------


class _FakePtr:
    """Stand-in for a live Anthropic bridge-pointer.json (sessionId/env/pid/procStart)."""

    def __init__(self, pid=4242):
        self.pid = pid
        self.proc_start = "1000"
        self.environment_id = "env_x"
        self.session_id = "session_x"


async def test_adopt_promotes_external_standard_session(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = _make_runner(runner_config)
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )

    inst = await runner.adopt("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert inst.bridge_pid == 4242
    assert inst.resume_mode == "standard"  # standard external bridge
    assert inst.keeper_pid is None  # no keeper for a standard bridge
    assert inst.environment_id == "env_x"
    assert "env_x" in (inst.url or "")
    assert runner.get_instance_for_project("alpha") is inst
    # Persisted so a clauster restart keeps managing it.
    fresh = SessionRunner(config, claude_json=claude_json)
    assert any(v.get("project_name") == "alpha" for v in fresh._persisted.values())


async def test_adopt_of_a_stripped_pointer_has_no_broken_session_link(runner_config, monkeypatch):
    # The stripped pointer (#1580, and the one Force restart writes) carries sessionId "".
    # Passed through, the card's deep link became https://claude.ai/code/?from=cli.
    ptr = _FakePtr()
    ptr.session_id = ""
    runner = _make_runner(runner_config)
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: ptr if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )

    inst = await runner.adopt("alpha")
    assert inst.starter_session_id is None
    assert inst.session_url is None
    assert inst.url == "https://claude.ai/code?environment=env_x"


async def test_adopt_refuses_pty_or_dead_external(runner_config, monkeypatch):
    # is_live_standard_bridge is False for a pty (flag-form) bridge OR a pointer that
    # went stale between the poll and the click -> fail closed, never partially adopt.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: _FakePtr())
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: False)
    with pytest.raises(AdoptionUnavailable):
        await runner.adopt("alpha")
    assert runner.get_instance_for_project("alpha") is None


async def test_adopt_refuses_when_no_pointer(runner_config, monkeypatch):
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    with pytest.raises(AdoptionUnavailable):
        await runner.adopt("alpha")
    assert runner.get_instance_for_project("alpha") is None


async def test_adopt_refuses_already_managed(runner_config):
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.RUNNING)
    runner._instances[fake.instance_id] = fake
    with pytest.raises(InstanceStillLive):
        await runner.adopt("alpha")


async def test_adopt_unknown_project(runner_config):
    runner = _make_runner(runner_config)
    with pytest.raises(UnknownProject):
        await runner.adopt("does-not-exist")


async def test_adopt_pins_standard_over_stale_persisted_pty_mode(runner_config, monkeypatch):
    # A project that previously ran pty leaves resume_mode="pty" persisted. The LIVE
    # bridge is positively confirmed standard (cmdline gate), so the adopted instance
    # must pin "standard" — else stop() would wrongly use the pty double-SIGINT path.
    config, claude_json = runner_config
    _db_save(
        config.state_dir,
        {
            _IID_ALPHA: {
                "project_name": "alpha",
                "label": "my-alpha",
                "resume_mode": "pty",
                "spawn_mode": "same-dir",
            }
        },
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )

    inst = await runner.adopt("alpha")
    assert inst.resume_mode == "standard"  # pinned, NOT the stale persisted "pty"
    assert inst.keeper_pid is None
    assert inst.label == "my-alpha"  # persisted label still overlaid
    assert inst.spawn_mode == "same-dir"  # only resume_mode is pinned; other modes kept


def test_adoptable_external_projects(runner_config, monkeypatch):
    config = runner_config[0]
    runner = _make_runner(runner_config)
    root = config.projects_root

    def session(pid, rel):
        return WorkingSession(
            pid=pid,
            cwd=root / rel,
            kind="interactive",
            started_at=pid,
            local_uuid=f"u{pid}",
            attribution=Attribution.EXTERNAL,
        )

    runner._sessions = [session(11, "alpha"), session(22, "beta"), session(33, "gamma")]
    # alpha + beta have a pointer; gamma has none. Only alpha's is a live STANDARD bridge
    # (beta's is a pty/flag-form bridge -> excluded from adoption).
    ptrs = {"alpha": _FakePtr(11), "beta": _FakePtr(22)}
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: ptrs.get(path.name))
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_standard_bridge", lambda pid, *a, **k: pid == 11
    )
    # Positive attribution (#951): pid 11's cwd IS alpha's directory.
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (root / "alpha").resolve() if pid == 11 else None,
    )
    assert runner.adoptable_external_projects() == {"alpha"}


def test_adoptable_excludes_sanitize_collided_foreign_bridge(runner_config, monkeypatch):
    # The Adopt affordance must apply the same cwd-attribution gate adopt() enforces:
    # a live standard bridge whose actual cwd is ANOTHER project's directory (a
    # sanitize_cwd pointer collision) is not advertised, so an offered Adopt can
    # never 409 on the attribution check.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    root = config.projects_root
    runner._sessions = [
        WorkingSession(
            pid=11,
            cwd=root / "alpha",
            kind="interactive",
            started_at=11,
            local_uuid="u11",
            attribution=Attribution.EXTERNAL,
        )
    ]
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: _FakePtr(11))
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr("clauster.runner.procutil.proc_cwd", lambda pid: (root / "beta").resolve())
    assert runner.adoptable_external_projects() == set()
    # An unreadable cwd is equally unattributable -> not advertised either.
    monkeypatch.setattr("clauster.runner.procutil.proc_cwd", lambda pid: None)
    assert runner.adoptable_external_projects() == set()


def test_adoptable_skips_undiscovered_project(runner_config, monkeypatch):
    # Defensive guard: if a project vanishes from discovery between
    # external_sessions_by_project() and adoptable's own _discovered() snapshot (a
    # filesystem race), the name is skipped — no crash, never adoptable.
    runner = _make_runner(runner_config)
    monkeypatch.setattr(runner, "external_sessions_by_project", lambda: {"ghost-project": []})
    assert runner.adoptable_external_projects() == set()


async def test_adopt_then_stop_uses_single_sigint(runner_config, monkeypatch):
    # The payoff of pinning standard: an adopted session Stops via a clean single SIGINT
    # to the pointer pid (twice=False), never the pty confirming double-SIGINT.
    runner = _make_runner(runner_config)
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )
    adopted = await runner.adopt("alpha")

    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        SessionRunner,
        "_signal_stop",
        staticmethod(lambda pid, *, twice=False: calls.append((pid, twice))),
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)

    async def _noop_exit(self, *a, **k):
        return None

    monkeypatch.setattr(SessionRunner, "_await_exit", _noop_exit)
    inst = await runner.stop(adopted.instance_id)
    assert inst.status is InstanceStatus.STOPPED
    assert calls == [(4242, False)]  # single SIGINT to the adopted bridge's pid


async def test_poll_does_not_prune_freshly_adopted_running_instance(runner_config, monkeypatch):
    # Race regression: poll_once() is lock-free and snapshots live_projects BEFORE its
    # list_working_sessions suspension. A lock-held adopt() landing during that suspension
    # inserts a RUNNING instance the snapshot never saw — the prune loop must NOT delete it
    # (it targets only non-live STOPPED phantoms). Reproduced deterministically by inserting
    # the instance as a side effect of list_working_sessions, exactly when the race occurs.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    cwd = config.projects_root / "alpha"

    _fake_adopted = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        bridge_pid=4242,
    )

    def list_then_adopt(*a, **k):
        # adopt() completes mid-suspension: a RUNNING instance for alpha appears AFTER
        # live_projects (empty — no managed bridge existed at snapshot) was computed.
        runner._instances[_fake_adopted.instance_id] = _fake_adopted
        return [
            WorkingSession(pid=999, cwd=cwd, kind="interactive", started_at=999, local_uuid="u")
        ]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_adopt)
    await runner.poll_once()
    # The adopted RUNNING instance survived the prune.
    assert runner.get_instance_for_project("alpha") is not None


async def test_poll_drops_phantom_stopped_shadowing_external(runner_config, monkeypatch):
    # A phantom STOPPED instance (e.g. `_stopped_from_persisted` from a stale pointer)
    # must not shadow a live EXTERNAL (flag-form/tmux) bridge at the same cwd: poll_once
    # drops it so the card shows "external session active" instead of Stopped/Resume.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[fake.instance_id] = fake
    sess = WorkingSession(
        pid=999,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=999,
        local_uuid="u",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    # The prune's premise is "the bridge IS alive, just unmanaged", so since #1096 the
    # external session must actually BE a bridge — a hand-run `claude` sharing the cwd is
    # EXTERNAL by design (#820) but is not evidence that this card is a phantom.
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 990001)
    await runner.poll_once()
    assert runner.get_instance_for_project("alpha") is None  # phantom dropped
    assert "alpha" in runner.external_sessions_by_project()  # now surfaced as external


async def test_poll_does_not_prune_on_our_own_bridges_session(runner_config, monkeypatch):
    # #1116's honesty guard. Finding a bridge ancestor proves a bridge is responsible for the
    # session — NOT that it is unmanaged. A session of OUR OWN bridge can read EXTERNAL when
    # the #820 pid gate cannot enumerate the process tree (hidepid, a container). Without the
    # managed-pid exclusion, that session becomes evidence for deleting the same project's
    # stopped cards: the prune would eat a resumable card on the strength of our own bridge.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    live = RemoteControlInstance(
        project="alpha",
        label="alpha-live",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        bridge_pid=990001,
    )
    phantom = RemoteControlInstance(
        project="alpha", label="phantom", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[live.instance_id] = live
    runner._instances[phantom.instance_id] = phantom
    sess = WorkingSession(
        pid=990002,  # the SDK worker of OUR bridge 990001
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-ours",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    # The live bridge must stay RUNNING or its fake pid reconciles to CRASHED, becoming a
    # SECOND candidate and tripping ">1 candidate -> prune none" — which would make the
    # assertion below pass for a reason that has nothing to do with the managed exclusion.
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, _s=None, **k: pid == 990001
    )
    # Ancestry resolves to our OWN managed bridge pid.
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 990001)

    await runner.poll_once()

    assert runner.get_instance(phantom.instance_id) is not None, (
        "our own bridge's session must not be evidence for pruning our own card"
    )
    # Differential control: an ancestor that is NOT one of ours is real evidence, and with a
    # single candidate row the prune does fire — so the exclusion, not inertness, decided.
    runner2 = _make_runner(runner_config)
    lone = RemoteControlInstance(
        project="alpha", label="phantom", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner2._instances[lone.instance_id] = lone
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 777777)
    await runner2.poll_once()
    assert runner2.get_instance(lone.instance_id) is None, "an unmanaged bridge does prune"


async def test_poll_prune_ignores_a_recycled_pid_from_a_stopped_instance(
    runner_config, monkeypatch
):
    # `stop()` leaves `bridge_pid` on a dead card. If every historical pid counted as current
    # ownership, an OS-recycled pid landing on a genuinely unmanaged bridge would read
    # "managed", its evidence would be discarded, and the phantom card would stay up offering
    # a Resume that spawns a duplicate beside it — the exact hazard this prune exists to
    # remove. Ownership is judged on the PAIR, so a recycled pid is not ours.
    #
    # The stale-pid holder lives in a DIFFERENT project on purpose: it contributes its pid to
    # the global managed set without becoming a second candidate at alpha, which would let
    # the ">1 candidate -> prune none" guard decide this instead of the pid set.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    ghost = RemoteControlInstance(
        project="gamma",
        label="ghost",
        status=InstanceStatus.STOPPED,
        resume_mode="standard",
        bridge_pid=555000,
        bridge_proc_start=111.0,
    )
    phantom = RemoteControlInstance(
        project="alpha", label="phantom", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[ghost.instance_id] = ghost
    runner._instances[phantom.instance_id] = phantom
    sess = WorkingSession(
        pid=800,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-ext",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    # The pair check fails: 555000 is alive again, but as somebody else's process.
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    # ...and that recycled pid is what the session's ancestry now resolves to.
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 555000)

    await runner.poll_once()

    assert runner.get_instance(phantom.instance_id) is None, (
        "a recycled pid from a stopped instance must not mask the unmanaged bridge"
    )


async def test_poll_stamps_the_running_claude_version_and_clears_it_on_death(
    runner_config, monkeypatch
):
    # #1275: the card's version label is runtime-observed, never persisted, so the poll that
    # reconciles liveness is also what publishes it — and the tick a bridge dies must CLEAR
    # it. A stopped card still wearing a version is exactly the stale guess the issue rules
    # out, and nothing else in the codebase would ever unset the field.
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        bridge_pid=990001,
    )
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [])
    monkeypatch.setattr("clauster.runner.procutil.running_claude_version", lambda pid: "2.1.251")

    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)
    await runner.poll_once()
    assert inst.claude_version == "2.1.251"
    # Pin the non-persistence the model's comment promises: a version written to state.json
    # would outlive the process it describes and come back stale on the next cold start.
    assert all("claude_version" not in row for row in runner._persist_subset().values())

    # The bridge dies. The probe itself would still answer (a recycled pid, a lagging read),
    # so the clear has to be driven by LIVENESS rather than by the probe returning None.
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    await runner.poll_once()
    assert inst.claude_version is None


async def test_poll_prune_keeps_every_owner_at_a_shared_cwd(runner_config, monkeypatch):
    # Several EXTERNAL sessions can share one resolved cwd with DIFFERENT bridge ancestors:
    # a managed bridge whose session reads EXTERNAL because the #820 pid gate could not
    # enumerate its tree, beside a genuinely unmanaged one. Keeping ONE owner per cwd made
    # the verdict depend on which `agents --json` happened to list last — a managed owner
    # landing last hid the live unmanaged bridge and left its phantom card up with a Resume
    # that spawns a duplicate. Ordered managed-LAST here, which is the losing order.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    live = RemoteControlInstance(
        project="alpha",
        label="alpha-live",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        bridge_pid=990001,
    )
    phantom = RemoteControlInstance(
        project="alpha", label="phantom", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[live.instance_id] = live
    runner._instances[phantom.instance_id] = phantom
    cwd = config.projects_root / "alpha"
    sessions = [
        WorkingSession(pid=700, cwd=cwd, kind="interactive", started_at=1, local_uuid="u-ext"),
        WorkingSession(pid=701, cwd=cwd, kind="interactive", started_at=2, local_uuid="u-ours"),
    ]
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: sessions)
    # The live bridge must stay RUNNING. Without this its fake pid reconciles to CRASHED,
    # which makes it a SECOND prune candidate and trips the ">1 candidate -> prune none"
    # guard — the phantom would then survive for a reason unrelated to what this pins.
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, _s=None, **k: pid == 990001
    )
    # 700 -> an UNMANAGED bridge (real evidence); 701 -> our own managed bridge, listed last.
    owners = {700: 777777, 701: 990001}
    monkeypatch.setattr(
        "clauster.runner.procutil.bridge_ancestor", lambda pid, **k: owners.get(pid)
    )

    await runner.poll_once()
    assert runner.get_instance(live.instance_id).status is InstanceStatus.RUNNING, (
        "control: the live bridge must not become a second candidate"
    )

    assert runner.get_instance(phantom.instance_id) is None, (
        "a managed owner listed last must not erase the unmanaged owner's evidence"
    )


async def test_poll_prune_reads_managed_pids_after_the_ancestry_walk(runner_config, monkeypatch):
    # TOCTOU. `poll_once` runs LOCK-FREE, so a lock-holding adopt()/spawn() can publish a
    # `bridge_pid` while the ancestry walk is suspended in its to_thread. If the managed-pid
    # exclusion were snapshotted BEFORE that await, the newly-adopted bridge would be absent
    # from it, its own session would read unmanaged, and a sibling STOPPED card would be
    # deleted on the strength of a bridge Clauster had just adopted. The delete is only
    # recoverable by restart (`_stopped_from_persisted` runs in `rediscover`, once), so this
    # fails destructively — the exclusion must be read AFTER the walk.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    phantom = RemoteControlInstance(
        project="alpha", label="phantom", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[phantom.instance_id] = phantom
    sess = WorkingSession(
        pid=990002,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-adopted",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])

    # The walk itself simulates the concurrent adopt: the bridge becomes managed DURING it.
    def _walk(pid, **kwargs):
        runner._instances["iid-adopted"] = RemoteControlInstance(
            instance_id="iid-adopted",
            project="alpha",
            label="adopted",
            status=InstanceStatus.RUNNING,
            resume_mode="standard",
            bridge_pid=990001,
        )
        return 990001

    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", _walk)

    await runner.poll_once()

    assert runner.get_instance(phantom.instance_id) is not None, (
        "a bridge adopted during the walk must not be evidence for pruning its own project"
    )


async def test_poll_attributes_starting_bridge_session_not_external(runner_config, monkeypatch):
    # #713: a freshly-spawned bridge auto-creates its initial session, which `claude agents
    # --json` surfaces immediately — before the bridge's pid reads live (still STARTING, not in
    # live_projects). Reconcile must attribute that session to the STARTING bridge (TRACKED),
    # not classify it EXTERNAL/unmanaged (a transient "not managed by Clauster" phantom row that
    # used to flicker until the bridge went ready).
    config = runner_config[0]
    runner = _make_runner(runner_config)
    # bridge_pid is None -> the live-projects loop skips it, so alpha is NOT in live_projects.
    fake = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STARTING, resume_mode="pty"
    )
    runner._instances[fake.instance_id] = fake
    sess = WorkingSession(
        pid=843868,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=843868,
        local_uuid="u-starting",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner.external_sessions_by_project() == {}  # NOT a phantom external row
    tracked = runner.tracked_sessions_by_instance()
    # Keyed by instance_id, not project (#1020 A3).
    key = fake.instance_id
    assert tracked.get(key) and [s.local_uuid for s in tracked[key]] == ["u-starting"]
    inst = runner.get_instance_for_project("alpha")
    assert inst is not None and inst.status is InstanceStatus.STARTING  # still starting, kept


def _go_ready_during_agents_json(monkeypatch, inst, *, bridge_pid: int, sessions) -> None:
    """Publish ``bridge_pid`` + RUNNING from inside the ``agents --json`` call (TASK-520).

    This is what a pty spawn does: ``_apply_pty_info`` sets the pid and readiness in one
    step, and it can land while the lock-free tick is suspended in that call — after the
    liveness loop skipped the row (no pid yet), before the candidate lists are built.
    """

    def list_then_go_ready(*a, **k):
        inst.bridge_pid = bridge_pid
        inst.status = InstanceStatus.RUNNING
        return sessions

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_go_ready)
    # The roots themselves are owned (in-process flag-form pty), and nothing else is.
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))


async def test_poll_attributes_pty_bridge_that_went_ready_mid_tick(runner_config, monkeypatch):
    # TASK-520: the tick measured liveness while the pty row had no bridge pid (STARTING,
    # pre-sidecar), then the spawn published the pid and went RUNNING during the
    # `agents --json` await. The row was neither live nor STARTING any more, so it fell out
    # of every candidate list and its own bridge read EXTERNAL until the next tick.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STARTING,
        resume_mode="pty",
        keeper_pid=843860,
    )
    runner._instances[inst.instance_id] = inst
    sess = WorkingSession(
        pid=843868,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=843868,
        local_uuid="u-ready",
    )
    _go_ready_during_agents_json(monkeypatch, inst, bridge_pid=843868, sessions=[sess])
    await runner.poll_once()
    assert runner.external_sessions_by_project() == {}  # never its own EXTERNAL row
    tracked = runner.tracked_sessions_by_instance()
    assert [s.local_uuid for s in tracked.get(inst.instance_id, [])] == ["u-ready"]


async def test_poll_keeps_hand_run_claude_external_beside_a_mid_tick_ready_bridge(
    runner_config, monkeypatch
):
    # The #820 rule must survive the TASK-520 arm: the newly-ready row is a candidate AND
    # keyed by its pid, so a hand-run `claude` at the same cwd that it does not own stays
    # EXTERNAL instead of being absorbed by an ungated candidate.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STARTING,
        resume_mode="pty",
        keeper_pid=843860,
    )
    runner._instances[inst.instance_id] = inst
    cwd = config.projects_root / "alpha"
    ours = WorkingSession(
        pid=843868, cwd=cwd, kind="interactive", started_at=1, local_uuid="u-ours"
    )
    by_hand = WorkingSession(
        pid=777001, cwd=cwd, kind="interactive", started_at=2, local_uuid="u-by-hand"
    )
    _go_ready_during_agents_json(monkeypatch, inst, bridge_pid=843868, sessions=[ours, by_hand])
    await runner.poll_once()
    tracked = runner.tracked_sessions_by_instance()
    assert [s.local_uuid for s in tracked.get(inst.instance_id, [])] == ["u-ours"]
    external = runner.external_sessions_by_project()
    assert [s.local_uuid for s in external.get("alpha", [])] == ["u-by-hand"]


async def test_poll_attributes_a_resume_that_published_a_new_pid_mid_tick(
    runner_config, monkeypatch
):
    # The same race with a pid the tick DID judge: a stopped pty card still carries its old,
    # dead bridge pid, and a Resume replaces the row (same instance_id, as
    # `spawn_detailed(resume_target=...)` does), publishes a new pid and goes RUNNING during
    # the await. The liveness verdict was about the old pid, so it must not speak for the new.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    old = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STOPPED,
        resume_mode="pty",
        bridge_pid=111111,
        bridge_proc_start=111.0,
    )
    runner._instances[old.instance_id] = old
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    sess = WorkingSession(
        pid=222222,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=222222,
        local_uuid="u-resumed",
    )

    def list_then_resume(*a, **k):
        runner._instances[old.instance_id] = RemoteControlInstance(
            instance_id=old.instance_id,
            project="alpha",
            label="alpha",
            status=InstanceStatus.RUNNING,
            resume_mode="pty",
            keeper_pid=222200,
            bridge_pid=222222,
        )
        return [sess]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_resume)
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
    await runner.poll_once()
    assert runner.external_sessions_by_project() == {}
    tracked = runner.tracked_sessions_by_instance()
    assert [s.local_uuid for s in tracked.get(old.instance_id, [])] == ["u-resumed"]


async def test_poll_attributes_worktree_bridge_registered_ready_mid_tick(
    runner_config, monkeypatch
):
    # The worktree-containment arm reads the same candidate filter (TASK-520). A standard
    # spawn publishes its pid at Popen, so its shape of the race is a row the liveness loop
    # never saw at all: registered, and already RUNNING, while the tick was suspended.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        spawn_mode="worktree",
        bridge_pid=843900,
    )
    wt = config.projects_root / "alpha" / ".claude" / "worktrees" / "bridge-cse_y"
    wt.mkdir(parents=True, exist_ok=True)
    sess = WorkingSession(
        pid=843950, cwd=wt, kind="interactive", started_at=843950, local_uuid="u-wt-ready"
    )

    def list_then_register(*a, **k):
        runner._instances[inst.instance_id] = inst
        return [sess]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_register)
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
    await runner.poll_once()
    tracked = runner.tracked_sessions_by_instance()
    assert [s.local_uuid for s in tracked.get(inst.instance_id, [])] == ["u-wt-ready"]


async def test_poll_leaves_a_judged_pid_to_its_verdict_when_running_again_mid_tick(
    runner_config, monkeypatch
):
    # Guard on the TASK-520 arm: it admits only a pid this tick NEVER judged. Here the loop
    # judged pid X not ours and demoted the row; a writer then put the row back to RUNNING
    # with the same X during the await. That unproven pid must not become a candidate.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        bridge_pid=555001,
        bridge_proc_start=1.0,
    )
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    sess = WorkingSession(
        pid=555001,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-judged",
    )

    def list_then_reraise(*a, **k):
        assert inst.status is not InstanceStatus.RUNNING  # the loop demoted it
        inst.status = InstanceStatus.RUNNING
        return [sess]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_reraise)
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
    await runner.poll_once()
    assert runner.tracked_sessions_by_instance().get(inst.instance_id) is None
    external = runner.external_sessions_by_project()
    assert [s.local_uuid for s in external.get("alpha", [])] == ["u-judged"]


async def test_poll_does_not_admit_an_errored_row_that_got_a_pid_mid_tick(
    runner_config, monkeypatch
):
    # Guard on the TASK-520 arm: only a RUNNING row gets in. A spawn that published a pid
    # and then failed (keeper dead, trust rejected) during the await is ERROR, not ours yet.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STARTING,
        resume_mode="pty",
        keeper_pid=600000,
    )
    runner._instances[inst.instance_id] = inst
    sess = WorkingSession(
        pid=600001,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-error",
    )

    def list_then_error(*a, **k):
        inst.bridge_pid = 600001
        inst.status = InstanceStatus.ERROR
        return [sess]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_error)
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
    await runner.poll_once()
    assert runner.tracked_sessions_by_instance().get(inst.instance_id) is None


async def test_poll_prune_does_not_use_a_resumed_rows_new_pid_as_evidence(
    runner_config, monkeypatch
):
    # The prune's managed-pid exclusion has the same TOCTOU shape (TASK-520 hardening). The
    # loop judged the stale pid of a stopped card dead, then a Resume published a new pid
    # under the same instance_id during the await. Where the #820 gate cannot walk the tree,
    # that bridge's own worker reads EXTERNAL; its NEW pid must still count as ours, or a
    # sibling stopped card of the same project is deleted on the strength of our own bridge.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    resumed = RemoteControlInstance(
        project="alpha",
        label="alpha-resumed",
        status=InstanceStatus.STOPPED,
        resume_mode="standard",
        bridge_pid=990001,
        bridge_proc_start=1.0,
        bridge_start_ticks=1,
    )
    sibling = RemoteControlInstance(
        project="alpha", label="sibling", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[resumed.instance_id] = resumed
    runner._instances[sibling.instance_id] = sibling
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    sess = WorkingSession(
        pid=990004,  # the SDK worker of the resumed bridge 990003
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-worker",
    )

    def list_then_resume(*a, **k):
        runner._instances[resumed.instance_id] = RemoteControlInstance(
            instance_id=resumed.instance_id,
            project="alpha",
            label="alpha-resumed",
            status=InstanceStatus.RUNNING,
            resume_mode="standard",
            bridge_pid=990003,
            bridge_proc_start=3.0,
            bridge_start_ticks=3,
        )
        return [sess]

    monkeypatch.setattr(inspector, "list_working_sessions", list_then_resume)
    # The tree cannot be walked: each root owns only itself, so the worker reads EXTERNAL.
    monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 990003)
    await runner.poll_once()
    assert "alpha" in runner.external_sessions_by_project()  # the premise held
    assert runner.get_instance(sibling.instance_id) is not None, (
        "our own resumed bridge must not be evidence for pruning our own card"
    )


async def test_poll_attributes_starting_worktree_bridge_session_not_external(
    runner_config, monkeypatch
):
    # #713 (worktree arm): a STARTING worktree-spawn bridge runs its session in a per-session
    # worktree under <root>/.claude/worktrees/<id>. During the startup window it must attribute
    # to the bridge by containment (TRACKED), not read EXTERNAL — same race as the same-dir arm.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.STARTING,
        spawn_mode="worktree",
    )  # bridge_pid None -> not in live_projects
    runner._instances[fake.instance_id] = fake
    wt = config.projects_root / "alpha" / ".claude" / "worktrees" / "bridge-cse_x"
    wt.mkdir(parents=True, exist_ok=True)
    sess = WorkingSession(
        pid=843900,
        cwd=wt,
        kind="interactive",
        started_at=843900,
        local_uuid="u-wt",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner.external_sessions_by_project() == {}  # attributed by worktree containment
    tracked = runner.tracked_sessions_by_instance()
    key = fake.instance_id  # keyed by instance_id, not project (#1020 A3)
    assert tracked.get(key) and [s.local_uuid for s in tracked[key]] == ["u-wt"]


async def test_poll_ignores_background_session_at_stopped_cwd(runner_config, monkeypatch):
    # A `claude --bg` background session (agent view, 2.1.139+) at a STOPPED
    # project's cwd is NOT an external bridge: the stopped record must survive
    # (Resume stays available) and nothing surfaces as "external session active".
    config = runner_config[0]
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[fake.instance_id] = fake
    sess = WorkingSession(
        pid=999,
        cwd=config.projects_root / "alpha",
        kind="background",
        state="working",
        started_at=999,
        local_uuid="u-bg",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    # Kept — a bg session is not a bridge.
    assert runner.get_instance_for_project("alpha") is not None
    assert runner.external_sessions_by_project() == {}


async def test_poll_keeps_stopped_instance_without_external_session(runner_config, monkeypatch):
    # The reboot-orphan path still works: a STOPPED-resumable instance with NO live
    # session at its cwd is preserved (so Resume stays available).
    runner = _make_runner(runner_config)
    fake = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STOPPED, resume_mode="pty"
    )
    runner._instances[fake.instance_id] = fake
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [])
    await runner.poll_once()
    assert runner.get_instance_for_project("alpha") is not None  # kept — nothing live to yield to


async def test_poll_attributes_hosted_session_not_external(runner_config, monkeypatch):
    # A Clauster hosted (claustrum) session runs no bridge, so the cross-check would
    # see its live `claude` pid and mislabel it EXTERNAL/unmanaged. With the hosted
    # provider wired, it's claimed by agent_pid → HOSTED, never surfaced as external (#592).
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.RUNNING,
                claustrum_process_id="host-1",
                agent_pid=999,
            )
        ]
    )
    sess = WorkingSession(
        pid=999,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=999,
        local_uuid="u-hosted",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.HOSTED
    assert runner._sessions[0].parent_instance == "host-1"
    assert runner.external_sessions_by_project() == {}  # not double-listed as external


async def test_poll_attributes_hosted_session_by_cwd_when_no_pid(runner_config, monkeypatch):
    # Pre-CT-1 daemon: the hosted row has no agent_pid, so attribution falls back to
    # the workspace cwd — still HOSTED, still kept out of the external listing.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.RUNNING,
                claustrum_process_id="host-2",
                agent_pid=None,
            )
        ]
    )
    sess = WorkingSession(
        pid=1234,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1234,
        local_uuid="u-hosted",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.HOSTED
    assert runner.external_sessions_by_project() == {}


async def test_poll_attributes_orphan_hosted_survivor_not_external(runner_config, monkeypatch):
    # CL-8: an orphan is a CRASHED row whose agent survived a daemon restart. Its live
    # pid must still be claimed (HOSTED), or the survivor reads as EXTERNAL/unmanaged.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.CRASHED,
                is_orphan=True,
                claustrum_process_id="host-3",
                agent_pid=4321,
            )
        ]
    )
    sess = WorkingSession(
        pid=4321,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=4321,
        local_uuid="u-orphan",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.HOSTED
    assert runner.external_sessions_by_project() == {}


async def test_poll_hosted_pid_keeps_colocated_external(runner_config, monkeypatch):
    # A CT-1 hosted session (pid known) must claim ONLY its own pid, not its project
    # cwd — otherwise a genuine EXTERNAL bridge co-located at the same project path
    # would be reclassified HOSTED, hiding it from adoption and the phantom-prune.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.RUNNING,
                claustrum_process_id="host-5",
                agent_pid=900,
            )
        ]
    )
    hosted_sess = WorkingSession(
        pid=900,  # the hosted agent
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=900,
        local_uuid="u-hosted",
    )
    external_sess = WorkingSession(
        pid=901,  # an unrelated bridge in the same project dir
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=901,
        local_uuid="u-external",
    )
    monkeypatch.setattr(
        inspector, "list_working_sessions", lambda *a, **k: [hosted_sess, external_sess]
    )
    await runner.poll_once()
    by_uuid = {s.local_uuid: s for s in runner._sessions}
    assert by_uuid["u-hosted"].attribution is Attribution.HOSTED
    assert by_uuid["u-external"].attribution is Attribution.EXTERNAL
    assert "alpha" in runner.external_sessions_by_project()  # external still surfaced


async def test_poll_does_not_claim_stopped_hosted_row(runner_config, monkeypatch):
    # A STOPPED hosted row has no live process; its old pid could be reused, so it must
    # NOT be claimed — a live session at that pid is then a genuine EXTERNAL one.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.STOPPED,
                claustrum_process_id="host-4",
                agent_pid=555,
            )
        ]
    )
    sess = WorkingSession(
        pid=555,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=555,
        local_uuid="u-reused",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.EXTERNAL


async def test_poll_skips_hosted_row_without_process_id(runner_config, monkeypatch):
    # A hosted row with no claustrum_process_id can't be a claim key — it's skipped, and
    # a live session at the same cwd is left to attribute normally (EXTERNAL here).
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="alpha",
                label="hosted:alpha",
                channel="hosted",
                status=InstanceStatus.RUNNING,
                claustrum_process_id=None,
                agent_pid=42,
            )
        ]
    )
    sess = WorkingSession(
        pid=42,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=42,
        local_uuid="u",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.EXTERNAL


async def test_poll_hosted_cwd_fallback_skips_undiscovered_project(runner_config, monkeypatch):
    # Pre-CT-1 hosted row whose project isn't discovered: the cwd fallback finds no path,
    # so nothing is claimed and an unrelated live session stays EXTERNAL (no crash).
    config = runner_config[0]
    runner = _make_runner(runner_config)
    runner.set_hosted_provider(
        lambda: [
            RemoteControlInstance(
                project="ghost-project",  # not under projects_root
                label="hosted:ghost",
                channel="hosted",
                status=InstanceStatus.RUNNING,
                claustrum_process_id="host-6",
                agent_pid=None,
            )
        ]
    )
    sess = WorkingSession(
        pid=77,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=77,
        local_uuid="u",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    await runner.poll_once()
    assert runner._sessions[0].attribution is Attribution.EXTERNAL


async def test_poll_keeps_live_bridge_managed_despite_nonrunning_status(
    runner_config, monkeypatch
):
    # Ownership of a cwd is keyed on the bridge PROCESS being alive, not on the
    # instance's status. A fresh pty bridge that connected but never printed a
    # scrapeable connect URL is left pre-ready (here: ERROR) yet is still OUR live
    # process — its session must be attributed managed (TRACKED), never flagged
    # external and phantom-deleted. Regression for the "external session active"
    # misclassification of a clauster-launched pty bridge.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    # A live process whose cmdline reads as a bridge (is_live_bridge checks both the
    # PID/start-time AND a `claude … remote-control` cmdline); the extra argv tokens are
    # ignored by the sleeping stand-in.
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
    )
    try:
        fake = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.ERROR,
            resume_mode="pty",
            bridge_pid=proc.pid,
            bridge_proc_start=procutil.proc_create_time(proc.pid),
        )
        runner._instances[fake.instance_id] = fake
        sess = WorkingSession(
            pid=999,
            cwd=config.projects_root / "alpha",
            kind="interactive",
            started_at=999,
            local_uuid="u",
        )
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
        # The session's worker pid descends from the (live) bridge process — the #820
        # ownership signal. Stub the psutil walk so pid 999 reads as bridge-owned;
        # assert the runner roots ownership at the bridge's live pid.
        monkeypatch.setattr(
            procutil, "owned_pids", lambda roots: {999} if proc.pid in set(roots) else set()
        )
        await runner.poll_once()
        # Live bridge: NOT phantom-deleted.
        assert runner.get_instance_for_project("alpha") is not None
        # the session at its cwd is managed (TRACKED), so it is not surfaced as external
        assert "alpha" not in runner.external_sessions_by_project()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def test_poll_external_session_at_live_bridge_cwd_stays_external(runner_config, monkeypatch):
    # #820: an external SSH/terminal `claude` the operator ran by hand IN a live
    # bridge's project dir shares that cwd. It must stay EXTERNAL (attribution keys on
    # process ownership, not cwd) while the bridge's genuine child at the same cwd is
    # TRACKED — the mis-attribution that folded a hand-run session under the bridge.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
    )
    try:
        fake = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.RUNNING,
            resume_mode="pty",
            bridge_pid=proc.pid,
            bridge_proc_start=procutil.proc_create_time(proc.pid),
        )
        runner._instances[fake.instance_id] = fake
        cwd = config.projects_root / "alpha"
        owned = WorkingSession(
            pid=1001, cwd=cwd, kind="interactive", started_at=1, local_uuid="u-owned"
        )
        external = WorkingSession(
            pid=2002, cwd=cwd, kind="interactive", started_at=2, local_uuid="u-ext"
        )
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [owned, external])
        # The bridge owns only its real child (1001); the hand-run SSH session (2002)
        # descends from sshd/a shell, not the bridge.
        monkeypatch.setattr(
            procutil, "owned_pids", lambda roots: {1001} if proc.pid in set(roots) else set()
        )
        await runner.poll_once()
        tracked = runner.tracked_sessions_by_instance()
        # Keyed by instance_id, not project (#1020 A3).
        assert [s.local_uuid for s in tracked.get(fake.instance_id, [])] == ["u-owned"]
        assert "alpha" in runner.external_sessions_by_project()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def test_poll_inprocess_pty_session_owned_via_bridge_pid(runner_config, monkeypatch):
    # #820 review (HIGH): a single-session flag-form pty (`claude --remote-control`) can
    # report its `agents --json` pid as the BRIDGE process itself (in-process, no child
    # worker), and a reattached pty with a rotated/missing keeper sidecar contributes
    # only bridge_pid (keeper_pid None). owned_pids includes the roots themselves, so
    # such a session (pid == bridge_pid) stays TRACKED, not flipped to EXTERNAL — even
    # though the child walk is empty.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
    )
    try:
        fake = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.RUNNING,
            resume_mode="pty",
            bridge_pid=proc.pid,
            bridge_proc_start=procutil.proc_create_time(proc.pid),
        )  # keeper_pid stays None (rotated/missing sidecar)
        runner._instances[fake.instance_id] = fake
        sess = WorkingSession(
            pid=proc.pid,  # the session IS the bridge process (in-process pty)
            cwd=config.projects_root / "alpha",
            kind="interactive",
            started_at=1,
            local_uuid="u-inproc",
        )
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
        # In-process: the bridge has no child worker (empty child walk), so ownership
        # comes from the root pid itself — owned_pids returns exactly the roots.
        monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
        await runner.poll_once()
        tracked = runner.tracked_sessions_by_instance()
        # Keyed by instance_id, not project (#1020 A3).
        assert [s.local_uuid for s in tracked.get(fake.instance_id, [])] == ["u-inproc"]
        assert "alpha" not in runner.external_sessions_by_project()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def test_poll_pidless_stopped_row_never_absorbs_an_external_session(
    runner_config, monkeypatch
):
    # #820 guard for the per-instance rewrite (#1020 A3). A project can hold a pid-less
    # STOPPED/ERROR row alongside a LIVE bridge (#778 multi-bridge), and the liveness test
    # that builds the candidate list is project-level, so that dead row would otherwise be
    # a candidate. Being absent from the ownership map, it is the one `_select_owner` falls
    # back to — so an operator's hand-run `claude` in the project dir would be re-labelled
    # TRACKED under a bridge that isn't even running, and would vanish from the external
    # list (and with it the Adopt affordance) instead of surfacing.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
    )
    try:
        live = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.RUNNING,
            resume_mode="pty",
            bridge_pid=proc.pid,
            bridge_proc_start=procutil.proc_create_time(proc.pid),
        )
        dead = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.STOPPED,
        )  # no bridge_pid / keeper_pid — owns nothing
        runner._instances[live.instance_id] = live
        runner._instances[dead.instance_id] = dead
        cwd = config.projects_root / "alpha"
        hand_run = WorkingSession(
            pid=999, cwd=cwd, kind="interactive", started_at=1, local_uuid="u-handrun"
        )
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [hand_run])
        # The live bridge owns its own child only; 999 descends from sshd/a shell.
        monkeypatch.setattr(procutil, "owned_pids", lambda roots: {200})
        await runner.poll_once()
        tracked = runner.tracked_sessions_by_instance()
        assert tracked.get(dead.instance_id, []) == []
        assert tracked.get(live.instance_id, []) == []
        ext = runner.external_sessions_by_project().get("alpha", [])
        assert [s.local_uuid for s in ext] == ["u-handrun"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def test_poll_ownership_separates_colocated_bridges_at_one_cwd(runner_config, monkeypatch):
    # #820 + #1020 A3: a standard and a pty bridge (or N pty) may be co-located at one
    # project root — each owns distinct worker pids. Both children stay TRACKED (neither
    # bridge flips the other's genuine children to EXTERNAL) and a session owned by
    # neither is EXTERNAL — that is the #820 half, unchanged.
    #
    # What CHANGED for #1020 A3: each child now attributes to the bridge that actually
    # owns it, instead of both landing in one project-keyed bucket. That bucket is what
    # made the dashboard's standard-bridge row list independent interactive sessions as
    # if it owned them.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
        )
        for _ in range(2)
    ]
    try:
        ids = []
        for mode, p in zip(("pty", "pty"), procs, strict=True):
            inst = RemoteControlInstance(
                project="alpha",
                label="alpha",
                status=InstanceStatus.RUNNING,
                resume_mode=mode,
                bridge_pid=p.pid,
                bridge_proc_start=procutil.proc_create_time(p.pid),
            )
            runner._instances[inst.instance_id] = inst
            ids.append(inst.instance_id)
        cwd = config.projects_root / "alpha"
        sessions = [
            WorkingSession(pid=1001, cwd=cwd, kind="interactive", started_at=1, local_uuid="a"),
            WorkingSession(pid=2002, cwd=cwd, kind="interactive", started_at=2, local_uuid="b"),
            WorkingSession(pid=9999, cwd=cwd, kind="interactive", started_at=3, local_uuid="ext"),
        ]
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: sessions)
        # Each bridge owns one distinct child; the runner must union both roots for the
        # shared cwd before the walk sees them.
        owned_of = {procs[0].pid: 1001, procs[1].pid: 2002}
        monkeypatch.setattr(
            procutil,
            "owned_pids",
            lambda roots: {owned_of[r] for r in roots if r in owned_of},
        )
        await runner.poll_once()
        tracked = runner.tracked_sessions_by_instance()
        # Separated, one session per owning bridge — NOT one shared bucket keyed "alpha".
        assert [s.local_uuid for s in tracked.get(ids[0], [])] == ["a"]
        assert [s.local_uuid for s in tracked.get(ids[1], [])] == ["b"]
        assert "alpha" not in tracked
        ext = runner.external_sessions_by_project().get("alpha", [])
        assert [s.local_uuid for s in ext] == ["ext"]
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=5)


async def test_poll_indeterminate_ownership_fails_closed_external(runner_config, monkeypatch):
    # #820 review (Greptile P1): on a host where the process tree can't be READ
    # (AccessDenied — hidepid/hardened /proc/restricted container), owned_pids contributes
    # only the root pid, not the children. A keyed cwd still gates, so a child session the
    # walk can't prove is owned reads EXTERNAL — fail closed, never silently re-enabling
    # the cwd-only join #820 removed. (A pid-less STARTING pty is still cwd-only, above.)
    config = runner_config[0]
    runner = _make_runner(runner_config)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "claude", "remote-control"]
    )
    try:
        fake = RemoteControlInstance(
            project="alpha",
            label="alpha",
            status=InstanceStatus.RUNNING,
            resume_mode="pty",
            bridge_pid=proc.pid,
            bridge_proc_start=procutil.proc_create_time(proc.pid),
        )
        runner._instances[fake.instance_id] = fake
        sess = WorkingSession(
            pid=54321,  # a child whose ancestry the walk can't read → unprovable
            cwd=config.projects_root / "alpha",
            kind="interactive",
            started_at=1,
            local_uuid="u-unverifiable",
        )
        monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
        # AccessDenied on the tree → only the root pid is owned, not the child.
        monkeypatch.setattr(procutil, "owned_pids", lambda roots: set(roots))
        await runner.poll_once()
        assert runner.tracked_sessions_by_instance().get("alpha", []) == []
        ext = runner.external_sessions_by_project().get("alpha", [])
        assert [s.local_uuid for s in ext] == ["u-unverifiable"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def test_rediscover_overlays_persisted_state(runner_config, monkeypatch):
    config, claude_json = runner_config
    # alpha was intentionally stopped with a custom label; zeta is stale/persisted.
    _IID_ZETA = "cccccccc-0000-0000-0000-000000000001"
    _db_save(
        config.state_dir,
        {
            _IID_ALPHA: {
                "project_name": "alpha",
                "label": "my-alpha",
                "intentional_stop": True,
                "spawn_mode": "same-dir",
            },
            _IID_ZETA: {
                "project_name": "zeta",
                "label": "zeta",
                "intentional_stop": True,
                "spawn_mode": "same-dir",
            },
        },
    )
    runner = SessionRunner(config, claude_json=claude_json)

    class FakePtr:
        pid, proc_start, environment_id, session_id = 4242, "1000", "env_x", "session_x"

    # Only alpha has a live bridge; beta/gamma/zeta resolve to no pointer.
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.pointers.is_live", lambda ptr: True)
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda j: 12345.0)

    await runner.rediscover()
    insts = runner.list_instances()

    assert {i.project for i in insts} == {"alpha"}  # no phantom from a persisted-but-dead entry
    [live] = [i for i in insts if i.status is InstanceStatus.RUNNING]
    assert live.label == "my-alpha"  # persisted label overlaid
    assert live.intentional_stop is False  # a live bridge is not "stopped"
    # The live bridge gets a fresh id and the pid-less row keeps its own card (#1302).
    assert live.instance_id != _IID_ALPHA
    assert runner.get_instance(_IID_ALPHA).status is InstanceStatus.STOPPED


async def test_rediscover_standard_rebinds_newest_debug_log(runner_config, monkeypatch):
    """A rediscovered standard survivor re-binds its live tail to the newest log it wrote.

    Without this the tail source is None after a restart and `/ws/bridge-log` 1008s every
    connect — the bridge is alive but the operator is blind to its logs (#584). The live
    survivor is the most recent spawn, so the highest `<ms>-<seq>` the filename encodes (not
    its `.raw/.stderr/.keeper` siblings) is the source.
    """
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    old = log_dir / "alpha-1700000000000-0.log"
    new = log_dir / "alpha-1700000000001-1.log"  # higher <ms>-<seq> → the live survivor
    for p in (old, new):
        p.write_text("hello\n")
    # Sibling spawn-set files of the newest spawn must never be chosen as the tail source.
    for sib in (
        "alpha-1700000000001-1.raw.log",
        "alpha-1700000000001-1.stderr.log",
        "alpha-1700000000001-1.keeper.json",
    ):
        (log_dir / sib).write_text("x")
    # A SIBLING PROJECT whose name shares alpha's prefix (PROJECT_NAME_RE allows `-`): its log
    # matches the bare `alpha-*.log` glob, and binding to it would leak another project's tail.
    # Give it the highest <ms>-<seq> so a prefix-only match would wrongly win (#584 review).
    (log_dir / "alpha-2-1700000000009-1.log").write_text("NOT alpha's log\n")

    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.pointers.is_live", lambda ptr: True)
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda j: 12345.0)

    await runner.rediscover()
    inst = runner.get_instance_for_project("alpha")
    assert inst is not None
    assert inst.status is InstanceStatus.RUNNING
    assert inst.bridge_debug_log_path == new  # highest <ms>-<seq>, not a sibling
    assert inst.bridge_raw_log_path == new  # redaction off → raw == debug


def test_latest_debug_log_for_tolerates_oserror(runner_config, monkeypatch):
    """A filesystem error listing the log dir degrades to None, never raises — so a transient
    FS fault can't crash startup rediscover; the tail simply stays unbound instead (#584)."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    def boom(self, pattern):
        raise OSError("log dir unreadable")

    monkeypatch.setattr(Path, "glob", boom)
    assert runner._latest_debug_log_for("alpha") is None


def test_latest_debug_log_for_returns_none_when_no_match(runner_config):
    """No anchored `<name>-<ms>-<seq>.log` for the project → None (so the tail stays unbound
    and `/ws/bridge-log` 1008s, rather than binding a sibling's log). Covers a dir holding
    only a prefix-sharing sibling project and the project's own non-tail spawn-set kin."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-2-1700000000000-0.log").write_text("sibling project\n")
    (log_dir / "alpha-1700000000000-0.raw.log").write_text("not the public tail\n")
    assert runner._latest_debug_log_for("alpha") is None


def _dead_instance(status: InstanceStatus = InstanceStatus.STOPPED) -> RemoteControlInstance:
    """A restored-from-persistence card: right project, no log path bound (#1117)."""
    return RemoteControlInstance(instance_id="i1", project="alpha", label="alpha", status=status)


@pytest.mark.parametrize(
    "status", [InstanceStatus.STOPPED, InstanceStatus.CRASHED, InstanceStatus.ERROR]
)
def test_archived_log_path_resolves_a_dead_instance_to_the_projects_newest_log(
    runner_config, status
):
    """#1117: a stopped/crashed card carries no log path (the instances table has no column
    for one), so `clauster logs` refused the very bridge an operator wants to read. Re-derive
    the project's newest `<name>-<ms>-<seq>.log` — and only that project's."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.log").write_text("older\n")
    newest = log_dir / "alpha-1700000000001-0.log"
    newest.write_text("newest\n")
    (log_dir / "alpha-2-1700000000009-0.log").write_text("sibling project\n")

    assert runner.archived_log_path(_dead_instance(status)) == newest


def test_archived_log_path_returns_none_when_the_log_is_gone(runner_config):
    """Retention pruned (or never wrote) the project's log set → None, so the caller reports
    "nothing on disk" rather than handing back a path that fails to open."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    (config.state_dir / "logs").mkdir(parents=True, exist_ok=True)
    assert runner.archived_log_path(_dead_instance()) is None


@pytest.mark.parametrize("status", [InstanceStatus.STARTING, InstanceStatus.RUNNING])
def test_archived_log_path_declines_a_live_instance(runner_config, status):
    """A live bridge's tail is bound at spawn/reattach. Re-deriving one by project could point
    a pty session at a DIFFERENT session's log, so the fallback refuses live cards outright."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.log").write_text("someone else's\n")
    assert runner.archived_log_path(_dead_instance(status)) is None


def test_archived_log_path_prefers_the_raw_parse_source_then_the_mirror(runner_config):
    """With `logs.redact_session_url` on, the public `.log` is a redacted mirror of a private
    `.raw.log`. Prefer the raw source exactly as a live tail does — and fall back to the
    mirror when it is absent, rather than returning a path that cannot be opened."""
    config, claude_json = runner_config
    config = config.model_copy(
        update={"logs": config.logs.model_copy(update={"redact_session_url": True})}
    )
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    public = log_dir / "alpha-1700000000000-0.log"
    public.write_text("redacted mirror\n")
    assert runner.archived_log_path(_dead_instance()) == public  # no raw sibling → mirror

    raw = log_dir / "alpha-1700000000000-0.raw.log"
    raw.write_text("verbatim\n")
    assert runner.archived_log_path(_dead_instance()) == raw


async def test_adopt_leaves_log_path_unset(runner_config, monkeypatch):
    """Adopting an EXTERNAL standard bridge leaves the tail source None — Clauster never
    spawned it, so there is no Clauster-written log to bind (unlike a rediscovered
    survivor). Guards against the #584 fix wrongly grafting a stale log onto an adoptee."""
    runner = _make_runner(runner_config)
    log_dir = runner_config[0].state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.log").write_text("not mine\n")  # an unrelated bridge's log
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )

    inst = await runner.adopt("alpha")
    assert inst.bridge_debug_log_path is None
    assert inst.bridge_raw_log_path is None


async def test_rediscover_tolerates_invalid_persisted_mode(runner_config, monkeypatch):
    config, claude_json = runner_config
    _db_save(
        config.state_dir,
        {
            _IID_ALPHA: {
                "project_name": "alpha",
                "label": "alpha",
                "intentional_stop": True,
                "spawn_mode": "BOGUS",
                "permission_mode": "NOPE",
            },
        },
    )
    runner = SessionRunner(config, claude_json=claude_json)

    class FakePtr:
        pid, proc_start, environment_id, session_id = 4242, "1000", "env_x", "session_x"

    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.pointers.is_live", lambda ptr: True)
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda j: 12345.0)

    await runner.rediscover()
    inst = runner.get_instance_for_project("alpha")
    assert inst is not None  # didn't crash on the bad persisted modes
    assert inst.spawn_mode == "same-dir" and inst.permission_mode == "default"  # fell back


async def test_rediscover_tolerates_unparseable_proc_start(runner_config, monkeypatch):
    # A garbled/future-format pointer procStart must not crash startup with a bare
    # int() ValueError; it degrades to bridge_proc_start=None (cmdline-only
    # liveness), mirroring procutil.is_live_bridge so the two paths can't disagree.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    class FakePtr:
        pid, proc_start, environment_id, session_id = 4242, "not-a-number", "env_x", "session_x"

    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.pointers.is_live", lambda ptr: True)

    await runner.rediscover()  # must not raise
    inst = runner.get_instance_for_project("alpha")
    assert inst is not None  # rediscovered despite the unparseable procStart
    assert inst.bridge_proc_start is None  # degraded, not crashed


def test_reconcile_status_transitions():
    def inst(status, intentional=False):
        return RemoteControlInstance(
            project="x", label="x", status=status, intentional_stop=intentional
        )

    i = inst(InstanceStatus.RUNNING, intentional=True)
    SessionRunner._reconcile_status(i, alive=False)
    assert i.status is InstanceStatus.STOPPED

    i = inst(InstanceStatus.RUNNING, intentional=False)
    SessionRunner._reconcile_status(i, alive=False)
    assert i.status is InstanceStatus.CRASHED

    i = inst(InstanceStatus.STARTING)
    SessionRunner._reconcile_status(i, alive=True)
    # Liveness alone must NOT promote: a bridge can be alive yet never have
    # registered an environment (then it is unusable). Promotion is the
    # startup-watch's job, gated on a real environment registration.
    assert i.status is InstanceStatus.STARTING

    i = inst(InstanceStatus.STARTING, intentional=False)
    SessionRunner._reconcile_status(i, alive=False)
    assert i.status is InstanceStatus.CRASHED  # died during startup

    i = inst(InstanceStatus.RUNNING)
    SessionRunner._reconcile_status(i, alive=True)
    assert i.status is InstanceStatus.RUNNING  # unchanged


def _argv_of(instance) -> list[str]:
    """The argv the fake bridge recorded for its most recent spawn."""
    from pathlib import Path

    return json.loads(Path(str(instance.bridge_debug_log_path) + ".argv.json").read_text())


async def test_resume_reuses_modes_and_backfills_session(runner_config, monkeypatch):
    # A reconnecting bridge re-logs the environment + poll loop but NOT
    # "Created initial session", so the session id must be recovered from the
    # bridge-pointer — otherwise session_url (the primary deep link) breaks.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha", permission_mode="acceptEdits")
    assert first.status is InstanceStatus.RUNNING
    assert first.error_detail is None  # a clean start records no failure reason
    await runner.stop(first.instance_id)

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")

    class FakePtr:
        pid, proc_start = 1, "1000"
        environment_id = "env_01TESTENVAAAAAAAAAAAAAAAA"
        session_id = "session_01RESUMEDBBBBBBBBBBB"

    # accept any args: callers pass claude_projects_dir as well
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda *a, **k: FakePtr())

    resumed = await runner.resume(first.instance_id)
    assert resumed.status is InstanceStatus.RUNNING
    # session id backfilled from the pointer (the resume log omitted it)…
    assert resumed.starter_session_id == "session_01RESUMEDBBBBBBBBBBB"
    assert resumed.session_url and "session_01RESUMEDBBBBBBBBBBB" in resumed.session_url
    # …and resume reused the stored permission mode rather than the config default.
    argv = _argv_of(resumed)
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    await runner.stop(first.instance_id)


async def test_resume_keeps_recorded_mode_when_config_flips(runner_config, monkeypatch):
    # Regression: a bridge launched in "standard" must stay standard on resume
    # even if clauster.yml is later flipped to "pty" (e.g. a config edit + restart).
    # The mode is recorded on the instance at first launch; the global config only
    # seeds brand-new bridges. Without this, stop() (reads instance.resume_mode)
    # and resume() (used to re-derive from config) disagree about the same bridge.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha")
    assert first.resume_mode == "standard"
    assert first.status is InstanceStatus.RUNNING
    await runner.stop(first.instance_id)

    # Simulate editing clauster.yml -> launch_mode: pty underneath the stopped bridge.
    runner._config.claude.launch_mode = "pty"

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")

    class FakePtr:
        pid, proc_start = 1, "1000"
        environment_id = "env_01TESTENVAAAAAAAAAAAAAAAA"
        session_id = "session_01RESUMEDBBBBBBBBBBB"

    # accept any args: callers pass claude_projects_dir as well
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda *a, **k: FakePtr())

    resumed = await runner.resume(first.instance_id)
    # Honored the recorded mode: stayed standard, did not cross to the pty
    # flag form / keeper despite the config now saying pty.
    assert resumed.resume_mode == "standard"
    assert resumed.keeper_pid is None
    argv = _argv_of(resumed)
    assert "remote-control" in argv and "--remote-control" not in argv
    await runner.stop(first.instance_id)


async def test_resume_unknown_instance_rejected(runner_config):
    runner = _make_runner(runner_config)
    with pytest.raises(UnknownProject):
        # Never spawned -> nothing to resume.
        await runner.resume("00000000-0000-0000-0000-000000000000")


async def test_spawn_captures_stderr_detail_on_failure(runner_config, monkeypatch):
    # A startup failure whose reason goes only to stderr (not --debug-file) must
    # still surface: clauster routes stdout+stderr to a file and captures the tail.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stderr_error")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail and "HTTP 401" in inst.error_detail


def _slow_capture_error_detail(monkeypatch, *, text: str | None = None) -> None:
    """Make the stderr-tail read slow, so a reader during it sees the row's state."""
    real = SessionRunner._capture_error_detail

    def slow(cls, instance):
        time.sleep(0.5)
        if text is None:
            real(instance)
        else:
            instance.error_detail = text

    monkeypatch.setattr(SessionRunner, "_capture_error_detail", classmethod(slow))


def _assert_no_error_without_reason(runner) -> None:
    """Fail when any row reads ERROR before its reason is on it (TASK-544)."""
    for inst in list(runner._instances.values()):
        if inst.status is InstanceStatus.ERROR:
            assert inst.error_detail is not None, "ERROR row seen without its reason"


async def test_spawn_sets_a_failed_start_reason_with_its_status(runner_config, monkeypatch):
    # TASK-544: the spawn used to set ERROR, then flush the mirror and read the stderr tail
    # on threads, so a reader in that wait saw ERROR with no reason.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stderr_error")
    _slow_capture_error_detail(monkeypatch)
    runner = _make_runner(runner_config)
    spawn = asyncio.create_task(runner.spawn("alpha"))
    while not spawn.done():
        _assert_no_error_without_reason(runner)
        await asyncio.sleep(0.02)
    inst = await spawn
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail and "HTTP 401" in inst.error_detail


async def test_watch_deadline_sets_the_reason_with_the_status(runner_config, monkeypatch):
    # TASK-544: on the grace deadline the watch set ERROR, then read the stderr tail on a
    # thread, so a reader in that wait saw ERROR with no reason.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 0.3
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        _slow_capture_error_detail(monkeypatch, text="stderr tail")
        watch = runner._startup_watches[inst.instance_id]
        while not watch.done():
            _assert_no_error_without_reason(runner)
            await asyncio.sleep(0.02)
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "stderr tail"
    finally:
        await runner.stop(inst.instance_id)


def _lifecycle_events(runner, monkeypatch) -> list[str]:
    """Record every lifecycle event the runner emits, in order."""
    seen: list[str] = []
    real = runner._record._emit_lifecycle

    def spy(event, instance):
        seen.append(event)
        return real(event, instance)

    monkeypatch.setattr(runner._record, "_emit_lifecycle", spy)
    return seen


class _HeldWatchAsyncio:
    """``asyncio`` as ``spawn_coordinator`` sees it, with the startup watch's sleep held.

    Only a sleep in a ``startup-watch:`` task waits for ``release``; any other sleep in the
    module passes straight through, so a later sleep on the spawn path cannot hang the test.
    The global ``asyncio.sleep`` is left alone, and every other name is the real module's.
    """

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    async def sleep(self, delay: float, result=None):
        task = asyncio.current_task()
        if task is not None and task.get_name().startswith("startup-watch:"):
            await self._release.wait()
        return await asyncio.sleep(delay, result)


async def test_startup_crash_with_a_poll_in_the_gap_is_counted_once(runner_config, monkeypatch):
    # TASK-545: a poll between the bridge's death and the watch's next tick used to decide
    # the outcome behind the watch. Now the watch owns a STARTING row, and it counts and
    # announces a real startup crash exactly once, with its task-limit reason.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    # The watch's first tick waits for `release`, set after the poll below. A 1.5 s interval
    # used to stand in for that, and under a load average of 60 to 87 the kill, the wait and
    # the poll did not fit in it: the watch ticked first and reconciled the death itself.
    release = asyncio.Event()
    monkeypatch.setattr("clauster.spawn_coordinator.asyncio", _HeldWatchAsyncio(release))
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    monkeypatch.setattr(
        "clauster.poll_loop.task_limits.crash_note", lambda base: f"limit hit by {base.pid}"
    )
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha")
    proc = runner._procs[inst.instance_id]
    try:
        assert inst.status is InstanceStatus.STARTING
        runner._poll_loop._task_counts[inst.instance_id] = task_limits.TaskEventCount(
            pid=proc.pid, cgroup=Path("/nonexistent"), own=0, parent=None
        )
        proc.kill()
        await asyncio.to_thread(proc.wait, 10)
        # Four watch intervals pass before the poll, as on a loaded host. Without the gate the
        # watch ticks in this gap every time; with it, the order cannot depend on the delay.
        await asyncio.sleep(0.2)

        await runner.poll_once()  # between the death and the watch's next tick
        assert inst.status is InstanceStatus.STARTING, "the poll loop decided a watched start"
        assert runner._crash_counts.get("alpha", 0) == 0

        release.set()  # now the watch's next tick
        await runner._startup_watches[inst.instance_id]
        assert inst.status is InstanceStatus.CRASHED
        assert runner._crash_counts["alpha"] == 1
        assert events.count("crash") == 1
        assert inst.task_limit_note == f"limit hit by {proc.pid}"
        await runner.poll_once()  # the poll loop owns the row again, and does not count it twice
        assert runner._crash_counts["alpha"] == 1
        assert events.count("crash") == 1
    finally:
        release.set()  # a failed assert above must not leave the watch waiting forever
        if proc.poll() is None:
            proc.kill()
            await asyncio.to_thread(proc.wait, 10)


async def test_poll_loop_owns_a_starting_row_whose_watch_is_done(runner_config, monkeypatch):
    # TASK-545: the poll loop yields only to a watch that still runs. A watch that ended
    # (here one that never ran) leaves a dead STARTING row to the poll loop, so the crash is
    # never lost.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.inspector.list_working_sessions", lambda *a, **k: [])
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    inst = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STARTING, bridge_pid=4242
    )
    runner._instances[inst.instance_id] = inst

    async def _ended() -> None:
        return None

    watch = asyncio.create_task(_ended())
    await watch
    runner._startup_watches[inst.instance_id] = watch
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert runner._crash_counts["alpha"] == 1


async def test_watch_reconciles_an_expected_startup_exit_without_a_crash(
    runner_config, monkeypatch
):
    # TASK-545: the watch takes the poll loop's own rule. A session-mode bridge that exits is
    # STOPPED, so it is neither counted nor announced.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha", spawn_mode="session")
    assert inst.status is InstanceStatus.STARTING
    await runner.poll_once()  # this runner is the one that announces crashes
    assert runner._poll_loop.reports_crashes
    runner._procs[inst.instance_id].kill()
    await runner._startup_watches[inst.instance_id]
    assert inst.status is InstanceStatus.STOPPED
    assert runner._crash_counts.get("alpha", 0) == 0
    assert "crash" not in events


async def test_watch_death_between_its_liveness_read_and_the_markers_is_the_next_ticks(
    runner_config, monkeypatch
):
    # TASK-545: the watch reads the bridge alive, then reads the log. A death in that gap
    # used to end the row ERROR on a second liveness read (seen on a slow macOS runner). The
    # next tick now ends it by the poll loop's rule: STOPPED for a session-mode exit.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha", spawn_mode="session")
    assert inst.status is InstanceStatus.STARTING
    await runner.poll_once()  # this runner is the one that announces crashes
    proc = runner._procs[inst.instance_id]
    real_read = runner._spawner._read_markers

    def read_then_die(path):
        markers = real_read(path)
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)  # dead before the watch looks at liveness again
        return markers

    monkeypatch.setattr(runner._spawner, "_read_markers", read_then_die)
    await runner._startup_watches[inst.instance_id]
    assert inst.status is InstanceStatus.STOPPED
    assert runner._crash_counts.get("alpha", 0) == 0
    assert "crash" not in events


async def test_apply_markers_with_detail_takes_the_callers_liveness_reading(
    runner_config, monkeypatch
):
    # TASK-545: the watch hands down its own reading, so a later death is not read here.
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    await runner._spawner._apply_markers_with_detail(
        inst, bridge_log.BridgeMarkers(), _Proc(1), proc_dead=False
    )
    assert inst.status is InstanceStatus.STARTING
    assert inst.error_detail is None


async def test_apply_pty_info_with_detail_takes_the_callers_liveness_reading(
    runner_config, tmp_path
):
    # TASK-545: the pty half of the same rule. A keeper death after the watch's reading is
    # the next tick's, which reads the sidecar error or reconciles the death.
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    await runner._spawner._apply_pty_info_with_detail(
        inst, {}, _Proc(1), tmp_path / "keeper.json", keeper_dead=False
    )
    assert inst.status is InstanceStatus.STARTING
    assert inst.error_detail is None


async def test_peer_process_watch_reconciles_a_startup_crash_without_announcing(
    runner_config, monkeypatch
):
    # TASK-545 with #1104: a process that never runs the side-effecting poll (`clauster
    # mcp` keeps the watch of a bridge it spawned) only reconciles, so two processes never
    # both announce one death. The live service announces it if it adopted the row first.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha")
    assert not runner._poll_loop.reports_crashes
    runner._procs[inst.instance_id].kill()
    await runner._startup_watches[inst.instance_id]
    assert inst.status is InstanceStatus.CRASHED
    assert runner._crash_counts.get("alpha", 0) == 0
    assert "crash" not in events


async def test_poll_during_the_spawn_readiness_step_is_not_a_crash(runner_config, monkeypatch):
    # TASK-545: before its watch exists, the spawn itself owns the STARTING row. A poll while
    # the spawn reads a dead bridge's stderr must not count and announce a crash that the
    # spawn then ends as ERROR.
    import threading

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stderr_error")
    reading = threading.Event()
    release = threading.Event()
    real = SessionRunner._capture_error_detail

    def held(cls, instance):
        reading.set()
        release.wait(10)
        real(instance)

    monkeypatch.setattr(SessionRunner, "_capture_error_detail", classmethod(held))
    runner = _make_runner(runner_config)
    events = _lifecycle_events(runner, monkeypatch)
    spawn = asyncio.create_task(runner.spawn("alpha"))
    try:
        assert await asyncio.to_thread(reading.wait, 10)
        inst = next(iter(runner._instances.values()))
        assert inst.status is InstanceStatus.STARTING
        await runner.poll_once()
        assert inst.status is InstanceStatus.STARTING, "the poll loop decided a spawn's start"
    finally:
        release.set()
    inst = await spawn
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail and "HTTP 401" in inst.error_detail
    assert runner._crash_counts.get("alpha", 0) == 0
    assert "crash" not in events
    assert runner._registry._spawn_in_flight == {}


async def test_poll_loop_reconciles_a_running_row_whose_watch_still_runs(
    runner_config, monkeypatch
):
    # TASK-545: the poll loop yields only a STARTING row. A row the watch already promoted,
    # while the watch still finishes its last awaits, is the poll loop's to judge.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.inspector.list_working_sessions", lambda *a, **k: [])
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    inst = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.RUNNING, bridge_pid=4242
    )
    runner._instances[inst.instance_id] = inst
    watch = asyncio.create_task(asyncio.Event().wait())
    runner._startup_watches[inst.instance_id] = watch
    try:
        await runner.poll_once()
    finally:
        watch.cancel()
    assert inst.status is InstanceStatus.CRASHED
    assert runner._crash_counts["alpha"] == 1


class _Proc:
    """A stand-in Popen whose successive ``poll()`` reads are scripted."""

    def __init__(self, *reads):
        self._reads = list(reads)
        self.pid = 4242

    def poll(self):
        return self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]


@pytest.mark.parametrize(
    "markers",
    [
        bridge_log.BridgeMarkers(trust_error=True),  # trust refused, bridge still alive
        bridge_log.BridgeMarkers(poison_reason="archived"),  # the watch does not heal it
    ],
)
async def test_apply_markers_with_detail_reads_the_reason_for_a_live_failure(
    runner_config, monkeypatch, markers
):
    # TASK-544: every ERROR outcome gets the stderr tail before the row reads ERROR, also
    # the ones where the bridge is still alive.
    monkeypatch.setattr(
        SessionRunner,
        "_capture_error_detail",
        classmethod(lambda cls, inst: setattr(inst, "error_detail", "stderr tail")),
    )
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    await runner._spawner._apply_markers_with_detail(inst, markers, _Proc(None))
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail == "stderr tail"


async def test_apply_markers_with_detail_reads_liveness_once(runner_config, monkeypatch):
    # TASK-544: a death after the one liveness read is the next tick's, so the row never
    # ends ERROR on a death this step fetched no reason for.
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    await runner._spawner._apply_markers_with_detail(
        inst, bridge_log.BridgeMarkers(), _Proc(None, 1)
    )
    assert inst.status is InstanceStatus.STARTING
    assert inst.error_detail is None


async def test_crash_note_keeps_the_baseline_when_its_reader_is_cancelled(
    runner_config, monkeypatch
):
    # TASK-545: a watch cancelled in the task-limit read leaves the baseline, so the poll
    # loop that then takes the crash still gives its reason.
    import threading

    started, release = threading.Event(), threading.Event()

    def held(base):
        started.set()
        release.wait(10)
        return "note"

    monkeypatch.setattr("clauster.poll_loop.task_limits.crash_note", held)
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha")
    base = task_limits.TaskEventCount(pid=7, cgroup=Path("/nonexistent"), own=0, parent=None)
    runner._poll_loop._task_counts[inst.instance_id] = base
    reader = asyncio.create_task(runner._poll_loop.crash_note(inst, 7))
    assert await asyncio.to_thread(started.wait, 10)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    release.set()
    assert runner._poll_loop._task_counts[inst.instance_id] is base
    assert await runner._poll_loop.crash_note(inst, 7) == "note"
    assert inst.instance_id not in runner._poll_loop._task_counts
    assert await runner._poll_loop.crash_note(inst, 7) is None


async def test_watch_reads_the_crash_note_before_the_row_reads_crashed(runner_config, monkeypatch):
    # TASK-545: no reader sees the CRASHED row without its task-limit reason. The row stays
    # STARTING while the watch reads it, and turns CRASHED with the note in one step.
    import threading

    started, release = threading.Event(), threading.Event()

    def held(base):
        started.set()
        release.wait(10)
        return "note"

    monkeypatch.setattr("clauster.poll_loop.task_limits.crash_note", held)
    runner = _make_runner(runner_config)
    runner._poll_loop._reports_crashes = True
    inst = RemoteControlInstance(
        project="alpha", label="alpha", status=InstanceStatus.STARTING, bridge_pid=7
    )
    runner._poll_loop._task_counts[inst.instance_id] = task_limits.TaskEventCount(
        pid=7, cgroup=Path("/nonexistent"), own=0, parent=None
    )
    ending = asyncio.create_task(runner._spawner._reconcile_startup_death(inst))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        assert inst.status is InstanceStatus.STARTING
    finally:
        release.set()
    await ending
    assert inst.status is InstanceStatus.CRASHED
    assert inst.task_limit_note == "note"
    assert runner._crash_counts["alpha"] == 1


def test_capture_error_detail_no_log_is_noop():
    inst = RemoteControlInstance(project="x", label="x", bridge_debug_log_path=None)
    SessionRunner._capture_error_detail(inst)  # must not raise
    assert inst.error_detail is None


def test_capture_error_detail_unreadable_is_noop(tmp_path):
    # stderr sibling is a directory -> read_text raises OSError -> swallowed.
    log = tmp_path / "b.log"
    (tmp_path / "b.stderr.log").mkdir()
    inst = RemoteControlInstance(project="x", label="x", bridge_debug_log_path=log)
    SessionRunner._capture_error_detail(inst)
    assert inst.error_detail is None


def test_capture_error_detail_redacts_session_tokens(tmp_path):
    # error_detail is the bridge's captured stdout+stderr tail, now surfaced inline in the UI
    # (#313). The startup banner prints env_/session_/cse_ bearer-credential ids; a crash after
    # the banner would otherwise paint a LIVE token onto the project card. Capture must redact
    # (same posture as the at-rest log mirror) and strip ANSI first so an escape-split id can't
    # slip through.
    log = tmp_path / "b.log"
    (tmp_path / "b.stderr.log").write_text(
        "Created initial session session_01ARZ3NDEKTSV4RRFFQ69G5FAV\n"
        "\x1b[31menv_01BX5ZZKBKACTAV9WEVGEMMVRZ\x1b[0m failed to start\n",
        encoding="utf-8",
    )
    inst = RemoteControlInstance(project="x", label="x", bridge_debug_log_path=log)
    SessionRunner._capture_error_detail(inst)
    assert inst.error_detail is not None
    assert "session_01ARZ3NDEKTSV4RRFFQ69G5FAV" not in inst.error_detail
    assert "env_01BX5ZZKBKACTAV9WEVGEMMVRZ" not in inst.error_detail
    assert "<redacted>" in inst.error_detail  # ids masked, not dropped
    assert "\x1b[" not in inst.error_detail  # ANSI stripped
    # ...but the failure reason must SURVIVE redaction — masking secrets must not wipe the
    # diagnostic context the card exists to show (CodeRabbit).
    assert "Created initial session" in inst.error_detail
    assert "failed to start" in inst.error_detail


def test_capture_error_detail_masks_a_secret_flag_value(tmp_path):
    # TASK-569: the stderr tail is bridge log text, so it gets the bridge log's flag mask.
    log = tmp_path / "b.log"
    (tmp_path / "b.stderr.log").write_text(
        "MCP server demo: started with --token tk4492secret\n", encoding="utf-8"
    )
    inst = RemoteControlInstance(project="x", label="x", bridge_debug_log_path=log)
    SessionRunner._capture_error_detail(inst)
    assert inst.error_detail == "MCP server demo: started with --token <redacted>"


def test_flush_redacted_mirror_masks_a_secret_flag_value(runner_config, tmp_path):
    # TASK-569: the public copy of the bridge log masks what the bridge-log stream masks.
    runner = _make_runner(runner_config)
    raw, public = tmp_path / "b.raw.log", tmp_path / "b.log"
    raw.write_text('MCP server "demo": args ["--token","tk4492secret"]\n', encoding="utf-8")
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_raw_log_path=raw,
        bridge_debug_log_path=public,
    )
    runner._flush_redacted_mirror(inst)
    assert public.read_text(encoding="utf-8") == 'MCP server "demo": args ["--token",<redacted>]\n'


def test_read_markers_tolerates_non_utf8_bytes(tmp_path):
    # The debug log is raw bridge output; a stray non-UTF-8 byte must NOT raise
    # UnicodeDecodeError (a ValueError, which the read's OSError guard would not
    # catch) and lose every marker — markers around the garbage still parse.
    log = tmp_path / "bridge.log"
    log.write_bytes(
        b"[bridge:work] Starting poll loop spawnMode=same-dir environmentId=env_ABC123\n"
        b"garbage: \xff\xfe\x80 not utf-8\n"
    )
    markers = SessionRunner._read_markers(log)
    assert markers.poll_loop_started is True
    assert markers.environment_id == "env_ABC123"


def test_read_sidecar_non_utf8_returns_none(tmp_path):
    # A non-UTF-8 sidecar raises UnicodeDecodeError (a ValueError) on read; the
    # invalid -> None contract must hold so readiness polling isn't broken.
    sidecar = tmp_path / "x.keeper.json"
    sidecar.write_bytes(b"\xff\xfe\x00not utf-8")
    assert SessionRunner._read_sidecar(sidecar) is None


@pytest.mark.parametrize(
    "payload",
    [
        # Deeply-nested JSON raises RecursionError, which is not a ValueError at all.
        pytest.param("[" * 100_000, id="deeply-nested"),
        # A >4300-digit int literal raises a bare ValueError, not a JSONDecodeError.
        pytest.param("1" * 5000, id="oversized-int"),
    ],
)
def test_read_sidecar_unparseable_returns_none(tmp_path, payload):
    # The sidecar is read inside rediscover and readiness polling; either escaping here
    # took the caller down instead of skipping one unreadable sidecar.
    sidecar = tmp_path / "x.keeper.json"
    sidecar.write_text(payload, encoding="utf-8")
    assert SessionRunner._read_sidecar(sidecar) is None


async def test_poll_forever_continues_after_unexpected_error(runner_config, monkeypatch, caplog):
    # An unexpected error from poll_once is caught by the loop and never propagated, so
    # crash-detection/reconciliation survives a one-off failure; the loop reaches its
    # sleep (which we make exit the test). Mirrors the metrics loop's regression test.
    runner = _make_runner(runner_config)

    async def _boom():
        raise RuntimeError("unexpected")

    # #1157: `_poll_forever` lives in PollLoop and calls its OWN `poll_once` + `asyncio.sleep`,
    # so patch the collaborator's method and the poll_loop module's asyncio, and read the log
    # under the poll_loop logger.
    monkeypatch.setattr(runner._poll_loop, "poll_once", _boom)
    monkeypatch.setattr("clauster.poll_loop.asyncio.sleep", _raise_cancelled)
    with caplog.at_level(logging.ERROR, logger="clauster.poll_loop"):
        with pytest.raises(asyncio.CancelledError):  # only the sleep's cancel escapes
            await runner._poll_forever()
    # The swallow path must stay observable — a refactor dropping the log is caught here.
    assert any("poll_once failed; continuing" in r.message for r in caplog.records)


async def test_poll_forever_propagates_cancel_from_poll(runner_config, monkeypatch):
    # A CancelledError from poll_once itself is re-raised (not swallowed by the loop),
    # so task cancellation stops the poll loop promptly. Mirrors the metrics loop test.
    runner = _make_runner(runner_config)

    async def _cancel():
        raise asyncio.CancelledError

    # #1157: patch PollLoop's own `poll_once` — the delegator's target — so the cancel
    # actually propagates out of the loop.
    monkeypatch.setattr(runner._poll_loop, "poll_once", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await runner._poll_forever()


# ----- get_instance_for_project mirrors the project-keyed display (#778) -----


def _seed(runner, project, *, mode, status):
    inst = RemoteControlInstance(project=project, label=project, resume_mode=mode, status=status)
    runner._instances[inst.instance_id] = inst
    return inst


def test_get_instance_for_project_mirrors_displayed_instance(runner_config):
    """The name fallback targets the instance the project-keyed client displays.

    The pre-#779 dashboard folds ``GET /api/instances`` as ``map[project] = row`` —
    the LAST-registered row wins the project card — and sends the project name on
    Stop/Resume/Forget/QR. The resolver must pick exactly that displayed instance,
    in ANY status: a "smarter" pick (a live bridge, the oldest row) can act on a
    bridge the operator cannot see (Greptile P1 on #797) — e.g. Resume of the
    displayed stopped pty card bouncing off a hidden live standard bridge.
    """
    runner = _make_runner(runner_config)
    _seed(runner, "alpha", mode="standard", status=InstanceStatus.RUNNING)
    stopped_pty = _seed(runner, "alpha", mode="pty", status=InstanceStatus.STOPPED)
    # The stopped pty registered LAST → it owns the project card (a resumable card
    # in the UI); name-identity actions must target it, not the live standard.
    assert runner.get_instance_for_project("alpha") is stopped_pty
    # A newer registration takes over the card — and with it, name-identity actions.
    newest = _seed(runner, "alpha", mode="pty", status=InstanceStatus.RUNNING)
    assert runner.get_instance_for_project("alpha") is newest
    assert runner.get_instance_for_project("ghost") is None


def test_has_running_instance_sees_running_pty_behind_stale_display(runner_config):
    """The liveness flag must not miss a RUNNING pty hidden behind the displayed card (#778).

    ``get_instance_for_project`` mirrors the client's last-registered display pick —
    which can be a stopped/starting row while another instance for the project is
    RUNNING — so ``_bridge_running`` routes through this any-RUNNING scan instead.
    """
    runner = _make_runner(runner_config)
    _seed(runner, "alpha", mode="standard", status=InstanceStatus.STARTING)
    assert runner.has_running_instance("alpha") is False  # nothing RUNNING yet
    running_pty = _seed(runner, "alpha", mode="pty", status=InstanceStatus.RUNNING)
    stopped = _seed(runner, "alpha", mode="standard", status=InstanceStatus.STOPPED)
    # The displayed (last-registered) card is the stopped standard — the RUNNING
    # pty behind it must still flip the liveness flag.
    assert runner.get_instance_for_project("alpha") is stopped
    assert runner.get_instance_for_project("alpha") is not running_pty
    assert runner.has_running_instance("alpha") is True
    assert runner.has_running_instance("beta") is False


# ----- audited coverage gaps (2026-07 audit) ----------------------------


async def test_spawn_ensure_helpers_unchanged_skips_info_logs(runner_config, monkeypatch):
    # runner.py 832->845 + 850->862: when both pre-spawn ensure helpers report "no
    # change" (flags already set, hook already installed), spawn proceeds without
    # the changed-state info logs and still latches both once-per-runner gates.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config.claude.resume_recap = True
    monkeypatch.setattr(
        "clauster.spawn_coordinator.ensure_remote_control_enabled", lambda p: False
    )
    monkeypatch.setattr("clauster.spawn_coordinator.ensure_recap_hook_installed", lambda p: False)
    runner = SessionRunner(config, claude_json=claude_json)

    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert runner._rc_setting_ensured and runner._recap_hook_ensured
    await runner.stop(inst.instance_id)


async def test_spawn_survives_ensure_helper_write_failures(runner_config, monkeypatch, caplog):
    # runner.py 838-844 + 856-861: both pre-spawn writes are best-effort — an OSError
    # writing either ~/.claude.json flag or the recap hook WARNS (never silent) and
    # the spawn continues; the startup watch stays the honest failure gate.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config.claude.resume_recap = True

    def _readonly(path):
        raise OSError("read-only filesystem")

    monkeypatch.setattr("clauster.spawn_coordinator.ensure_remote_control_enabled", _readonly)
    monkeypatch.setattr("clauster.spawn_coordinator.ensure_recap_hook_installed", _readonly)
    runner = SessionRunner(config, claude_json=claude_json)

    with caplog.at_level("WARNING", logger="clauster.runner"):
        inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING  # the spawn was not failed over it
    assert any("could not pre-enable remote control" in r.message for r in caplog.records)
    assert any("could not install resume-recap hook" in r.message for r in caplog.records)
    await runner.stop(inst.instance_id)


@pytest.mark.parametrize(
    "content",
    [
        # RecursionError, which is not a ValueError at all.
        pytest.param(b"[" * 100_000, id="deeply-nested"),
        # A bare ValueError, not a JSONDecodeError.
        pytest.param(b'{"n": ' + b"1" * 5000 + b"}", id="oversized-int"),
        pytest.param(b"not valid json {{{", id="malformed"),
        pytest.param(b"\xff\xfe\x00not utf-8", id="non-utf8"),
    ],
)
async def test_spawn_survives_an_unparseable_settings_json_and_leaves_it_intact(
    runner_config, monkeypatch, caplog, content
):
    # The real installer, on a real file. A deeply-nested file used to fail the spawn,
    # and the other three were replaced by just the hook block, which dropped every other
    # user setting. Now the installer refuses to write, the best-effort arm warns, the
    # spawn runs, and the user's file is byte-identical.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    config.claude.resume_recap = True
    monkeypatch.setattr(
        "clauster.spawn_coordinator.ensure_remote_control_enabled", lambda p: False
    )
    settings = claude_json.parent / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(content)
    runner = SessionRunner(config, claude_json=claude_json)

    with caplog.at_level("WARNING", logger="clauster.spawn_coordinator"):
        inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert any("could not install resume-recap hook" in r.message for r in caplog.records)
    assert settings.read_bytes() == content
    assert runner._recap_hook_ensured is True
    await runner.stop(inst.instance_id)


@pytest.mark.parametrize(
    "payload",
    [
        # Deeply-nested JSON raises RecursionError, which is not a ValueError at all.
        pytest.param("[" * 100_000, id="deeply-nested"),
        # A >4300-digit int literal raises a bare ValueError, not a JSONDecodeError.
        pytest.param('{"n": ' + "1" * 5000 + "}", id="oversized-int"),
    ],
)
async def test_remote_control_pre_enable_degrades_on_unparseable_claude_json(
    runner_config, caplog, payload
):
    # The real ensure_remote_control_enabled, on a real ~/.claude.json it cannot parse.
    # _read_claude_json lets both errors escape on purpose, so it never rewrites a file it
    # could not read; the best-effort arm caught only OSError, so they escaped the spawn
    # too. Now the arm warns and latches, and the file is left byte-identical.
    config, claude_json = runner_config
    config.claude.auto_enable_remote_control = True
    config.claude.resume_recap = False
    claude_json.write_text(payload, encoding="utf-8")
    runner = SessionRunner(config, claude_json=claude_json)

    with caplog.at_level("WARNING", logger="clauster.spawn_coordinator"):
        await runner._spawner._ensure_claude_side_settings()
    assert runner._rc_setting_ensured is True
    assert any("could not pre-enable remote control" in r.message for r in caplog.records)
    assert claude_json.read_text(encoding="utf-8") == payload


def test_read_markers_vanished_log_returns_empty(tmp_path):
    # runner.py 1686-1687: a bridge log that vanished (rotation/cleanup race) parses
    # to empty markers instead of raising — readiness polling must survive it.
    markers = SessionRunner._read_markers(tmp_path / "gone.log")
    assert markers == bridge_log.BridgeMarkers()


async def test_start_startup_watch_replaces_prior_watch(runner_config, monkeypatch):
    # runner.py 1795-1796: re-arming the watch for the same instance (respawn during
    # a still-running watch) cancels the old task — never two watches racing to
    # reconcile the same instance.
    runner = _make_runner(runner_config)

    async def _idle(_instance_id: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(runner._spawner, "_watch_startup", _idle)
    runner._start_startup_watch("iid-1")
    first = runner._startup_watches["iid-1"]
    runner._start_startup_watch("iid-1")
    second = runner._startup_watches["iid-1"]
    assert second is not first
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert first.cancelled()
    second.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await second


async def test_watch_startup_returns_when_instance_vanishes(runner_config, monkeypatch):
    # runner.py 1826-1827: the watch wakes to find the instance gone (stopped or
    # forgotten mid-startup) and exits instead of watching a ghost forever.
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.01)
    runner = _make_runner(runner_config)
    await asyncio.wait_for(runner._watch_startup("ghost"), timeout=2.0)


async def test_watch_startup_returns_when_log_path_missing(runner_config, monkeypatch):
    # runner.py 1832-1834: a STARTING instance with a live proc but no debug-log path
    # has nothing to read markers from — the watch defers to the poll loop (returns)
    # rather than spinning or inventing a status.
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.01)
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.STARTING)
    runner._instances[inst.instance_id] = inst

    class _Alive:
        def poll(self):
            return None

    runner._procs[inst.instance_id] = cast(subprocess.Popen, _Alive())
    await asyncio.wait_for(runner._watch_startup(inst.instance_id), timeout=2.0)
    assert inst.status is InstanceStatus.STARTING  # untouched; the poll loop owns it now


async def test_poll_once_reaps_keeper_pid(runner_config, monkeypatch):
    # runner.py 2399-2400: a pty keeper is Clauster's direct child — poll_once must
    # reap its pid when set, or an organically-exited keeper lingers as a zombie.
    runner = _make_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        resume_mode="pty",
        keeper_pid=54321,
        bridge_pid=None,
    )
    runner._instances[inst.instance_id] = inst
    reaped: list[int] = []
    monkeypatch.setattr(procutil, "reap_if_exited", reaped.append)
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [])
    await runner.poll_once()
    assert reaped == [54321]  # keeper reaped; bridge_pid None short-circuits the rest


async def test_poll_once_crosscheck_failure_warns_and_returns(runner_config, monkeypatch, caplog):
    # runner.py 2435-2436: a failing `claude agents --json` probe must not kill the
    # poll loop NOR pass silently — it warns and returns, leaving liveness intact.
    runner = _make_runner(runner_config)

    def _boom(*a, **k):
        raise OSError("agents probe wedged")

    monkeypatch.setattr(inspector, "list_working_sessions", _boom)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        await runner.poll_once()
    assert any(
        "cross-check failed" in r.message and "agents probe wedged" in r.message
        for r in caplog.records
    )


async def test_shutdown_cancels_pending_startup_watches(runner_config, monkeypatch):
    # runner.py 2854-2856: shutdown cancels in-flight startup watches (bridges stay
    # running, detached) so uvicorn's graceful stop never waits on a watch task.
    runner = _make_runner(runner_config)

    async def _idle(_instance_id: str) -> None:
        await asyncio.Event().wait()

    async def _done(_instance_id: str) -> None:
        return

    monkeypatch.setattr(runner._spawner, "_watch_startup", _idle)
    runner._start_startup_watch("iid-1")
    task = runner._startup_watches["iid-1"]
    # An already-finished watch sits beside the pending one: shutdown must skip
    # cancelling it (no-op) while still cancelling the live watch and clearing both.
    done_task = asyncio.create_task(_done("iid-2"))
    await done_task
    runner._startup_watches["iid-2"] = done_task
    await runner.shutdown()
    assert runner._startup_watches == {}
    assert not done_task.cancelled()  # the finished watch was left alone
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


def test_backfill_starter_session_without_log_path_is_noop(runner_config):
    # runner.py 1760->exit: no pointer and no log path at all -> nothing to recover
    # the session id from; the backfill leaves it None instead of raising.
    inst = RemoteControlInstance(project="alpha", label="alpha")
    SessionRunner._backfill_starter_session(inst, runner_config[0].projects_root / "alpha")
    assert inst.starter_session_id is None


def test_backfill_starter_session_log_without_marker_is_noop(runner_config, tmp_path):
    # runner.py 1762->exit: a log that exists but carries no Unarchive/session marker
    # yields an empty sid — the backfill must not invent one.
    logf = tmp_path / "b.log"
    logf.write_text("no session markers here\n")
    inst = RemoteControlInstance(project="alpha", label="alpha", bridge_debug_log_path=logf)
    SessionRunner._backfill_starter_session(inst, runner_config[0].projects_root / "alpha")
    assert inst.starter_session_id is None


def test_popen_win32_detaches_with_new_process_group(runner_config, monkeypatch, tmp_path):
    # runner.py 1335-1344: the Windows spawn variant — CREATE_NEW_PROCESS_GROUP makes
    # the bridge addressable by CTRL_BREAK for graceful stop, and stdin is detached
    # so a wrapping cmd.exe can never block on an interactive prompt.
    captured: dict = {}

    class _FakeProc:
        pid = 4321

    def _fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    runner = _make_runner(runner_config)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    # Migrated for #1157: _popen moved to BridgeLaunch, so it resolves the bare-name
    # `resolve_binary` from clauster.bridge_launch's namespace, not clauster.runner's.
    monkeypatch.setattr("clauster.bridge_launch.resolve_binary", lambda b: b)
    # The append-only open has its own Windows leg (tests/test_stderr_log_cap.py); this
    # POSIX host has no `_winapi`, so open the capture file plainly here.
    monkeypatch.setattr(
        "clauster.bridge_launch.open_capture_fd",
        lambda p: os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    runner._popen(
        runner_config[0].projects_root / "alpha",
        tmp_path / "b.log",
        "alpha",
        "same-dir",
        "default",
    )
    assert captured["creationflags"] == 0x00000200
    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["stderr"] is subprocess.STDOUT


def test_conpty_keeper_available_false_on_posix():
    from clauster import runner as runner_mod

    assert runner_mod._conpty_keeper_available() is False


def test_conpty_keeper_available_true_when_winpty_imports(monkeypatch):
    # Force the win32 branch on this POSIX host and inject an importable ``winpty``:
    # the real function reaches its ``import winpty`` -> ``return True`` path.
    import types

    from clauster import runner as runner_mod

    monkeypatch.setattr(runner_mod.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winpty", types.ModuleType("winpty"))
    assert runner_mod._conpty_keeper_available() is True


def test_conpty_keeper_available_false_when_winpty_import_fails(monkeypatch):
    # win32 branch, but ``import winpty`` raises (mapped to None in sys.modules): the
    # real ``except`` arm fails closed to False (no keeper -> Server Mode fallback).
    from clauster import runner as runner_mod

    monkeypatch.setattr(runner_mod.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winpty", None)
    assert runner_mod._conpty_keeper_available() is False


def test_popen_keeper_win32_detaches_process(runner_config, monkeypatch, tmp_path):
    # The Windows keeper detaches with DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP so it
    # survives a Clauster restart (start_new_session is a POSIX no-op on Windows).
    captured: dict = {}

    class _FakeProc:
        pid = 4321

    def _fake_popen(cmd, **kwargs):
        captured.update(kwargs, cmd=cmd)
        return _FakeProc()

    runner = _make_runner(runner_config)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 0x00000008, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(sys, "platform", "win32")
    project = runner_config[0].projects_root / "alpha"
    runner._popen_keeper(
        project,
        tmp_path / "b.keeper.json",
        ["claude", "--remote-control"],
        state_dir=tmp_path / "state",
    )
    # The keeper starts in its sidecar's directory, never the project (TASK-616). The
    # bridge still gets the project through the keeper's `--cwd`.
    assert captured["cwd"] == str(tmp_path)
    assert captured["cmd"][captured["cmd"].index("--cwd") + 1] == str(project)
    assert captured["creationflags"] == (0x00000008 | 0x00000200)
    assert "start_new_session" not in captured
    assert captured["stdin"] is subprocess.DEVNULL


def test_is_pty_mode_win32_falls_back_without_pywinpty(runner_config, monkeypatch):
    from clauster import runner as runner_mod

    runner = _make_runner(runner_config)
    monkeypatch.setattr(runner_mod.sys, "platform", "win32")
    monkeypatch.setattr(runner_mod, "_conpty_keeper_available", lambda: False)
    assert runner._is_pty_mode(requested="pty") is False  # Server Mode fallback


def test_is_pty_mode_win32_honors_pty_with_pywinpty(runner_config, monkeypatch):
    from clauster import runner as runner_mod

    runner = _make_runner(runner_config)
    monkeypatch.setattr(runner_mod.sys, "platform", "win32")
    monkeypatch.setattr(runner_mod, "_conpty_keeper_available", lambda: True)
    assert runner._is_pty_mode(requested="pty") is True  # ConPTY keeper honored
    assert runner._is_pty_mode(requested="standard") is False


# ----- #867 L4: stale-pointer prune -----------------------------------------------


def _age(pointer: Path, days: int) -> None:
    old = time.time() - days * 86400
    os.utime(pointer, (old, old))


def _prune_cutoff() -> float:
    return time.time() - _STALE_POINTER_TTL_SECONDS


def test_prune_clears_aged_nonlive_pointer(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    _age(pointer, 20)  # older than the 14-day TTL
    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())
    assert _anchor_dropped(pointer)


def test_prune_keeps_recent_pointer(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")  # fresh mtime
    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())
    assert _anchor_kept(pointer)  # a recent pointer may still back a resume


def test_prune_keeps_live_pointer(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    _age(pointer, 20)
    monkeypatch.setattr(pointers, "is_live", lambda ptr: True)  # a live owner
    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())
    assert _anchor_kept(pointer)  # never prune a live bridge's pointer


def test_prune_skips_project_symlinked_outside_root(runner_config, tmp_path_factory):
    # #871 review: a symlink under projects_root that resolves OUTSIDE it must not have its
    # (out-of-tree) pointer pruned — that pointer isn't clauster's to GC.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    outside = tmp_path_factory.mktemp("outside_proj")  # a sibling of projects_root, not under it
    (config.projects_root / "linked").symlink_to(outside)
    pdir = runner._claude_projects_dir / pointers.sanitize_cwd(outside.resolve())
    pdir.mkdir(parents=True, exist_ok=True)
    pointer = pdir / "bridge-pointer.json"
    pointer.write_text(
        json.dumps(
            {
                "sessionId": "session_x",
                "environmentId": "env_x",
                "source": "standalone",
                "pid": 81750,
                "procStart": "2590192",
            }
        )
    )
    _age(pointer, 30)
    runner._prune_one_pointer(config.projects_root / "linked", _prune_cutoff())
    assert _anchor_kept(pointer)  # escaped projects_root -> left intact


def test_prune_noop_without_pointer(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._prune_one_pointer(
        config.projects_root / "alpha", _prune_cutoff()
    )  # no pointer -> no raise


def test_prune_tolerates_clear_oserror(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    _age(pointer, 20)

    def _boom(*_a, **_k):
        raise OSError("io error")

    monkeypatch.setattr("clauster.pointers.clear_pointer", _boom)
    runner._prune_one_pointer(
        config.projects_root / "alpha", _prune_cutoff()
    )  # logged, not raised


def test_prune_tolerates_stat_oserror(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    _write_nonlive_pointer(runner, "alpha")
    real_stat = Path.stat

    def _boom(self, **kw):  # only the pointer stat errors; everything else is real
        if self.name == "bridge-pointer.json":
            raise OSError("stat failed")
        return real_stat(self, **kw)

    monkeypatch.setattr(Path, "stat", _boom)
    runner._prune_one_pointer(
        config.projects_root / "alpha", _prune_cutoff()
    )  # logged, not raised


def test_prune_logs_tolerates_stat_oserror(runner_config, monkeypatch):
    # A per-file stat() OSError inside _prune_logs' _stat closure (a TOCTOU race) is
    # skipped, not raised: the aged set still dates off its surviving sibling and is
    # pruned, and the fresh set survives. Default retention keeps age-pruning at 30d.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    aged = runner._log_dir / "alpha-1000-0.log"
    aged_raw = runner._log_dir / "alpha-1000-0.raw.log"  # same spawn set as `aged`
    fresh = runner._log_dir / "beta-2000-0.log"
    for p in (aged, aged_raw, fresh):
        p.write_text("x")
    old = time.time() - 40 * 86400  # older than the 30-day default
    os.utime(aged, (old, old))
    os.utime(aged_raw, (old, old))

    real_stat = Path.stat

    def _boom(self, *a, **k):
        # aged_raw's stat fails wherever it's called. To pin the failure to the
        # _stat() closure (not the is_file() listing filter -- 3.12's is_file() stats
        # bare, 3.13's doesn't), is_file() is stubbed below so the listing never stats.
        if self.name == "alpha-1000-0.raw.log":
            raise OSError("stat failed")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "is_file", lambda self, **k: True)  # temp dir holds only test files
    monkeypatch.setattr(Path, "stat", _boom)
    runner._prune_logs(protected=set())  # tolerated, not raised
    monkeypatch.undo()  # restore real stat/is_file so the existence asserts below are honest

    assert not aged.exists()  # aged set still dated off `aged` and pruned
    assert not aged_raw.exists()  # its sibling went with the set despite the stat error
    assert fresh.exists()  # the fresh set survived


def test_prune_clear_returns_false_is_noop(runner_config, monkeypatch):
    # Race guard: the pointer vanished between the stat and the clear -> clear returns False.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    _age(pointer, 20)
    monkeypatch.setattr("clauster.pointers.clear_pointer", lambda *a, **k: False)
    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())  # no raise, no log


async def test_prune_stale_pointers_scans_projects(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    _age(pointer, 30)
    await runner._prune_stale_pointers()
    assert _anchor_dropped(pointer)  # the startup GC found + pruned it


async def test_prune_stale_pointers_tolerates_discover_error(runner_config, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    def _boom(*_a, **_k):
        raise OSError("cannot list")

    # _prune_stale_pointers moved to BridgePrune (#1157), which resolves the bare
    # discover_projects_cached name in its OWN module namespace — patch it there, not on
    # clauster.runner, or this stub would miss and the test pass vacuously.
    monkeypatch.setattr("clauster.bridge_prune.discover_projects_cached", _boom)
    await runner._prune_stale_pointers()  # logged, not raised


async def test_prune_stale_pointers_tolerates_per_project_error(runner_config, monkeypatch):
    # An unexpected per-project error (e.g. a resolve() symlink loop) must not abort the GC.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)

    def _boom(*_a, **_k):
        raise RuntimeError("symlink loop")

    # _prune_stale_pointers moved to BridgePrune (#1157) and calls its OWN
    # _prune_one_pointer, so patch the collaborator (runner._prune), not the runner façade —
    # a façade-instance patch would not be seen by the collaborator's internal call.
    monkeypatch.setattr(runner._prune, "_prune_one_pointer", _boom)
    await runner._prune_stale_pointers()  # logged per project, never raised


# --------------------------------------------------------------------------- #
# poll_once(side_effects=False): observation without announcement (#1104)
# --------------------------------------------------------------------------- #
def _crashing_runner(runner_config, monkeypatch):
    """A runner holding one RUNNING instance whose process is dead."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.inspector.list_working_sessions", lambda *a, **k: [])
    runner._instances["iid-a"] = RemoteControlInstance(
        instance_id="iid-a",
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        bridge_pid=4242,
    )
    return runner


async def test_poll_once_observing_reports_a_crash_without_announcing_it(
    runner_config, monkeypatch
):
    # #1104. The MCP read path needs poll_once's `agents --json` cross-check, but a
    # one-shot reader has no standing to announce a death: the live service is already
    # tracking that bridge and would fire its own event, so both firing double-notifies
    # the operator for one crash — from a tool documented as read-only.
    runner = _crashing_runner(runner_config, monkeypatch)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    emitted: list[str] = []
    # #1157: the poll path emits through `runner._record._emit_lifecycle` (PollLoop calls the
    # RecordFacade directly), so patch the collaborator the loop actually reaches.
    monkeypatch.setattr(runner._record, "_emit_lifecycle", lambda e, i: emitted.append(e))

    await runner.poll_once(side_effects=False)

    inst = runner.get_instance("iid-a")
    assert inst is not None
    assert inst.status is InstanceStatus.CRASHED, "an observing poll must still SEE the crash"
    assert emitted == [], "an observing poll must not fire a lifecycle event"


async def test_poll_once_default_still_announces_a_crash(runner_config, monkeypatch):
    # Differential control for the test above: same setup, default flag. Without this,
    # `side_effects=False` could be the only behaviour and nothing would notice.
    runner = _crashing_runner(runner_config, monkeypatch)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    emitted: list[str] = []
    # #1157: patch the collaborator the poll path reaches (see the sibling test above).
    monkeypatch.setattr(runner._record, "_emit_lifecycle", lambda e, i: emitted.append(e))

    await runner.poll_once()

    assert emitted == ["crash"], "the poll loop must still announce a crash"


async def test_poll_once_observing_does_not_write_the_redacted_mirror(runner_config, monkeypatch):
    # The other write on this path: a live bridge's public log mirror. The live service
    # flushes it on its own loop; a read must not write into the instance's log set.
    runner = _crashing_runner(runner_config, monkeypatch)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)
    flushed: list[str] = []
    monkeypatch.setattr(
        SessionRunner,
        "_flush_redacted_mirror",
        lambda self, inst: flushed.append(inst.instance_id),
    )

    await runner.poll_once(side_effects=False)
    assert flushed == [], "an observing poll wrote the redacted log mirror"

    await runner.poll_once()
    assert flushed == ["iid-a"], "the poll loop must still flush the mirror"


# --------------------------------------------------------------------------- #
# resolve_bridge_id: unique-prefix matching, fail-closed on ambiguity (#1099)
# --------------------------------------------------------------------------- #
def _runner_with_ids(runner_config, *ids: str) -> SessionRunner:
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    for iid in ids:
        runner._instances[iid] = RemoteControlInstance(
            instance_id=iid, project="alpha", label="alpha", status=InstanceStatus.RUNNING
        )
    return runner


def test_resolve_bridge_id_accepts_a_unique_prefix(runner_config):
    # The bug: `clauster status` prints instance_id[:8] and every action command then
    # rejected it, while --help, both MCP tool descriptions and the CLI reference all
    # advertised prefixes. The tool handed you an identifier it would not accept.
    runner = _runner_with_ids(runner_config, "f2c456fd-1111-2222-3333-444444444444")
    assert runner.resolve_bridge_id("f2c456fd") == "f2c456fd-1111-2222-3333-444444444444"
    assert runner.resolve_bridge_id("f") == "f2c456fd-1111-2222-3333-444444444444"
    assert runner.bridge_id_candidates("f2c456fd") == []


def test_resolve_bridge_id_refuses_an_ambiguous_prefix(runner_config):
    # Fail closed. Stopping a live session the operator did not mean to touch is
    # unrecoverable, so a prefix naming several bridges must resolve to NOTHING —
    # never to whichever the dict happened to yield first.
    a, b = "f2c456fd-aaaa-0000-0000-000000000000", "f2c456fd-bbbb-0000-0000-000000000000"
    runner = _runner_with_ids(runner_config, a, b)
    assert runner.resolve_bridge_id("f2c456fd") is None
    assert runner.bridge_id_candidates("f2c456fd") == sorted([a, b])


def test_resolve_bridge_id_prefers_an_exact_id_over_a_longer_one(runner_config):
    # An exact id must win outright, so adding a bridge whose id extends an existing
    # one can never make an id the operator already had stop resolving.
    short, long = "f2c456fd", "f2c456fd-extra-0000-0000-000000000000"
    runner = _runner_with_ids(runner_config, short, long)
    assert runner.resolve_bridge_id(short) == short
    assert runner.bridge_id_candidates(short) == []


def test_resolve_bridge_id_treats_the_empty_string_as_unknown_not_ambiguous(runner_config):
    # "" prefixes every id. Without the guard it would read as ambiguous-across-all and
    # report every bridge as a candidate, which is noise rather than an answer.
    runner = _runner_with_ids(runner_config, "aaaa-1", "bbbb-2")
    assert runner.resolve_bridge_id("") is None
    assert runner.bridge_id_candidates("") == []


def test_resolve_bridge_id_still_falls_back_to_the_project_name(runner_config):
    # The #777/#778 compatibility path the dashboard still uses must be untouched. It is
    # tried BEFORE prefix matching (see the exact-name-beats-prefix test below), so an
    # exact project name resolves whether or not some id also starts with it.
    runner = _runner_with_ids(runner_config, "f2c456fd-1111-2222-3333-444444444444")
    assert runner.resolve_bridge_id("alpha") == "f2c456fd-1111-2222-3333-444444444444"
    assert runner.bridge_id_candidates("alpha") == []


def test_resolve_bridge_id_prefers_an_exact_project_name_over_a_colliding_id_prefix(
    runner_config,
):
    # Instance ids are UUIDs, so a project name collides with one only if it is itself
    # hex-ish -- "cafe", "face", "deadbeef" are all plausible directory names. Ranking the
    # prefix first made the project reading UNREACHABLE: a project name is a fixed string
    # the operator cannot lengthen, so there was no way left to name that project, and
    # stop/forget would silently act on an unrelated live bridge. Both readings stay
    # reachable this way -- one more character means the id.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    named = "11111111-1111-1111-1111-111111111111"  # the bridge OF project "cafe"
    collides = "cafe0000-2222-2222-2222-222222222222"  # an unrelated bridge, id starts "cafe"
    for iid, project in ((named, "cafe"), (collides, "beta")):
        runner._instances[iid] = RemoteControlInstance(
            instance_id=iid, project=project, label=project, status=InstanceStatus.RUNNING
        )

    assert runner.resolve_bridge_id("cafe") == named, "the exact project name must win"
    assert runner.bridge_id_candidates("cafe") == [], "an exact match is never ambiguous"
    assert runner.resolve_bridge_id("cafe0") == collides, "the id stays reachable"


def test_resolve_bridge_id_falls_through_to_a_prefix_when_no_project_matches(runner_config):
    # An identity naming NO project must still reach prefix matching -- that is the whole
    # feature. Only a name that IS a managed project short-circuits (see the next test).
    runner = _runner_with_ids(runner_config, "cafe0000-1111-2222-3333-444444444444")
    assert "cafe" not in runner._discovered()  # not a project under projects_root
    assert runner.resolve_bridge_id("cafe") == "cafe0000-1111-2222-3333-444444444444"


def test_resolve_bridge_id_does_not_treat_an_idle_project_name_as_a_prefix(
    runner_config, projects_root
):
    # The hole one step further along, if exact-project-first only applied when the project
    # had a bridge: "cafe" names a REAL project, so an idle cafe must answer "no instance"
    # rather than resolving onto an unrelated project's cafe0000-… bridge and letting
    # stop/resume/forget act on it. The prefix reading is still reachable as "cafe0"; the
    # project name is the one with no alternative spelling.
    (projects_root / "cafe").mkdir()  # a real, discoverable project with no bridge
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    other = "cafe0000-2222-2222-2222-222222222222"  # belongs to alpha, not to cafe
    runner._instances[other] = RemoteControlInstance(
        instance_id=other, project="alpha", label="alpha", status=InstanceStatus.RUNNING
    )

    assert "cafe" in runner._discovered(), "fixture: cafe must be discoverable"
    assert runner.get_instance_for_project("cafe") is None, "fixture: cafe must be idle"
    assert runner.resolve_bridge_id("cafe") is None, "an idle project must not borrow a bridge"
    assert runner.bridge_id_candidates("cafe") == [], "not ambiguous -- it has no instance"
    assert runner.resolve_bridge_id("cafe0") == other, "the id stays reachable"


def test_resolve_bridge_id_does_not_treat_a_hung_project_name_as_a_prefix(
    runner_config, projects_root, monkeypatch
):
    # TASK-586: discovery leaves a project folder that does not answer out of
    # `_discovered()`. Its name is still a project name, so an idle hung "cafe" must not
    # fall through to prefix matching and hand stop/forget an unrelated cafe0000-… bridge.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    other = "cafe0000-2222-2222-2222-222222222222"  # belongs to alpha, not to cafe
    runner._instances[other] = RemoteControlInstance(
        instance_id=other, project="alpha", label="alpha", status=InstanceStatus.RUNNING
    )
    asked: list[Path] = []

    def _unanswered(root: Path) -> list[Path]:
        asked.append(root)
        return [root / "cafe"]

    monkeypatch.setattr("clauster.runner.unanswered_entries", _unanswered)
    assert "cafe" not in runner._discovered(), "fixture: cafe is left out as hung"
    assert runner.resolve_bridge_id("cafe") is None, "a hung project must not borrow a bridge"
    assert runner.bridge_id_candidates("cafe") == []
    assert asked and all(root == config.projects_root for root in asked)
    assert runner.resolve_bridge_id("cafe0") == other, "the id stays reachable"


async def test_poll_prune_spares_a_live_bridges_card_when_its_own_pid_is_the_evidence(
    runner_config, monkeypatch
):
    # #1399. `is_live_bridge` false-negatives under NTP slew (psutil's create_time is
    # btime-derived and btime moves), and BOTH halves of the prune then fail together: the
    # instance is demoted to STOPPED so it becomes a candidate, and its pid drops out of
    # `managed_pids` so its own live bridge becomes the "unmanaged" evidence against it.
    # Observed 19 times in 2.5 hours on the dogfood host, every log line naming clauster's
    # own bridge pid. Ownership evidence is now scoped to the project it is evidence about.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    victim = RemoteControlInstance(
        project="alpha",
        label="alpha",
        status=InstanceStatus.RUNNING,
        resume_mode="standard",
        spawn_mode="session",
        bridge_pid=58343,
        bridge_proc_start=1788244068.79,
    )
    runner._instances[victim.instance_id] = victim
    sess = WorkingSession(
        pid=58400,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-drift",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    # Pinned, not inherited from the host: the exclusion only engages where create-time
    # actually drifts, so on the macOS and Windows CI legs this would otherwise delete the
    # card on tick 1 and the test would be asserting nothing about the discriminator.
    monkeypatch.setattr("clauster.runner.procutil.start_time_is_drift_prone", lambda: True)
    # The clock moved, so the pair no longer matches — the bridge is alive regardless.
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    # ...and the session's ancestry resolves to that same still-running bridge.
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 58343)

    await runner.poll_once()

    assert runner.get_instance(victim.instance_id) is not None, (
        "a bridge's own pid must never be the evidence that deletes its own card"
    )

    # A SECOND tick is the real test. The first attempt at this fix keyed the exclusion on
    # "was RUNNING when the tick started", which held for exactly one poll: `_reconcile_status`
    # only ever demotes, so by tick 2 the victim was already STOPPED, dropped out again, and
    # the card was deleted one poll later — the same bug, moved. Being inconclusive is a
    # property of the evidence, not of when we looked, so it does not expire.
    await runner.poll_once()
    assert runner.get_instance(victim.instance_id) is not None, (
        "the exclusion must not expire after the tick that demoted the instance"
    )


async def test_poll_prune_still_fires_for_a_genuinely_unmanaged_bridge_at_a_projects_cwd(
    runner_config, monkeypatch
):
    # The positive control for the test above: scoping the exclusion per project must not
    # turn the prune off. An owner pid that NO instance of this project holds is still
    # evidence, and the phantom card still goes.
    config = runner_config[0]
    runner = _make_runner(runner_config)
    phantom = RemoteControlInstance(
        project="alpha",
        label="phantom",
        status=InstanceStatus.STOPPED,
        resume_mode="standard",
        bridge_pid=4401,
        bridge_proc_start=100.0,
    )
    runner._instances[phantom.instance_id] = phantom
    sess = WorkingSession(
        pid=800,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-ext",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    # 999999 belongs to no instance of this project — a real unmanaged bridge.
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 999999)

    await runner.poll_once()

    assert runner.get_instance(phantom.instance_id) is None, (
        "a genuinely unmanaged bridge at the project cwd must still prune the phantom"
    )


async def test_poll_prune_still_uses_a_long_dead_cards_recycled_pid_at_its_own_cwd(
    runner_config, monkeypatch
):
    # The same-project variant of `test_poll_prune_ignores_a_recycled_pid_from_a_stopped_
    # instance`, which sits in a different project and so never covered this. Scoping the
    # #1399 exclusion per project must not let a card shield its own stale pid once the OS
    # recycles it onto a genuinely unmanaged bridge at the same cwd — that leaves a phantom
    # card up offering a Resume that double-spawns.
    #
    # This card records `bridge_start_ticks`, so its "not our process" verdict was reached
    # on the drift-immune half and is CONCLUSIVE. That is the whole discriminator: only an
    # inconclusive verdict (epoch-only, on a platform whose create-time drifts) buys the
    # exclusion, because only there can a False mean "the clock moved".
    config = runner_config[0]
    runner = _make_runner(runner_config)
    phantom = RemoteControlInstance(
        project="alpha",
        label="phantom",
        status=InstanceStatus.STOPPED,  # already dead when the tick starts
        resume_mode="standard",
        bridge_pid=555000,
        bridge_proc_start=111.0,
        bridge_start_ticks=111000,
    )
    runner._instances[phantom.instance_id] = phantom
    sess = WorkingSession(
        pid=800,
        cwd=config.projects_root / "alpha",
        kind="interactive",
        started_at=1,
        local_uuid="u-ext",
    )
    monkeypatch.setattr(inspector, "list_working_sessions", lambda *a, **k: [sess])
    # True, so the test exercises the conclusive-verdict discriminator rather than passing
    # because the exclusion is switched off wholesale (which is what happens off Linux).
    monkeypatch.setattr("clauster.runner.procutil.start_time_is_drift_prone", lambda: True)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: False)
    monkeypatch.setattr("clauster.runner.procutil.bridge_ancestor", lambda pid, **k: 555000)

    await runner.poll_once()

    assert runner.get_instance(phantom.instance_id) is None, (
        "a stopped card's recycled pid must not shield it, even at its own project's cwd"
    )


async def test_spawn_stamps_both_halves_of_the_bridge_start_pair(runner_config, monkeypatch):
    # #1399: coverage alone proves the line ran, not that the value lands on the instance —
    # and a NULL here silently degrades every later comparison back to the drifting epoch.
    #
    # Pinned as ONE sample, not two. Two `to_thread` hops would put a suspension point
    # between the halves, and a bridge dying in that window (a startup failure — precisely
    # what this runs before `_await_ready` to catch) can have its pid recycled, leaving a
    # pair describing two processes. `stop()` force-kills the tree behind that pair.
    runner = _make_runner(runner_config)
    calls = []

    def _one_sample(pid):
        calls.append(pid)
        return 1000.0, 770579

    monkeypatch.setattr("clauster.runner.procutil.proc_start_pair", _one_sample)
    inst = await runner.spawn("alpha")
    assert inst.bridge_proc_start == 1000.0
    assert inst.bridge_start_ticks == 770579, "the drift-immune half must be stamped at spawn"
    assert len(calls) == 1, "both halves must come from a single sample, not two reads"


async def test_bridge_start_ticks_round_trips_through_the_store(runner_config, monkeypatch):
    # The column, the store field list and `_persisted_liveness` have to agree, or the value
    # is stamped at spawn and silently lost on the first restart — which is indistinguishable
    # from the pre-#1399 behaviour it exists to replace.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.runner.procutil.proc_start_pair", lambda pid: (1000.0, 770579))
    inst = await runner.spawn("alpha")
    await runner._persist()

    reloaded = _make_runner(runner_config)
    assert await reloaded._refresh_persisted()
    row = reloaded._persisted[inst.instance_id]
    assert row["bridge_start_ticks"] == 770579


async def test_spawn_stamps_the_bridge_boot_id(runner_config, monkeypatch):
    # #1401: the boot id must land on the instance, not merely be read. A NULL here degrades
    # every later comparison to ticks alone, dropping the cross-boot defense this adds.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.runner.procutil.proc_start_pair", lambda pid: (1000.0, 770579))
    monkeypatch.setattr("clauster.runner.procutil.proc_boot_id", lambda: "boot-uuid-1")
    inst = await runner.spawn("alpha")
    assert inst.bridge_boot_id == "boot-uuid-1", "the boot id must be stamped at spawn"


async def test_bridge_boot_id_round_trips_through_the_store(runner_config, monkeypatch):
    # The model field, the ORM column, the store field list and `_persisted_liveness` all have
    # to agree, or the boot id is stamped at spawn and lost on the first restart — leaving the
    # reattached row on ticks alone, the exact pre-#1401 behaviour it replaces (#1401).
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.runner.procutil.proc_start_pair", lambda pid: (1000.0, 770579))
    monkeypatch.setattr("clauster.runner.procutil.proc_boot_id", lambda: "boot-uuid-1")
    inst = await runner.spawn("alpha")
    await runner._persist()

    reloaded = _make_runner(runner_config)
    assert await reloaded._refresh_persisted()
    row = reloaded._persisted[inst.instance_id]
    assert row["bridge_boot_id"] == "boot-uuid-1"


async def test_a_row_from_an_earlier_boot_is_judged_dead_at_reattach(runner_config, monkeypatch):
    # The cold-start case #1401 exists for: a persisted pid that survived into a NEW boot and
    # was recycled onto a `claude remote-control` process holding the same tick count. Ticks
    # match exactly, so the pre-#1401 code would resurrect it; the recorded boot id no longer
    # matches the live one, so identity rejects it.
    runner = _make_runner(runner_config)
    monkeypatch.setattr("clauster.runner.procutil.start_time_is_drift_prone", lambda: True)
    monkeypatch.setattr("clauster.runner.procutil.proc_start_ticks", lambda pid: 770579)
    monkeypatch.setattr("clauster.runner.procutil.proc_boot_id", lambda: "new-boot")

    class _LiveBridge:
        def __init__(self, pid):
            pass

        def status(self):
            return procutil.psutil.STATUS_RUNNING

        def cmdline(self):
            return ["claude", "remote-control", "alpha"]

        def create_time(self):
            return 1000.0

    monkeypatch.setattr("clauster.runner.procutil.psutil.Process", _LiveBridge)

    # Same pid, same ticks, same epoch — the row differs from the live process ONLY on the
    # boot id. Positive control below proves that difference is what decides it.
    ticks, alive = runner._judge_row(555000, 1000.0, 770579, "old-boot")
    assert alive is False, "a row from an earlier boot must be judged dead on identity"
    ticks_same_boot, alive_same_boot = runner._judge_row(555000, 1000.0, 770579, "new-boot")
    assert alive_same_boot is True, "the same row in the live boot stays alive"


# ----- TASK-557: the link leaves a starter session that ended ---------------------------


def _archive_line(session_id: str) -> str:
    """The line a multi-session bridge logs when it archives a completed session."""
    key = bridge_log.session_key(session_id)
    return (
        f"2026-11-17T02:23:01.000Z [DEBUG] [bridge:api] POST /v1/code/sessions/cse_{key}/archive\n"
    )


def _append(log_path: Path, text: str) -> None:
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(text)


@pytest.mark.parametrize("redact_on_disk", [False, True])
async def test_starter_session_exit_moves_the_link_while_the_bridge_runs(
    runner_config, monkeypatch, redact_on_disk
):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, _claude_json = runner_config
    config.logs.redact_session_url = redact_on_disk
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.RUNNING
        starter = inst.starter_session_id
        assert starter is not None
        await runner.poll_once()
        # Positive control: a live starter keeps its deep link across a poll.
        assert inst.session_url == f"https://claude.ai/code/{starter}?from=cli"

        log_path = inst.bridge_raw_log_path or inst.bridge_debug_log_path
        assert log_path is not None
        _append(log_path, _archive_line(starter))
        await runner.poll_once()

        assert inst.status is InstanceStatus.RUNNING  # the bridge itself keeps running
        assert inst.session_url is None
        assert (inst.session_url or inst.url) == (
            f"https://claude.ai/code?environment={inst.environment_id}"
        )
    finally:
        await runner.stop(inst.instance_id)


async def test_another_sessions_end_keeps_the_starter_link(runner_config, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.bridge_debug_log_path is not None
        _append(inst.bridge_debug_log_path, _archive_line("session_01ANOTHERSESSIONAAAAAA"))
        await runner.poll_once()
        assert inst.session_url is not None
    finally:
        await runner.stop(inst.instance_id)


@pytest.mark.parametrize("archived", [False, True])
async def test_reattach_from_the_pointer_does_not_relink_an_ended_session(
    runner_config, monkeypatch, archived
):
    # The pointer keeps naming the first session, so a clauster restart reseeded the dead
    # link. `rediscover` alone must fix it: the read-only CLI path never polls.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    config, claude_json = runner_config
    runner = _make_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        if inst.bridge_start_ticks is None:
            pytest.skip("no CLI-format procStart on this OS")
        starter = inst.starter_session_id
        assert starter is not None and inst.bridge_debug_log_path is not None
        path = pointers.pointer_path_for(runner._project_path("alpha"), runner.claude_projects_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "sessionId": starter,
                    "environmentId": inst.environment_id,
                    "source": "standalone",
                    "pid": inst.bridge_pid,
                    "procStart": str(inst.bridge_start_ticks),
                }
            )
        )
        if archived:
            _append(inst.bridge_debug_log_path, _archive_line(starter))

        restarted = SessionRunner(config, claude_json=claude_json)
        real_lookup = pointers.pointer_for_project
        monkeypatch.setattr(
            "clauster.rediscovery.pointers.pointer_for_project",
            lambda p, *_a: real_lookup(p, restarted.claude_projects_dir),
        )
        await restarted.rediscover(persist=False)
        again = restarted.get_instance(inst.instance_id)
        assert again is not None and again.status is InstanceStatus.RUNNING
        assert again.starter_session_id == starter
        if archived:
            assert again.session_url is None
            assert again.url == f"https://claude.ai/code?environment={inst.environment_id}"
        else:
            assert again.session_url == f"https://claude.ai/code/{starter}?from=cli"
    finally:
        await runner.stop(inst.instance_id)


async def test_adopted_bridge_has_no_log_so_it_uses_the_environment_link(
    runner_config, monkeypatch
):
    runner = _make_runner(runner_config)
    monkeypatch.setattr(
        "clauster.pointers.pointer_for_project",
        lambda path: _FakePtr() if path.name == "alpha" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.is_live_standard_bridge", lambda *a, **k: True)
    monkeypatch.setattr(
        "clauster.runner.procutil.proc_cwd",
        lambda pid: (runner_config[0].projects_root / "alpha").resolve(),
    )
    inst = await runner.adopt("alpha")
    assert inst.starter_session_id == "session_x"  # kept as a known value for redaction
    assert inst.session_url is None
    assert inst.url == "https://claude.ai/code?environment=env_x"


async def test_retire_pass_leaves_pty_and_hosted_rows_alone(runner_config):
    runner = _make_runner(runner_config)
    pty = RemoteControlInstance(
        project="alpha", label="a", resume_mode="pty", starter_session_id="session_pty"
    )
    hosted = RemoteControlInstance(
        project="beta", label="b", channel="hosted", starter_session_id="session_hosted"
    )
    runner._registry._instances[pty.instance_id] = pty
    runner._registry._instances[hosted.instance_id] = hosted
    await runner._retire_ended_starters()
    assert pty.session_url is not None  # no log, but a pty bridge is out of scope
    assert hosted.session_url is not None


async def test_retire_pass_skips_a_row_replaced_during_the_scan(runner_config, monkeypatch):
    runner = _make_runner(runner_config)
    row = RemoteControlInstance(project="alpha", label="a", starter_session_id="session_old")
    runner._registry._instances[row.instance_id] = row

    def _replaced_mid_scan(_path, _sid, _env):
        row.starter_session_id = "session_new"  # a spawn landed while the thread ran
        return LinkEvidence.ARCHIVED

    monkeypatch.setattr(runner._session_ends, "evidence", _replaced_mid_scan)
    await runner._retire_ended_starters()
    assert row.session_url == "https://claude.ai/code/session_new?from=cli"


@pytest.mark.parametrize("field", ["bridge_debug_log_path", "bridge_raw_log_path"])
async def test_retire_pass_skips_a_row_whose_log_changed_during_the_scan(
    runner_config, tmp_path, monkeypatch, field
):
    runner = _make_runner(runner_config)
    row = RemoteControlInstance(
        project="alpha",
        label="a",
        starter_session_id="session_same",
        bridge_debug_log_path=tmp_path / "old.log",
        bridge_raw_log_path=tmp_path / "old.raw.log",
    )
    runner._registry._instances[row.instance_id] = row

    def _moved_mid_scan(_path, _sid, _env):
        setattr(row, field, tmp_path / "new.log")  # same session id, new process
        return LinkEvidence.ARCHIVED

    monkeypatch.setattr(runner._session_ends, "evidence", _moved_mid_scan)
    await runner._retire_ended_starters()
    assert row.session_url is not None


async def test_pointer_built_pty_card_keeps_its_link_with_no_log(runner_config):
    # The two modes stay separate: only a standard row loses the link for having no log.
    ptr = _FakePtr()
    built = {
        mode: Rediscovery._instance_from_pointer(
            "alpha",
            ptr,
            label="alpha",
            spawn_mode="same-dir",
            permission_mode="default",
            resume_mode=mode,
            bridge_proc_start=None,
            keeper_pid=None,
            keeper_start_ticks=None,
            instance_id=None,
        )
        for mode in ("pty", "standard")
    }
    assert built["pty"].session_url == "https://claude.ai/code/session_x?from=cli"
    assert built["standard"].session_url is None


@pytest.mark.parametrize(("ended", "polled"), [(False, True), (True, True), (True, False)])
async def test_resume_does_not_relink_a_session_that_ended(
    runner_config, monkeypatch, ended, polled
):
    # The archive line is in the old log and the pointer can seed the same id again, so
    # the resumed row must keep what the old row learned, even if no poll read that line.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha")
    sid = "session_01RESUMEDBBBBBBBBBBB"
    first.starter_session_id = sid
    if ended:
        assert first.bridge_debug_log_path is not None
        _append(first.bridge_debug_log_path, _archive_line(sid))
    if polled:
        await runner.poll_once()
    await runner.stop(first.instance_id)

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")

    class FakePtr:
        pid, proc_start = 1, "1000"
        environment_id = "env_01TESTENVAAAAAAAAAAAAAAAA"
        session_id = sid

    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda *a, **k: FakePtr())
    resumed = await runner.resume(first.instance_id)
    try:
        assert resumed.status is InstanceStatus.RUNNING
        assert resumed.starter_session_id == sid
        if ended:
            assert resumed.session_url is None
        else:
            assert resumed.session_url == f"https://claude.ai/code/{sid}?from=cli"
    finally:
        await runner.stop(first.instance_id)


@pytest.mark.parametrize("polled", [False, True])
async def test_plain_start_after_stop_does_not_relink_an_ended_session(
    runner_config, monkeypatch, polled
):
    # A new row with a new id: nothing is carried from the old row, and the pointer still
    # names the archived session, because a start keeps the anchor (TASK-591).
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha")
    sid = "session_01RESUMEDBBBBBBBBBBB"
    first.starter_session_id = sid
    assert first.bridge_debug_log_path is not None
    _append(first.bridge_debug_log_path, _archive_line(sid))
    if polled:
        await runner.poll_once()
    await runner.stop(first.instance_id)

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")

    class FakePtr:
        pid, proc_start = 1, "1000"
        environment_id = "env_01TESTENVAAAAAAAAAAAAAAAA"
        session_id = sid

    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda *a, **k: FakePtr())
    # No Forget: Forget also empties the pointer's session id, so it cannot seed this.
    second = await runner.spawn("alpha")
    try:
        assert second.instance_id != first.instance_id
        assert second.status is InstanceStatus.RUNNING
        assert second.starter_session_id == sid
        assert second.session_url is None  # before any poll of the new row
    finally:
        await runner.stop(second.instance_id)


async def test_resume_does_not_carry_mere_doubt(runner_config, monkeypatch):
    # A row with no usable log hides its link on doubt. The resumed bridge has a log that
    # can vouch for the session, so the link must come back.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ready")
    runner = _make_runner(runner_config)
    first = await runner.spawn("alpha")
    sid = "session_01RESUMEDBBBBBBBBBBB"
    first.starter_session_id = sid
    first.set_starter_vouched(False)
    assert first.session_url is None
    first.bridge_debug_log_path = None
    first.bridge_raw_log_path = None
    await runner.stop(first.instance_id)

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")

    class FakePtr:
        pid, proc_start = 1, "1000"
        environment_id = "env_01TESTENVAAAAAAAAAAAAAAAA"
        session_id = sid

    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda *a, **k: FakePtr())
    resumed = await runner.resume(first.instance_id)
    try:
        await runner.poll_once()
        assert resumed.session_url == f"https://claude.ai/code/{sid}?from=cli"
    finally:
        await runner.stop(first.instance_id)


async def test_doubt_clears_when_the_log_starts_to_vouch(runner_config, tmp_path):
    runner = _make_runner(runner_config)
    log = tmp_path / "alpha-1-1.log"
    log.write_text("2026-11-17T01:25:00.000Z [DEBUG] [bridge:init] starting\n")
    row = RemoteControlInstance(
        project="alpha",
        label="a",
        environment_id="env_x",
        starter_session_id="session_x",
        bridge_debug_log_path=log,
    )
    runner._registry._instances[row.instance_id] = row
    await runner._retire_ended_starters()
    assert row.session_url is None  # the log does not name this environment yet
    _append(log, "2026-11-17T01:25:01.000Z [DEBUG] [bridge:api] x environment_id=env_x\n")
    await runner._retire_ended_starters()
    assert row.session_url is not None


async def test_a_read_error_leaves_the_link_as_it_was(runner_config, monkeypatch):
    runner = _make_runner(runner_config)
    row = RemoteControlInstance(project="alpha", label="a", starter_session_id="session_x")
    runner._registry._instances[row.instance_id] = row
    monkeypatch.setattr(runner._session_ends, "evidence", lambda *_a: LinkEvidence.READ_ERROR)
    await runner._retire_ended_starters()
    assert row.session_url is not None
    row.set_starter_vouched(False)
    await runner._retire_ended_starters()
    assert row.session_url is None


async def test_retire_pass_reads_the_public_log_when_the_raw_file_is_missing(
    runner_config, tmp_path
):
    # Redaction turned on after the bridge started: the row names a .raw.log that was never
    # created, and the bridge still writes the public log.
    runner = _make_runner(runner_config)
    public = tmp_path / "alpha-1-1.log"
    public.write_text("2026-11-17T01:25:00.000Z [DEBUG] x environment_id=env_x\n")
    row = RemoteControlInstance(
        project="alpha",
        label="a",
        environment_id="env_x",
        starter_session_id="session_x",
        bridge_debug_log_path=public,
        bridge_raw_log_path=tmp_path / "alpha-1-1.raw.log",
    )
    runner._registry._instances[row.instance_id] = row
    await runner._retire_ended_starters()
    assert row.session_url is not None  # a missing raw file is not a dead session
    _append(public, _archive_line("session_x"))
    await runner._retire_ended_starters()
    assert row.session_url is None


async def test_retire_pass_failure_never_breaks_the_tick(runner_config, monkeypatch, caplog):
    runner = _make_runner(runner_config)
    row = RemoteControlInstance(project="alpha", label="a", starter_session_id="session_x")
    runner._registry._instances[row.instance_id] = row

    def _boom(*_a, **_k):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(runner._session_ends, "evidence", _boom)
    await runner._retire_ended_starters()
    assert row.session_url is not None
    assert "could not check for ended starter sessions" in caplog.text


# ----- TASK-561: GC keeps the pointer's identity and its age ------------------------------


def test_prune_keeps_identity_and_does_not_reset_the_mtime(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    pointer = _write_nonlive_pointer(runner, "alpha")
    identity = {
        "dir": str((config.projects_root / "alpha").resolve()),
        "machineId": "machine-01",
        "accountUuid": "11111111-2222-3333-4444-555555555555",
        "organizationUuid": "66666666-7777-8888-9999-000000000000",
    }
    pointer.write_text(json.dumps({**json.loads(pointer.read_text()), **identity}))
    _age(pointer, 20)
    aged = pointer.stat().st_mtime_ns

    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())

    assert _anchor_dropped(pointer)
    data = json.loads(pointer.read_text())
    assert {key: data[key] for key in identity} == identity
    assert pointer.stat().st_mtime_ns == aged  # the CLI's TTL reads this

    # A second GC run finds nothing to do and still leaves the age alone.
    content = pointer.read_bytes()
    runner._prune_one_pointer(config.projects_root / "alpha", _prune_cutoff())
    assert pointer.read_bytes() == content
    assert pointer.stat().st_mtime_ns == aged
