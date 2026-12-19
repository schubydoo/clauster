"""Pty bridges in Rex tabs through the runner (`claude.pty_launcher: rex`, TASK-636).

No real Rex runs: `rex` resolves to the fixture stub `tests/fixtures/fake_rex/rex`, and
`RexClient.call` is answered by :class:`_FakeRex`, an in-process stand-in for the Rex
server. It starts each tab's program as a child of this test run, with the cwd and the
environment the launch asked for, so the real fake `claude` flag form runs as the bridge and
the conftest reap still covers it.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from clauster import procutil, rex_launcher, spawn_coordinator
from clauster.bridge_launch import BridgeLaunch
from clauster.config import ClausterConfig
from clauster.models import InstanceStatus
from clauster.rex_launcher import RexClient, RexError
from clauster.runner import SessionRunner

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")

FAKE_REX_DIR = Path(__file__).parent / "fixtures" / "fake_rex"
FAKE_REX = FAKE_REX_DIR / "rex"


class _Tab:
    def __init__(self, proc: subprocess.Popen, screen: Path, options: dict, label: str) -> None:
        self.label = label
        self.proc = proc
        self.screen = screen
        self.options = options


class _FakeRex:
    """The Rex server, in process: sessions, tabs, and the programs that run in them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions: dict[str, dict] = {}
        self.tabs: dict[str, _Tab] = {}
        self.calls: list[tuple[str, dict]] = []
        self.down = False
        self._n = 0

    def _id(self, kind: str) -> str:
        self._n += 1
        return f"{kind}:{self._n:04d}"

    def call(self, client: RexClient, method: str, params: dict) -> dict:
        # Never the real tool: only the fixture stub may have been resolved.
        assert Path(client._binary) == FAKE_REX
        self.calls.append((method, params))
        if self.down:
            raise RexError(f"rex api call {method} failed (exit 1): could not connect")
        if method == "server.whoami":
            return {"user": "test"}
        if method == "session.list":
            return {
                "sessions": [
                    {"session_id": sid, "label": s["label"]} for sid, s in self.sessions.items()
                ]
            }
        if method == "session.create":
            sid = self._id("session")
            self.sessions[sid] = {"label": params["label"], "blocks": []}
            return {"session_id": sid}
        if method == "session.list_blocks":
            blocks = self.sessions[params["session_id"]]["blocks"]
            return {
                "blocks": [
                    {"block_id": b, "label": self.tabs[b].label, "placement": "placed"}
                    for b in blocks
                ]
            }
        if method == "session.new_window":
            spec = params["layout"]["block"]
            options = spec["options"]
            assert options["shell"] == "none"
            block = self._id("block")
            screen = self.root / f"{block.replace(':', '-')}.screen"
            with screen.open("wb") as out:
                proc = subprocess.Popen(
                    options["command"],
                    cwd=options["cwd"],
                    env=options["env"],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                )
            self.tabs[block] = _Tab(proc, screen, options, spec["label"])
            self.sessions[params["session_id"]]["blocks"].append(block)
            return {"window_id": self._id("window"), "block_ids": [block], "revision": 1}
        if method == "block.close":
            self.close(params["session_id"], params["block_id"])
            return {}
        tab = self.tabs[params["block_id"]]
        if method == "com.superlogical.terminal.process":
            code = tab.proc.poll()
            if code is None:
                return {"child": {"pid": tab.proc.pid}, "last_exit": None}
            return {"child": None, "last_exit": {"exit_code": code, "error": None}}
        if method == "com.superlogical.terminal.format":
            return {"content": tab.screen.read_text(encoding="utf-8", errors="replace")}
        raise AssertionError(f"unexpected rex call {method}")

    def close(self, session_id: str, block_id: str) -> None:
        """Close a tab as Rex does: SIGHUP to its program, and the tab is gone."""
        tab = self.tabs[block_id]
        if tab.proc.poll() is None:
            tab.proc.send_signal(signal.SIGHUP)
            tab.proc.wait(timeout=10)
        self.sessions[session_id]["blocks"].remove(block_id)

    def stop_all(self) -> None:
        for tab in self.tabs.values():
            if tab.proc.poll() is None:
                tab.proc.kill()
                tab.proc.wait(timeout=10)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]


@pytest.fixture
def fake_rex(tmp_path, monkeypatch):
    """Route every Rex call to a :class:`_FakeRex`, and put the stub first on PATH."""
    fake = _FakeRex(tmp_path)
    monkeypatch.setattr(RexClient, "call", lambda self, m, p: fake.call(self, m, p))
    monkeypatch.setenv("PATH", f"{FAKE_REX_DIR}{os.pathsep}{os.environ.get('PATH', '')}")
    # The suite's own environment can hold credential-shaped names (a CI token); the
    # launcher refuses those by design, so the launch tests start without them.
    for name in rex_launcher.credential_env_names(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setattr(rex_launcher, "_POLL_INTERVAL", 0.05)
    try:
        yield fake
    finally:
        fake.stop_all()


def _no_keeper(*_a, **_k):
    raise AssertionError("the Rex launcher must never start a keeper")


def _rex_runner(runner_config, monkeypatch, **claude) -> SessionRunner:
    config, claude_json = runner_config
    rex_config = ClausterConfig(
        projects_root=config.projects_root,
        state_dir=config.state_dir,
        claude={
            "binary": config.claude.binary,
            "launch_mode": "pty",
            "pty_launcher": "rex",
            **claude,
        },
    )
    monkeypatch.setattr(BridgeLaunch, "_popen_keeper", _no_keeper)
    return SessionRunner(rex_config, claude_json=claude_json)


def _sidecar(inst) -> dict:
    path = SessionRunner._sidecar_path_for(Path(inst.bridge_debug_log_path))
    return json.loads(path.read_text(encoding="utf-8"))


async def test_spawn_runs_the_bridge_in_a_rex_tab_then_stop_closes_it(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.RUNNING, inst.error_detail
        assert inst.url is not None and "/code/session_" in inst.url
        assert inst.keeper_pid is None
        tab = fake_rex.tabs[inst.rex_block_id]
        assert inst.bridge_pid == tab.proc.pid
        assert procutil.is_live_bridge(inst.bridge_pid, inst.bridge_proc_start) is True
        # The project's session is labeled for it, and its id is stored for the next spawn.
        assert fake_rex.sessions[inst.rex_session_id]["label"] == "clauster:alpha"
        assert runner._persistence.rex_session_store().get("alpha") == inst.rex_session_id
        # The tab runs the absolute claude binary with no shell, in the project, with the
        # whole scrubbed environment of a keeper bridge, and stays open after an exit.
        options = tab.options
        assert "--remote-control" in options["command"]
        assert any(Path(a) == Path(runner_config[0].claude.binary) for a in options["command"])
        assert options["cwd"] == str((runner_config[0].projects_root / "alpha").resolve())
        assert options["env"]["HOME"] == os.environ["HOME"]
        assert options["env"]["PATH"].startswith(str(FAKE_REX_DIR))
        assert options["exit"] == {"on_completion": False}
        # The sidecar carries the connect facts and the Rex ids, and no keeper.
        side = _sidecar(inst)
        assert side["launcher"] == "rex" and side["state"] == "ready"
        assert side["connect_url"] == inst.url and side["bridge_pid"] == inst.bridge_pid
        assert side["rex_block_id"] == inst.rex_block_id
        assert "keeper_pid" not in side
    finally:
        stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert procutil.proc_create_time(inst.bridge_pid) is None
    # The stop's own double SIGINT ended the bridge, and Clauster then closed the tab.
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]
    assert tab.proc.returncode == 0  # a clean SIGINT exit, not the SIGHUP of a close


async def test_a_second_spawn_reuses_the_stored_session(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    first = await runner.spawn("alpha")
    await runner.stop(first.instance_id)
    second = await runner.spawn("alpha")
    try:
        assert second.status is InstanceStatus.RUNNING, second.error_detail
        assert second.rex_session_id == first.rex_session_id
        assert second.rex_block_id != first.rex_block_id
        assert fake_rex.methods().count("session.create") == 1
    finally:
        await runner.stop(second.instance_id)


async def test_spawn_fails_closed_when_rex_is_missing(
    runner_config, monkeypatch, fake_rex, tmp_path
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "rex command was not found" in (inst.error_detail or "")
    assert fake_rex.calls == [] and fake_rex.tabs == {}


async def test_spawn_fails_closed_when_the_rex_server_is_down(
    runner_config, monkeypatch, fake_rex
) -> None:
    fake_rex.down = True
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "Rex server is not reachable" in (inst.error_detail or "")
    assert fake_rex.methods() == ["server.whoami"]  # nothing created, nothing started


async def test_spawn_refuses_a_credential_in_the_environment_before_any_rex_call(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-not-a-real-key")
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "ANTHROPIC_API_KEY" in (inst.error_detail or "")
    assert "not-a-real-key" not in (inst.error_detail or "")
    assert fake_rex.calls == []


async def test_spawn_refuses_a_credential_set_through_claude_env(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch, env={"CLAUDE_CODE_OAUTH_TOKEN": "x"})
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "CLAUDE_CODE_OAUTH_TOKEN" in (inst.error_detail or "")
    assert fake_rex.calls == []


async def test_a_bridge_that_exits_at_once_is_an_error_with_its_exit(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "crash")
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "exit code 1" in (inst.error_detail or "")
    # The tab stays, with the program's own output, for the person to read.
    assert inst.rex_block_id in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_the_login_screen_is_an_error_and_closes_the_tab(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_not_logged_in")
    # The stub draws the screen as raw bytes; Rex would render it, so render it here too.
    real_call = RexClient.call

    def _rendered(self, method, params):
        out = real_call(self, method, params)
        if method.endswith(".format"):
            raw = out["content"].encode("utf-8", "replace")
            out["content"] = rex_launcher.pty_keeper._screen_text(raw).decode()
        return out

    monkeypatch.setattr(RexClient, "call", _rendered)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail == rex_launcher.pty_keeper._LOGIN_SCREEN_ERROR
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]
    assert procutil.proc_create_time(inst.bridge_pid) is None


async def test_a_slow_url_is_promoted_by_the_startup_watch(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "1.0")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        for _ in range(100):
            if inst.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.05)
        assert inst.status is InstanceStatus.RUNNING
        assert inst.url is not None
        assert _sidecar(inst)["state"] == "ready"
    finally:
        await runner.stop(inst.instance_id)


async def test_a_tab_a_person_closed_reads_stopped_not_crashed(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    fake_rex.close(inst.rex_session_id, inst.rex_block_id)
    await runner.poll_once()
    assert inst.status is InstanceStatus.STOPPED
    assert inst.intentional_stop is True


async def test_a_bridge_that_dies_with_its_tab_open_reads_crashed(
    runner_config, monkeypatch, fake_rex
) -> None:
    # The positive control for the test above: the same death, but the tab is still there.
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    tab = fake_rex.tabs[inst.rex_block_id]
    tab.proc.kill()
    tab.proc.wait(timeout=10)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED


async def test_a_bridge_that_died_with_its_rex_server_reads_crashed(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    fake_rex.stop_all()
    fake_rex.down = True
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    # And a Resume opens a new tab with --continue once the server is back.
    fake_rex.down = False
    resumed = await runner.resume(inst.instance_id)
    try:
        assert resumed.status is InstanceStatus.RUNNING, resumed.error_detail
        assert resumed.rex_block_id != inst.rex_block_id
        assert "--continue" in fake_rex.tabs[resumed.rex_block_id].options["command"]
        # The dead bridge's tab, which still held its scrollback, was closed first.
        assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]
    finally:
        await runner.stop(resumed.instance_id)


async def test_a_restart_reattaches_the_running_bridge_and_starts_nothing(
    runner_config, monkeypatch, fake_rex
) -> None:
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    opened = fake_rex.methods().count("session.new_window")
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    found = second.get_instance_for_project("alpha")
    try:
        assert found is not None
        assert found.status is InstanceStatus.RUNNING
        assert found.bridge_pid == inst.bridge_pid
        assert found.url == inst.url
        assert (found.rex_session_id, found.rex_block_id) == (
            inst.rex_session_id,
            inst.rex_block_id,
        )
        assert fake_rex.methods().count("session.new_window") == opened
    finally:
        stopped = await second.stop(found.instance_id if found else inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_the_native_launcher_never_touches_rex(runner_config, monkeypatch) -> None:
    def _no_rex(*_a, **_k):
        raise AssertionError("the native launcher must not call Rex")

    monkeypatch.setattr(RexClient, "call", _no_rex)
    config, claude_json = runner_config
    native = ClausterConfig(
        projects_root=config.projects_root,
        state_dir=config.state_dir,
        claude={"binary": config.claude.binary, "launch_mode": "pty"},
    )
    assert native.claude.pty_launcher == "native"
    runner = SessionRunner(native, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.RUNNING
        assert isinstance(inst.keeper_pid, int)
        assert inst.rex_block_id is None
    finally:
        await runner.stop(inst.instance_id)


def test_close_rex_tab_never_raises_and_skips_a_tab_already_gone(
    runner_config, monkeypatch, fake_rex, caplog
) -> None:
    launch = _rex_runner(runner_config, monkeypatch)._launch
    sid = fake_rex.call(RexClient(binary=str(FAKE_REX), env={}), "session.create", {"label": "x"})
    launch.close_rex_tab(sid["session_id"], "block:gone")
    assert "block.close" not in fake_rex.methods()
    fake_rex.down = True
    launch.close_rex_tab(sid["session_id"], "block:gone")  # logged, never raised
    assert "could not close Rex tab block:gone" in caplog.text


def test_rex_tab_closed_is_false_when_rex_cannot_be_found(
    runner_config, monkeypatch, fake_rex, tmp_path
) -> None:
    launch = _rex_runner(runner_config, monkeypatch)._launch
    monkeypatch.setenv("PATH", str(tmp_path))
    assert launch.rex_tab_closed("session:1", "block:1") is False
    assert fake_rex.calls == []


async def test_a_tab_that_never_runs_this_bridge_is_closed_and_an_error(
    runner_config, monkeypatch, fake_rex
) -> None:
    def _never(self, *_a, **_k):
        raise RexError("the program in the Rex tab did not become this bridge within 10 seconds")

    monkeypatch.setattr(RexClient, "bridge_pid", _never)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert "did not become this bridge" in (inst.error_detail or "")
    # Nothing runs that no row tracks: the tab was closed.
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_a_program_that_exits_before_it_is_the_bridge_is_an_error(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setattr(RexClient, "bridge_pid", lambda self, *_a, **_k: None)
    monkeypatch.setattr(RexClient, "exit_reason", lambda self, *_a: None)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "The bridge exited in its Rex tab before it started."
    finally:
        fake_rex.stop_all()


async def test_a_tab_closed_during_the_readiness_wait_reads_stopped(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    real_call = RexClient.call

    def _close_on_first_read(self, method, params):
        if method.endswith(".format"):
            fake_rex.close(params["session_id"], params["block_id"])
        return real_call(self, method, params) if not method.endswith(".format") else {}

    monkeypatch.setattr(RexClient, "call", _close_on_first_read)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STOPPED
    assert inst.intentional_stop is True
    assert _sidecar(inst)["state"] == "exited"


async def _until_not_starting(inst) -> None:
    for _ in range(200):
        if inst.status is not InstanceStatus.STARTING:
            return
        await asyncio.sleep(0.05)


async def test_a_bridge_that_dies_during_the_startup_watch_reads_crashed(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.2)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    tab = fake_rex.tabs[inst.rex_block_id]
    tab.proc.kill()
    tab.proc.wait(timeout=10)
    await _until_not_starting(inst)
    assert inst.status is InstanceStatus.CRASHED
    assert "exit code -9" in (inst.error_detail or "")


async def test_a_bridge_still_unregistered_when_the_grace_ends_is_an_error(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.2)
    runner = _rex_runner(runner_config, monkeypatch, startup_grace_seconds=0.5)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _until_not_starting(inst)
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == spawn_coordinator._unregistered_detail(0.5)
    finally:
        await runner.stop(inst.instance_id)


async def test_a_stop_during_the_startup_watch_ends_the_watch(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.2)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    watch = runner._registry._startup_watches[inst.instance_id]
    stopped = await runner.stop(inst.instance_id)
    # The stop cancels the watch, or the watch sees the row is no longer STARTING.
    await asyncio.wait_for(asyncio.gather(watch, return_exceptions=True), timeout=5)
    assert stopped.status is InstanceStatus.STOPPED
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_a_forgotten_crashed_bridge_has_its_tab_closed(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    tab = fake_rex.tabs[inst.rex_block_id]
    tab.proc.kill()
    tab.proc.wait(timeout=10)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert inst.rex_block_id in fake_rex.sessions[inst.rex_session_id]["blocks"]
    await runner.forget(inst.instance_id)
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_a_cancelled_spawn_closes_the_tab_it_opened(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    runner = _rex_runner(runner_config, monkeypatch)
    task = asyncio.ensure_future(runner.spawn("alpha"))
    for _ in range(200):
        if fake_rex.tabs:
            break
        await asyncio.sleep(0.02)
    assert fake_rex.tabs, "the spawn never opened its tab"
    await asyncio.sleep(0.2)  # into the readiness wait
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (block,) = fake_rex.tabs
    sid = next(iter(fake_rex.sessions))
    for _ in range(200):
        if block not in fake_rex.sessions[sid]["blocks"]:
            break
        await asyncio.sleep(0.05)
    assert block not in fake_rex.sessions[sid]["blocks"]
    assert fake_rex.tabs[block].proc.poll() is not None  # nothing runs that no row tracks
    # The row says how it ended, so a later save does not leave a STARTING row behind.
    (inst,) = runner._registry._instances.values()
    assert inst.status is InstanceStatus.STOPPED and inst.intentional_stop is True


async def test_a_tab_closed_before_the_bridge_ran_reads_stopped(
    runner_config, monkeypatch, fake_rex
) -> None:
    def _closed_first(self, session_id, block_id, *_a, **_k):
        fake_rex.close(session_id, block_id)
        return None

    monkeypatch.setattr(RexClient, "bridge_pid", _closed_first)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STOPPED
    assert inst.intentional_stop is True


async def test_a_bridge_with_no_url_by_the_url_timeout_is_running_without_a_link(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.2)
    monkeypatch.setattr(rex_launcher.pty_keeper, "_URL_TIMEOUT", 0.8)
    # Every read fails from the first look on: the URL timeout still makes it ready.
    real_call = RexClient.call

    def _unreadable(self, method, params):
        if method.endswith(".format"):
            raise RexError("busy")
        return real_call(self, method, params)

    monkeypatch.setattr(RexClient, "call", _unreadable)
    runner = _rex_runner(runner_config, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _until_not_starting(inst)
        assert inst.status is InstanceStatus.RUNNING
        assert inst.url is None
    finally:
        await runner.stop(inst.instance_id)


async def test_a_restart_during_startup_keeps_the_tab_and_promotes_the_bridge(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "1.2")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    # The first Clauster goes away: its startup watch with it.
    first._registry._startup_watches[inst.instance_id].cancel()
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    found = second.get_instance_for_project("alpha")
    assert found is not None and found.status is InstanceStatus.STARTING
    assert (found.rex_session_id, found.rex_block_id) == (
        inst.rex_session_id,
        inst.rex_block_id,
    )
    try:
        for _ in range(100):
            await second.poll_once()
            if found.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert found.status is InstanceStatus.RUNNING
        assert found.url is not None and "/code/session_" in found.url
    finally:
        await second.stop(found.instance_id)
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


def test_rex_bridge_alive_checks_the_whole_identity(runner_config, monkeypatch) -> None:
    # The epoch alone is not the identity: a wrong tick count or boot id is another process.
    seen = {}

    def _spy(pid, start, *, start_ticks=None, boot_id=None):
        seen.update(pid=pid, start=start, start_ticks=start_ticks, boot_id=boot_id)
        return True

    monkeypatch.setattr(procutil, "is_live_bridge", _spy)
    from clauster.models import RemoteControlInstance

    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        bridge_pid=42,
        bridge_proc_start=1.5,
        bridge_start_ticks=7,
        bridge_boot_id="boot-1",
    )
    assert spawn_coordinator.SpawnCoordinator._rex_bridge_alive(inst)() is True
    assert seen == {"pid": 42, "start": 1.5, "start_ticks": 7, "boot_id": "boot-1"}
    no_pid = RemoteControlInstance(project="alpha", label="alpha")
    assert spawn_coordinator.SpawnCoordinator._rex_bridge_alive(no_pid)() is False


async def test_a_spawn_cancelled_while_its_tab_opens_still_closes_that_tab(
    runner_config, monkeypatch, fake_rex
) -> None:
    import threading
    import time

    real_open = spawn_coordinator.SpawnCoordinator._open_rex_tab
    opening = threading.Event()

    def _slow_open(self, *args):
        opening.set()
        time.sleep(0.5)  # the cancel lands while the thread still opens the tab
        return real_open(self, *args)

    monkeypatch.setattr(spawn_coordinator.SpawnCoordinator, "_open_rex_tab", _slow_open)
    runner = _rex_runner(runner_config, monkeypatch)
    before = asyncio.all_tasks()
    task = asyncio.ensure_future(runner.spawn("alpha"))
    for _ in range(200):
        if opening.is_set():
            break
        await asyncio.sleep(0.01)
    # As asyncio.run does at shutdown: cancel every task, not only the spawn.
    for other in asyncio.all_tasks() - before - {asyncio.current_task()}:
        other.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(200):
        if fake_rex.tabs and all(
            b not in s["blocks"] for b in fake_rex.tabs for s in fake_rex.sessions.values()
        ):
            break
        await asyncio.sleep(0.05)
    (block,) = fake_rex.tabs
    assert all(block not in s["blocks"] for s in fake_rex.sessions.values())
    assert fake_rex.tabs[block].proc.poll() is not None
    # The row says how it ended, as after a cancel once the tab ids are known, so a later
    # save does not leave a STARTING row with no pid behind.
    (inst,) = runner._registry._instances.values()
    assert inst.status is InstanceStatus.STOPPED and inst.intentional_stop is True


def test_rex_calls_find_the_server_through_claude_env(
    runner_config, monkeypatch, fake_rex
) -> None:
    launch = _rex_runner(
        runner_config,
        monkeypatch,
        env={"REX_SERVER": "/run/user/1000/rex/server.sock", "XDG_RUNTIME_DIR": "/run/user/1000"},
    )._launch
    client = launch.rex_client()
    assert client._env["REX_SERVER"] == "/run/user/1000/rex/server.sock"
    assert client._env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert client._env["REX_AUTOSTART"] == "0"


async def _forget_the_pids(runner, inst) -> None:
    """Make the row and the sidecar look as they did before the bridge pid was known."""
    (sidecar,) = [
        p
        for p in runner._spawner._rediscovery._keeper_sidecars_for(inst.project)
        if json.loads(p.read_text(encoding="utf-8")).get("launcher") == "rex"
    ]
    facts = json.loads(sidecar.read_text(encoding="utf-8"))
    for key in ("bridge_pid", "bridge_proc_start", "bridge_start_ticks", "url"):
        facts.pop(key, None)
    facts["state"] = "starting"
    sidecar.write_text(json.dumps(facts), encoding="utf-8")
    inst.bridge_pid = inst.bridge_proc_start = inst.bridge_start_ticks = None
    inst.status = InstanceStatus.STARTING
    await runner._registry._persist()
    # A persist carries a row's saved pair forward when the card has none, so write the
    # row as the spawn saved it, before the pid was known, straight to the store.
    store = runner._persistence.state_store()
    rows = store.load()
    for key in ("bridge_pid", "bridge_proc_start", "bridge_start_ticks", "bridge_boot_id"):
        rows[inst.instance_id][key] = None
    store.save(rows)
    assert store.load()[inst.instance_id].get("bridge_pid") is None


async def test_a_restart_before_the_bridge_pid_adopts_the_live_bridge_with_its_tab(
    runner_config, monkeypatch, fake_rex
) -> None:
    # Clauster dies after the tab opened and its row was saved, before the bridge pid was
    # known: the live-bridge scan finds the bridge, and the row gives it its tab back.
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    await _forget_the_pids(first, inst)
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    found = second.get_instance_for_project("alpha")
    # Rex named the tab's program, and it is this spawn's bridge: adopted under its own row.
    assert found is not None and found.bridge_pid == fake_rex.tabs[inst.rex_block_id].proc.pid
    assert found.instance_id == inst.instance_id
    assert found.status is InstanceStatus.STARTING
    assert (found.rex_session_id, found.rex_block_id) == (inst.rex_session_id, inst.rex_block_id)
    # Recorded in the sidecar as the spawn would have, so the poll loop's tab read finds it.
    assert _sidecar(inst)["bridge_pid"] == found.bridge_pid
    await second.stop(found.instance_id)
    assert inst.rex_block_id not in fake_rex.sessions[inst.rex_session_id]["blocks"]


async def test_a_dead_bridge_saved_before_its_pid_keeps_the_tab_on_the_card(
    runner_config, monkeypatch, fake_rex
) -> None:
    # The same restart, with the bridge gone too: the STOPPED card still names the tab, so
    # Resume closes it (and its scrollback) before it opens a new one.
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    old_session, old_block = inst.rex_session_id, inst.rex_block_id
    tab = fake_rex.tabs[old_block]
    tab.proc.kill()
    tab.proc.wait(timeout=10)
    await _forget_the_pids(first, inst)
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    card = second.get_instance_for_project("alpha")
    assert card is not None and card.status is InstanceStatus.STOPPED
    assert (card.rex_session_id, card.rex_block_id) == (old_session, old_block)
    # The project-level fallback builds the same card from the same row.
    rebuilt = second._stopped_from_persisted("alpha")
    assert rebuilt is not None
    assert (rebuilt.rex_session_id, rebuilt.rex_block_id) == (old_session, old_block)
    resumed = await second.resume(card.instance_id)
    try:
        assert resumed.status is InstanceStatus.RUNNING, resumed.error_detail
        assert old_block not in fake_rex.sessions[old_session]["blocks"]
    finally:
        await second.stop(resumed.instance_id)


async def test_the_row_is_saved_with_its_tab_before_the_bridge_pid_lookup(
    runner_config, monkeypatch, fake_rex
) -> None:
    runner = _rex_runner(runner_config, monkeypatch)
    real_pid = RexClient.bridge_pid
    saved_rows: list[dict] = []

    def _look(self, session_id, block_id, *args, **kwargs):
        saved_rows.extend(runner._persistence.state_store().load().values())
        return real_pid(self, session_id, block_id, *args, **kwargs)

    monkeypatch.setattr(RexClient, "bridge_pid", _look)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.RUNNING, inst.error_detail
        rows = [r for r in saved_rows if r.get("rex_block_id") == inst.rex_block_id]
        assert rows, saved_rows
        # Saved with the tab, but without the pids until the readiness wait ends.
        assert rows[0].get("bridge_pid") is None
    finally:
        await runner.stop(inst.instance_id)


async def test_a_hard_kill_during_the_readiness_wait_reattaches_the_live_bridge(
    runner_config, monkeypatch, fake_rex
) -> None:
    # Clauster dies in the readiness wait: its row names the tab but holds no pid (saved so
    # on purpose), and the sidecar holds the bridge pid. The restart must find the bridge
    # through the tab, not show a STOPPED card whose Resume or Forget closes a live tab.
    import threading

    waiting, release = threading.Event(), threading.Event()

    def _hang(*_a, **_k):
        waiting.set()
        release.wait(30)
        return rex_launcher.Readiness(state="starting")

    monkeypatch.setattr(rex_launcher, "await_ready", _hang)
    first = _rex_runner(runner_config, monkeypatch)
    task = asyncio.ensure_future(first.spawn("alpha"))
    try:
        assert await asyncio.to_thread(waiting.wait, 30)
        # A hard kill runs none of the spawn's own cleanup: its cancel must not close the
        # tab here. The cancel only lets go of the locks that a dead process would release.
        monkeypatch.setattr(first._spawner._launch, "close_rex_tab", lambda *_a: None)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    (block,) = fake_rex.tabs
    assert fake_rex.tabs[block].proc.poll() is None
    rows = first._persistence.state_store().load()
    (iid,) = [i for i, r in rows.items() if r.get("rex_block_id") == block]
    assert rows[iid].get("bridge_pid") is None  # the shape a hard kill leaves
    second = _rex_runner(runner_config, monkeypatch)
    asked = fake_rex.methods().count("com.superlogical.terminal.process")
    await second.rediscover()
    # The pid the spawn wrote to the sidecar was judged by its own saved pair: Rex was not
    # asked which program the tab runs.
    assert fake_rex.methods().count("com.superlogical.terminal.process") == asked
    found = second.get_instance_for_project("alpha")
    assert found is not None, "the live bridge got no card"
    try:
        assert found.instance_id == iid
        assert found.status is InstanceStatus.STARTING
        assert found.bridge_pid == fake_rex.tabs[block].proc.pid
        assert found.rex_block_id == block
        for _ in range(100):
            await second.poll_once()
            if found.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert found.status is InstanceStatus.RUNNING
        assert found.url is not None and "/code/session_" in found.url
    finally:
        await second.stop(found.instance_id)
    assert block not in fake_rex.sessions[found.rex_session_id]["blocks"]


async def test_a_rex_that_cannot_answer_at_a_restart_is_an_error_card_not_a_stopped_one(
    runner_config, monkeypatch, fake_rex
) -> None:
    # Before the pid was known, only Rex can say what the tab runs. A Rex that does not
    # answer is said plainly on the card, and the tab is left alone.
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    await _forget_the_pids(first, inst)
    fake_rex.down = True
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    card = second.get_instance_for_project("alpha")
    assert card is not None and card.instance_id == inst.instance_id
    assert card.status is InstanceStatus.ERROR
    assert "could not ask Rex" in (card.error_detail or "")
    assert card.bridge_pid is None
    assert (card.rex_session_id, card.rex_block_id) == (inst.rex_session_id, inst.rex_block_id)
    assert inst.rex_block_id in fake_rex.sessions[inst.rex_session_id]["blocks"]
    assert fake_rex.tabs[inst.rex_block_id].proc.poll() is None
    # The poll loop leaves the card as it is: nothing there reads it as gone either.
    await second.poll_once()
    assert card.status is InstanceStatus.ERROR
    assert fake_rex.tabs[inst.rex_block_id].proc.poll() is None


async def test_the_poll_loop_tab_read_waits_out_a_url_split_across_two_reads(
    runner_config, monkeypatch, fake_rex
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    first._registry._startup_watches[inst.instance_id].cancel()
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    found = second.get_instance_for_project("alpha")
    assert found is not None and found.status is InstanceStatus.STARTING
    full = "session_01TESTPTYSESSIONAAAAA"
    screens = iter([f"https://claude.ai/code/{full[:14]}", f"https://claude.ai/code/{full}"])
    last = [""]

    def _screen(self, session_id, block_id):
        last[0] = next(screens, last[0])
        return last[0]

    monkeypatch.setattr(RexClient, "screen_text", _screen)
    try:
        second._spawner.refresh_rex_sidecar(found)
        assert _sidecar(inst)["state"] == "starting"  # part of an id is not a link
        second._spawner.refresh_rex_sidecar(found)
        assert _sidecar(inst)["state"] == "starting"  # a new id: read it once more
        second._spawner.refresh_rex_sidecar(found)
        side = _sidecar(inst)
        assert side["state"] == "ready"
        assert side["connect_url"] == f"https://claude.ai/code/{full}"
    finally:
        await second.stop(found.instance_id)


async def test_a_rex_row_saved_before_its_pid_is_stopped_when_its_tab_is_provably_gone(
    runner_config, monkeypatch, fake_rex
) -> None:
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    await _forget_the_pids(first, inst)
    # A person closed the tab while Clauster was down: Rex no longer knows the block.
    fake_rex.close(inst.rex_session_id, inst.rex_block_id)

    def _gone(self, *_a, **_k):
        raise RexError("rex api call com.superlogical.terminal.process failed: no such block")

    monkeypatch.setattr(RexClient, "bridge_pid", _gone)
    second = _rex_runner(runner_config, monkeypatch)
    await second.rediscover()
    card = second.get_instance_for_project("alpha")
    assert card is not None and card.status is InstanceStatus.STOPPED


async def test_a_rex_row_saved_before_its_pid_needs_its_sidecar_and_a_rex_to_ask(
    runner_config, monkeypatch, fake_rex
) -> None:
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    await _forget_the_pids(first, inst)
    second = _rex_runner(runner_config, monkeypatch)

    def _no_rex():
        raise RexError("the rex command was not found")

    monkeypatch.setattr(second._rediscovery, "_rex_client", _no_rex)
    await second.rediscover()
    card = second.get_instance_for_project("alpha")
    assert card is not None and card.status is InstanceStatus.ERROR
    assert "the rex command was not found" in (card.error_detail or "")
    # With no sidecar that names the tab (the spawn writes it before the row, so only a
    # pruned log set has none) there is no debug log to prove a pid against, and no
    # question for Rex: the row keeps the STOPPED card it had before.
    SessionRunner._sidecar_path_for(Path(inst.bridge_debug_log_path)).unlink()
    third = _rex_runner(runner_config, monkeypatch)
    monkeypatch.setattr(third._rediscovery, "_rex_client", _no_rex)
    await third.rediscover()
    card = third.get_instance_for_project("alpha")
    assert card is not None and card.status is InstanceStatus.STOPPED


async def test_only_a_startup_that_saves_asks_rex_about_a_row_saved_before_its_pid(
    runner_config, monkeypatch, fake_rex
) -> None:
    first = _rex_runner(runner_config, monkeypatch)
    inst = await first.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING, inst.error_detail
    await _forget_the_pids(first, inst)
    pid = fake_rex.tabs[inst.rex_block_id].proc.pid
    # The poll-time adoption of rows another process saved never asks Rex: this row's
    # missing pid keeps it out on purpose.
    second = _rex_runner(runner_config, monkeypatch)
    asked = len(fake_rex.calls)
    await second._reattach_rows_with_pids(
        second._discovered(), live_only=True, write_sidecars=False
    )
    assert len(fake_rex.calls) == asked
    assert inst.instance_id not in second._registry._instances
    # A headless run (`clauster status`) finds the bridge, but leaves the sidecar to the
    # service, which may still be writing it for its own spawn.
    await second.rediscover(persist=False)
    found = second._registry._instances[inst.instance_id]
    assert found.bridge_pid == pid
    assert "bridge_pid" not in _sidecar(inst)
