"""Runner wiring for pty / true-resume mode (`claude.launch_mode: pty`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import psutil
import pytest

from clauster import procutil, spawn_coordinator, task_limits
from clauster.bridge_launch import BridgeLaunch
from clauster.config import ClausterConfig
from clauster.db.persistence import Persistence
from clauster.models import InstanceStatus
from clauster.runner import SessionRunner
from clauster.spawn_coordinator import SpawnCoordinator

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")

# Fixed instance_id UUID for seeding StateStore (keyed by instance_id since #777).


@contextlib.contextmanager
def _db_persistence(state_dir):
    """Yield a ``Persistence`` on ``state_dir``, disposing its engine on exit."""
    state_dir.mkdir(parents=True, exist_ok=True)
    persistence = Persistence(state_dir)
    try:
        yield persistence
    finally:
        persistence.dispose()


def _db_save(state_dir, records):
    """Seed ``records`` into a DB-backed StateStore on ``state_dir``, then dispose."""
    with _db_persistence(state_dir) as persistence:
        persistence.state_store().save(records)


def _pty_runner(runner_config) -> tuple[SessionRunner, Path]:
    config, claude_json = runner_config
    pty_config = ClausterConfig(
        projects_root=config.projects_root,
        state_dir=config.state_dir,
        claude={"binary": config.claude.binary, "launch_mode": "pty"},
    )
    return SessionRunner(pty_config, claude_json=claude_json), claude_json


# ----- live-screen tap wiring (#534) ----------------------------------------


def test_keeper_launch_cmd_includes_screen_sidecar_only_when_given() -> None:
    """The `--screen-sidecar` flag is passed to the keeper only when a path is supplied (#534)."""
    off = SessionRunner._keeper_launch_cmd(
        Path("/s.json"), Path("/cwd"), ["claude", "x"], state_dir=Path("/state")
    )
    assert "--screen-sidecar" not in off
    on = SessionRunner._keeper_launch_cmd(
        Path("/s.json"),
        Path("/cwd"),
        ["claude", "x"],
        Path("/s.screen.json"),
        state_dir=Path("/state"),
    )
    # str(Path(...)) so the expected value is OS-portable (backslash path on Windows CI).
    assert on[on.index("--screen-sidecar") + 1] == str(Path("/s.screen.json"))
    # the bridge argv stays intact after the `--` separator in both cases
    assert on[on.index("--") + 1 :] == ["claude", "x"]
    assert off[off.index("--") + 1 :] == ["claude", "x"]


def test_keeper_launch_cmd_passes_state_dir_for_managed_deps() -> None:
    """The keeper cmd carries `--state-dir` so a `deps install`'d pyte can load (#1486)."""
    cmd = SessionRunner._keeper_launch_cmd(
        Path("/s.json"), Path("/cwd"), ["claude", "x"], state_dir=Path("/var/lib/clauster")
    )
    # str(Path(...)) so the expected value is OS-portable (backslash path on Windows CI).
    assert cmd[cmd.index("--state-dir") + 1] == str(Path("/var/lib/clauster"))
    # the flag sits before the `--` separator, never inside the bridge argv
    assert cmd.index("--state-dir") < cmd.index("--")


def test_keeper_launch_cmd_uses_module_form_when_not_frozen(monkeypatch) -> None:
    """A source/venv install runs the keeper as `<python> -m clauster.pty_keeper …`."""
    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd = SessionRunner._keeper_launch_cmd(
        Path("/s.json"), Path("/cwd"), ["claude", "x"], state_dir=Path("/state")
    )
    # `-P` keeps the working directory off the keeper's sys.path (TASK-616).
    assert cmd[:4] == [sys.executable, "-P", "-m", "clauster.pty_keeper"]
    assert procutil.KEEPER_SUBCOMMAND not in cmd
    # the flag sits before `-m`, so the cmdline gate still recognizes the keeper
    assert procutil.is_keeper_cmdline(cmd)


def test_keeper_launch_cmd_uses_subcommand_when_frozen(monkeypatch) -> None:
    """A frozen (PyInstaller) build re-invokes itself: `<exe> __pty-keeper__ …`, never `-m`.

    Under a one-file binary ``sys.executable`` IS the clauster binary, so the `-m` form
    would make clauster's argparse reject the keeper — the exact failure this guards.
    """
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    # In a real frozen build sys.executable is the clauster binary, not the test's python.
    monkeypatch.setattr(sys, "executable", "/opt/clauster/clauster")
    cmd = SessionRunner._keeper_launch_cmd(
        Path("/s.json"), Path("/cwd"), ["claude", "x"], state_dir=Path("/state")
    )
    assert cmd[:2] == ["/opt/clauster/clauster", procutil.KEEPER_SUBCOMMAND]
    assert "-m" not in cmd
    # the bridge argv still survives intact after the `--` separator
    assert cmd[cmd.index("--") + 1 :] == ["claude", "x"]
    # and procutil recognizes the very command this produces as a keeper (round-trip)
    assert procutil.is_keeper_cmdline(cmd)


def test_screen_sidecar_path_sits_beside_the_keeper_sidecar() -> None:
    """The screen sidecar is `<stem>.screen.json`, beside the keeper discovery JSON (#534)."""
    log = Path("/logs/alpha-123-0.log")
    assert SessionRunner._screen_sidecar_path_for(log).name == "alpha-123-0.screen.json"


# ----- pure unit: argv + status + signalling --------------------------------


def test_build_pty_bridge_argv_uses_flag_form(runner_config) -> None:
    runner, _ = _pty_runner(runner_config)
    argv = runner._build_pty_bridge_argv(Path("/tmp/x.log"), "alpha", "default", resume=False)
    assert argv[1] == "--remote-control"  # flag form, not the `remote-control` subcommand
    assert "alpha" in argv
    assert "--permission-mode" in argv and "default" in argv
    assert "--spawn" not in argv  # single-session: no spawn/capacity
    assert "--continue" not in argv


def test_build_pty_bridge_argv_omits_permission_mode_for_inherit(runner_config) -> None:
    # #1231: the sentinel emits NO --permission-mode on the flag-form bridge either —
    # the two bridge argvs are separate builders, so each is asserted on its own.
    runner, _ = _pty_runner(runner_config)
    argv = runner._build_pty_bridge_argv(Path("/tmp/x.log"), "alpha", "inherit", resume=True)
    assert "--permission-mode" not in argv
    assert "inherit" not in argv  # the sentinel never reaches the subprocess
    assert "--continue" in argv  # the rest of the flag-form argv is untouched


def test_build_pty_bridge_argv_resume_adds_continue(runner_config) -> None:
    runner, _ = _pty_runner(runner_config)
    argv = runner._build_pty_bridge_argv(Path("/tmp/x.log"), "alpha", "plan", resume=True)
    assert "--continue" in argv  # this is what restores prior context on restart


def test_build_pty_bridge_argv_resume_session_adds_fork(runner_config) -> None:
    """#303: an operator-picked past conversation forks into the NEW session.

    ``--resume <uuid> --fork-session`` — fork mints a fresh session id, so the
    picked conversation itself is never clobbered (spawn-alongside, #669).
    """
    runner, _ = _pty_runner(runner_config)
    uuid = "12345678-1234-1234-1234-123456789abc"
    argv = runner._build_pty_bridge_argv(
        Path("/tmp/x.log"), "alpha", "default", resume=False, resume_session_id=uuid
    )
    assert argv[argv.index("--resume") + 1] == uuid
    assert "--fork-session" in argv
    assert "--continue" not in argv  # fork-a-past-conversation, not a revive


def test_build_pty_bridge_argv_revive_wins_over_resume_session(runner_config) -> None:
    """The internal revive path (resume=True) takes precedence — never both flags.

    Upstream validation (:meth:`_spawn_locked`) already rejects the combination;
    this pins the builder's own precedence so a future refactor can't emit an
    ambiguous ``--continue --resume`` argv.
    """
    runner, _ = _pty_runner(runner_config)
    argv = runner._build_pty_bridge_argv(
        Path("/tmp/x.log"),
        "alpha",
        "default",
        resume=True,
        resume_session_id="12345678-1234-1234-1234-123456789abc",
    )
    assert "--continue" in argv
    assert "--resume" not in argv
    assert "--fork-session" not in argv


def test_build_pty_bridge_argv_never_adds_verbose(runner_config) -> None:
    """The verbose toggle is standard-only — the pty flag-form keeper never gets --verbose."""
    runner, claude_json = _pty_runner(runner_config)
    runner._config.instance_defaults.verbose = True
    argv = runner._build_pty_bridge_argv(Path("/tmp/x.log"), "alpha", "default", resume=False)
    assert "--verbose" not in argv  # would corrupt the live-screen tap / PTY render


def test_is_pty_mode_gated_on_config_and_platform(runner_config) -> None:
    pty_runner, _ = _pty_runner(runner_config)
    std_runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    assert std_runner._is_pty_mode() is False
    assert pty_runner._is_pty_mode() is (sys.platform != "win32")


def test_is_pty_mode_honors_prior_instance_over_config(runner_config) -> None:
    """A resume follows the bridge's *recorded* mode, not the live config.

    The config only seeds brand-new bridges; once a bridge has launched its mode
    is fixed on the instance, so stop() and resume() can never disagree about the
    same bridge after the config is edited underneath it.
    """
    from clauster.models import RemoteControlInstance

    std_runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    pty_runner, _ = _pty_runner(runner_config)
    pty_inst = RemoteControlInstance(project="a", label="a", resume_mode="pty")
    std_inst = RemoteControlInstance(project="b", label="b", resume_mode="standard")

    # config=standard but the bridge was launched pty -> resume stays pty (POSIX)
    assert std_runner._is_pty_mode(pty_inst) is (sys.platform != "win32")
    # config=pty but the bridge was launched standard -> resume stays standard
    assert pty_runner._is_pty_mode(std_inst) is False
    # no prior (a brand-new spawn) still follows the config default
    assert std_runner._is_pty_mode() is False
    assert pty_runner._is_pty_mode() is (sys.platform != "win32")


def test_is_pty_mode_explicit_request_wins(runner_config) -> None:
    """The per-launch picker (an explicit requested mode) overrides config and prior."""
    from clauster.models import RemoteControlInstance

    std_runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    pty_runner, _ = _pty_runner(runner_config)
    prior_std = RemoteControlInstance(project="a", label="a", resume_mode="standard")

    # explicit pty wins over a standard config (POSIX)
    assert std_runner._is_pty_mode(requested="pty") is (sys.platform != "win32")
    # explicit standard wins over a pty config
    assert pty_runner._is_pty_mode(requested="standard") is False
    # an explicit request also wins over a prior instance's recorded mode
    assert std_runner._is_pty_mode(prior_std, requested="pty") is (sys.platform != "win32")


def test_is_pty_mode_false_on_windows(runner_config, monkeypatch) -> None:
    """pty is POSIX-only: on Windows the guard returns False no matter what —
    config, an explicit request, or a prior pty instance all fall back to standard.
    """
    from clauster.models import RemoteControlInstance

    monkeypatch.setattr("clauster.runner.sys.platform", "win32")
    pty_runner, _ = _pty_runner(runner_config)  # config resume_mode == "pty"
    prior_pty = RemoteControlInstance(project="a", label="a", resume_mode="pty")

    assert pty_runner._is_pty_mode() is False  # config says pty, Windows overrides
    assert pty_runner._is_pty_mode(requested="pty") is False  # explicit pty too
    assert pty_runner._is_pty_mode(prior_pty) is False  # a recorded pty bridge too


async def test_spawn_rejects_invalid_resume_mode(runner_config) -> None:
    """A bad per-launch resume_mode is rejected before launch (no fake claude needed)."""
    from clauster.runner import InvalidSpawnOption

    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    with pytest.raises(InvalidSpawnOption):
        await runner.spawn("alpha", resume_mode="bogus")


@_POSIX_ONLY
async def test_spawn_explicit_pty_overrides_standard_config(runner_config) -> None:
    """The picker can choose pty even when the config default is standard."""
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])  # config=standard
    inst = await runner.spawn("alpha", resume_mode="pty")
    try:
        assert inst.resume_mode == "pty"
        assert inst.status is InstanceStatus.RUNNING
        assert inst.url is not None and "/code/session_" in inst.url
        assert isinstance(inst.keeper_pid, int)
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_only_a_standard_spawn_runs_the_ended_session_pass(
    runner_config, monkeypatch
) -> None:
    # The two modes stay separate: a pty spawn must not read the standard bridges' logs.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    calls: list[int] = []

    async def _count() -> None:
        calls.append(1)

    monkeypatch.setattr(runner, "_retire_ended_starters", _count)
    pty = await runner.spawn("alpha", resume_mode="pty")
    assert calls == []
    await runner.stop(pty.instance_id)
    standard = await runner.spawn("alpha", resume_mode="standard")
    assert calls  # positive control: the same counter sees a standard spawn
    await runner.stop(standard.instance_id)


@_POSIX_ONLY
async def test_spawn_pty_ignores_custom_name(runner_config) -> None:
    """#780 disposition: pty (the flag form) has no --name equivalent.

    ``label`` (and the positional name actually passed to ``--remote-control``)
    stay the project name, unlike a standard bridge where the same
    ``custom_name`` becomes ``--name`` (see
    test_spawn_controls.test_spawn_custom_name_reaches_argv_and_label).
    """
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])  # config=standard
    inst = await runner.spawn("alpha", resume_mode="pty", custom_name="My Custom Bridge")
    try:
        assert inst.resume_mode == "pty"
        assert inst.label == "alpha"
        argv = json.loads(Path(str(inst.bridge_debug_log_path) + ".argv.json").read_text())
        assert argv[argv.index("--remote-control") + 1] == "alpha"
    finally:
        await runner.stop(inst.instance_id)


def _seed_transcript(runner_config, project: str, session_uuid: str) -> None:
    """Plant a one-turn transcript for ``project`` so the uuid resolves as ITS conversation.

    The project-scope gate (#303, Greptile P1) resolves resume_session_id against
    the project's own transcript dir (the import-time CLAUDE_PROJECTS_DIR — already
    HOME-isolated by the suite-wide conftest), so a spawn test with a picked
    conversation must stage one, exactly like the picker's own listing source.
    """
    from clauster.pointers import CLAUDE_PROJECTS_DIR, sanitize_cwd

    project_path = (runner_config[0].projects_root / project).resolve()
    tdir = CLAUDE_PROJECTS_DIR / sanitize_cwd(project_path)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{session_uuid}.jsonl").write_text(
        json.dumps({"message": {"role": "user", "content": "seeded for fork"}}) + "\n",
        encoding="utf-8",
    )


async def test_spawn_rejects_resume_session_id_with_revive(runner_config) -> None:
    """resume_session_id + the internal revive path is ambiguous — rejected up front (#303)."""
    from clauster.runner import InvalidSpawnOption

    runner, _ = _pty_runner(runner_config)
    with pytest.raises(InvalidSpawnOption, match="cannot be combined"):
        await runner.spawn(
            "alpha", resume=True, resume_session_id="12345678-1234-1234-1234-123456789abc"
        )


async def test_spawn_rejects_resume_session_id_for_standard(runner_config) -> None:
    """resume_session_id is pty-only — a standard launch rejects it, never ignores it (#303)."""
    from clauster.runner import InvalidSpawnOption

    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])  # config=standard
    with pytest.raises(InvalidSpawnOption, match="requires the pty"):
        await runner.spawn(
            "alpha",
            resume_mode="standard",
            resume_session_id="12345678-1234-1234-1234-123456789abc",
        )


async def test_spawn_rejects_resume_session_id_when_config_default_standard(runner_config) -> None:
    """resume_mode OMITTED + config default standard → still pty-only-rejected (#303).

    The pty-only gate keys off the RESOLVED effective mode, so the config-default
    path (no per-launch picker choice) must reject exactly like an explicit
    resume_mode="standard" request.
    """
    from clauster.runner import InvalidSpawnOption

    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])  # config=standard
    with pytest.raises(InvalidSpawnOption, match="requires the pty"):
        await runner.spawn("alpha", resume_session_id="12345678-1234-1234-1234-123456789abc")


@_POSIX_ONLY
async def test_spawn_resume_session_honored_when_config_default_pty(runner_config) -> None:
    """resume_mode OMITTED + config default pty → the pick still reaches the argv (#303)."""
    runner, _ = _pty_runner(runner_config)  # config launch_mode=pty
    uuid = "0badcafe-0000-4000-8000-00000000c0de"
    _seed_transcript(runner_config, "alpha", uuid)
    inst = await runner.spawn("alpha", resume_session_id=uuid)
    try:
        assert inst.resume_mode == "pty"
        argv = json.loads(Path(str(inst.bridge_debug_log_path) + ".argv.json").read_text())
        assert argv[argv.index("--resume") + 1] == uuid
        assert "--fork-session" in argv
    finally:
        await runner.stop(inst.instance_id)


async def test_spawn_rejects_malformed_resume_session_id(runner_config) -> None:
    """Anything but a strict UUID shape is rejected BEFORE it can reach a subprocess argv."""
    from clauster.runner import InvalidSpawnOption

    runner, _ = _pty_runner(runner_config)
    for bad in ("../../etc/passwd", "$(rm -rf /)", "session_DEADBEEF", "1234", ""):
        with pytest.raises(InvalidSpawnOption, match="session UUID"):
            await runner.spawn("alpha", resume_mode="pty", resume_session_id=bad)


@_POSIX_ONLY
async def test_spawn_rejects_resume_session_id_of_other_project(runner_config) -> None:
    """A well-formed uuid that is NOT this project's conversation is rejected (#303).

    The cross-project boundary: beta's conversation uuid must never fork into an
    alpha session (Greptile P1) — fail closed, before any spawn side effect.
    POSIX-only: on Windows the pty-only check rejects earlier (no pty mode), so
    the boundary check is unreachable there.
    """
    from clauster.runner import InvalidSpawnOption

    runner, _ = _pty_runner(runner_config)
    uuid = "aaaabbbb-cccc-4ddd-8eee-ffff00001111"
    _seed_transcript(runner_config, "beta", uuid)  # belongs to beta, not alpha
    with pytest.raises(InvalidSpawnOption, match="not a conversation of project"):
        await runner.spawn("alpha", resume_mode="pty", resume_session_id=uuid)


@_POSIX_ONLY
async def test_spawn_rejects_resume_session_id_when_transcript_dir_ambiguous(
    runner_config, monkeypatch
) -> None:
    """Two projects colliding onto one sanitized transcript dir → fork refused (#303).

    Claude keys transcripts by sanitize_cwd (non-alphanumerics → "-"), so project
    paths differing only in punctuation share a dir; membership can't then prove
    ownership, so the fork fails closed (Greptile P1 follow-up)."""

    from clauster.runner import InvalidSpawnOption

    runner, _ = _pty_runner(runner_config)
    uuid = "ccccdddd-eeee-4fff-8aaa-bbbbccccdddd"
    _seed_transcript(runner_config, "alpha", uuid)
    # Force a second discovered project whose path sanitizes to alpha's dir (a twin
    # of the real alpha project with a different name but the SAME cwd).
    real_alpha = runner._discovered()["alpha"]
    twin = real_alpha.model_copy(update={"name": "alpha-twin"})
    monkeypatch.setattr(runner, "_discovered", lambda: {"alpha": real_alpha, "alpha-twin": twin})
    with pytest.raises(InvalidSpawnOption, match="ownership is ambiguous"):
        await runner.spawn("alpha", resume_mode="pty", resume_session_id=uuid)


@_POSIX_ONLY
async def test_spawn_fork_refused_when_the_colliding_project_is_hung(
    runner_config, monkeypatch
) -> None:
    """A colliding folder that discovery skips as hung still refuses the fork (TASK-586).

    ``foo_bar`` sits on a mount that does not answer, so discovery leaves it out. Its
    path still sanitizes to the transcript dir of ``foo-bar``, so the gate must count it
    and fail closed, not pass because the twin is missing from the project list.
    """
    from clauster.runner import InvalidSpawnOption

    projects_root = runner_config[0].projects_root
    (projects_root / "foo-bar").mkdir()
    runner, _ = _pty_runner(runner_config)
    uuid = "ddddeeee-ffff-4aaa-8bbb-ccccddddeeee"
    _seed_transcript(runner_config, "foo-bar", uuid)
    asked: list[Path] = []

    def _unanswered(root: Path) -> list[Path]:
        asked.append(root)
        return [root / "foo_bar"]

    monkeypatch.setattr("clauster.spawn_coordinator.unanswered_entries", _unanswered)
    with pytest.raises(InvalidSpawnOption, match=r"ownership is ambiguous"):
        await runner.spawn("foo-bar", resume_mode="pty", resume_session_id=uuid)
    assert asked == [projects_root]


@_POSIX_ONLY
async def test_spawn_pty_resume_session_reaches_argv(runner_config) -> None:
    """A valid picked uuid rides the spawn to the bridge argv as --resume + --fork-session."""
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])  # config=standard
    uuid = "abcdefab-1234-5678-9abc-def012345678"
    _seed_transcript(runner_config, "alpha", uuid)
    inst = await runner.spawn("alpha", resume_mode="pty", resume_session_id=uuid)
    try:
        assert inst.resume_mode == "pty"
        argv = json.loads(Path(str(inst.bridge_debug_log_path) + ".argv.json").read_text())
        assert argv[argv.index("--resume") + 1] == uuid
        assert "--fork-session" in argv
        assert "--continue" not in argv
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_spawn_pty_launch_failure_sets_error(
    runner_config, tmp_path, monkeypatch, caplog
) -> None:
    """A keeper that fails to launch (OSError) marks the instance ERROR and persists it."""
    from clauster.models import Project, RemoteControlInstance

    runner, _ = _pty_runner(runner_config)

    persisted = []

    async def _spy_persist() -> None:
        persisted.append(True)

    monkeypatch.setattr(runner._registry, "_persist", _spy_persist)

    token = "session_01ABCDEFGHJKMNPQRSTVWXYZ"

    def boom(*a, **k):
        raise OSError(f"{'x' * 3000} {token} openpty: too many open files")

    monkeypatch.setattr(runner._launch, "_popen_keeper", boom)

    proj = Project(name="alpha", path=runner_config[0].projects_root / "alpha")
    inst = RemoteControlInstance(project="alpha", label="alpha", resume_mode="pty")
    log_path = tmp_path / "alpha.log"

    out = await runner._spawn_pty(inst, proj, "alpha", log_path, "default", resume=False)

    assert out.status is InstanceStatus.ERROR
    # TASK-515: the reason is kept, redacted and bounded.
    detail = out.error_detail or ""
    assert detail.endswith("openpty: too many open files")
    assert token not in detail and len(detail) == 2000
    assert "too many open files" in caplog.text and token not in caplog.text
    assert persisted == [True]  # the ERROR state was persisted, not swallowed


@_POSIX_ONLY
async def test_spawn_pty_screen_sidecar_gated_on_config(
    runner_config, tmp_path, monkeypatch
) -> None:
    """The keeper receives a screen sidecar only when claude.pty_screen_enabled is on (#534)."""
    from clauster.models import Project, RemoteControlInstance

    captured: dict = {}

    def _capture(cwd, sidecar, bridge_argv, screen_sidecar=None, *, state_dir=None):
        captured["screen_sidecar"] = screen_sidecar
        raise OSError("captured — stop before the real keeper launch")

    async def _noop_persist() -> None:
        pass

    proj = Project(name="alpha", path=runner_config[0].projects_root / "alpha")
    log_path = tmp_path / "alpha.log"

    def _run(runner) -> None:
        monkeypatch.setattr(runner._launch, "_popen_keeper", _capture)
        monkeypatch.setattr(runner._registry, "_persist", _noop_persist)
        inst = RemoteControlInstance(project="alpha", label="alpha", resume_mode="pty")
        return runner._spawn_pty(inst, proj, "alpha", log_path, "default", resume=False)

    # flag OFF (default) -> no screen sidecar handed to the keeper
    off_runner, _ = _pty_runner(runner_config)
    await _run(off_runner)
    assert captured["screen_sidecar"] is None

    # flag ON -> a `.screen.json` sidecar beside the keeper sidecar
    captured.clear()
    cfg = runner_config[0]
    on_cfg = ClausterConfig(
        projects_root=cfg.projects_root,
        state_dir=cfg.state_dir,
        claude={"binary": cfg.claude.binary, "launch_mode": "pty", "pty_screen_enabled": True},
    )
    on_runner = SessionRunner(on_cfg, claude_json=runner_config[1])
    await _run(on_runner)
    assert captured["screen_sidecar"] is not None
    assert captured["screen_sidecar"].name.endswith(".screen.json")


class _FakeProc:
    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def poll(self):  # noqa: ANN201 — mimic subprocess.Popen.poll
        return None if self._alive else 0


def test_apply_pty_info_status_transitions(runner_config) -> None:
    runner, _ = _pty_runner(runner_config)
    from clauster.models import RemoteControlInstance

    # connect_url + keeper alive -> RUNNING, and the deep link fields are set.
    inst = RemoteControlInstance(project="alpha", label="alpha")
    runner._apply_pty_info(
        inst,
        {
            "bridge_pid": 4321,
            "bridge_proc_start": 123.0,
            "connect_url": "https://claude.ai/code/session_01ABC",
            "session_id": "session_01ABC",
            "state": "ready",
        },
        _FakeProc(alive=True),
    )
    assert inst.status is InstanceStatus.RUNNING
    assert inst.bridge_pid == 4321
    assert inst.bridge_proc_start == 123.0
    assert inst.url == "https://claude.ai/code/session_01ABC"
    assert inst.starter_session_id == "session_01ABC"

    # keeper dead before a url -> ERROR
    err = RemoteControlInstance(project="beta", label="beta")
    runner._apply_pty_info(err, {"state": "error", "error": "boom"}, _FakeProc(alive=False))
    assert err.status is InstanceStatus.ERROR

    # alive, not yet registered -> STARTING (startup-watch will promote)
    starting = RemoteControlInstance(project="gamma", label="gamma")
    runner._apply_pty_info(starting, {"bridge_pid": 9, "state": "starting"}, _FakeProc(alive=True))
    assert starting.status is InstanceStatus.STARTING


def test_apply_pty_info_ready_without_url_is_running(runner_config) -> None:
    # A --continue resume reaches state "ready" with NO connect_url (it reconnected
    # without re-printing the URL). A live keeper+bridge must read RUNNING, not ERROR.
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha")
    runner._apply_pty_info(inst, {"bridge_pid": 7, "state": "ready"}, _FakeProc(alive=True))
    assert inst.status is InstanceStatus.RUNNING
    assert inst.url is None  # no deep link captured on a URL-less resume (expected)
    assert inst.notice is None  # ... and no advisory: nothing said WHY, so we claim nothing


def test_apply_pty_info_stamps_the_current_boot_id_beside_the_ticks(runner_config, monkeypatch):
    # #1401: a pty spawn folds the sidecar through `_apply_pty_info`, not `_spawn_locked`'s own
    # stamp, so the boot id must land here beside the ticks. Without it a pty bridge persists
    # boot-id-less and keeps the coarse-epoch comparison until a later reattach re-stamps it.
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.procutil.proc_boot_id", lambda: "spawn-boot-uuid")
    inst = RemoteControlInstance(project="alpha", label="alpha")
    runner._apply_pty_info(
        inst,
        {
            "bridge_pid": 7,
            "bridge_proc_start": 1.0,
            "bridge_start_ticks": 770579,
            "state": "ready",
        },
        _FakeProc(alive=True),
    )
    assert inst.bridge_start_ticks == 770579
    assert inst.bridge_boot_id == "spawn-boot-uuid", "the pty spawn must stamp the boot id too"


# -- #1390: the keeper's advisory `note` reaches the card as `notice` -------------------


def test_apply_pty_info_lifts_the_keeper_note_onto_the_row(runner_config) -> None:
    # A running pty bridge whose keeper gave up on the connect URL because its screen
    # would not render. `error_detail` is the wrong channel (the frontend binds it to the
    # error/ended zones), so the reason rides a separate `notice` field on a RUNNING row.
    from clauster.models import RemoteControlInstance
    from clauster.pty_keeper import _SCREEN_FAULT_NOTE

    runner, _ = _pty_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha")
    runner._apply_pty_info(
        inst,
        {"bridge_pid": 7, "state": "ready", "note": _SCREEN_FAULT_NOTE},
        _FakeProc(alive=True),
    )
    assert inst.status is InstanceStatus.RUNNING  # a note is not a failure
    assert inst.url is None
    assert inst.notice == _SCREEN_FAULT_NOTE
    assert inst.error_detail is None  # never routed through the error channel


def test_apply_pty_info_clears_a_notice_the_sidecar_no_longer_carries(runner_config) -> None:
    # The startup watch re-folds the same sidecar every tick. Unlike the pid/URL fields
    # (which only ever gain a value), a note describes the CURRENT sidecar — so one that
    # went away must leave the card, or an advisory would stick to a row that recovered.
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha", notice="stale advisory")
    runner._apply_pty_info(inst, {"bridge_pid": 7, "state": "ready"}, _FakeProc(alive=True))
    assert inst.notice is None


@pytest.mark.parametrize("note", [None, 123, True, "", "   ", ["a"], {"a": 1}])
def test_sidecar_notice_rejects_a_non_string_note(note) -> None:
    # A sidecar is an on-disk file a hand edit or a corrupt write can put anything into,
    # and this value renders on the dashboard. Junk degrades to "no chip", never to an
    # empty advisory or a stringified object.
    from clauster.runner import _sidecar_notice

    assert _sidecar_notice({"note": note}) is None
    assert _sidecar_notice({}) is None  # absent entirely


def test_sidecar_notice_is_redacted_and_bounded() -> None:
    # Same treatment `_capture_error_detail` gives the other operator-visible text field:
    # nothing reaching the browser skips `redact` (invariant 4). Bounded from the HEAD,
    # not the tail — a note is one sentence written front-first.
    from clauster.runner import _NOTICE_MAX_CHARS, _sidecar_notice

    leaky = f"see https://claude.ai/code/session_01LEAKAAAAAAAAAAAAAAAA {'x' * 500}"
    out = _sidecar_notice({"note": leaky})
    assert out is not None
    assert "session_01LEAKAAAAAAAAAAAAAAAA" not in out  # redacted, not passed through
    assert len(out) == _NOTICE_MAX_CHARS
    assert out.startswith("see ")  # head kept


def test_the_notice_redaction_has_a_positive_control() -> None:
    # PIN: the session-id shape above really is something `redact_for_disk` rewrites. If
    # a redact change stopped matching it and nothing pinned that, the assertion above
    # would keep passing while proving nothing.
    from clauster import redact

    raw = "see https://claude.ai/code/session_01LEAKAAAAAAAAAAAAAAAA"
    assert redact.redact_for_disk(raw) != raw


def test_apply_pty_info_rejects_bool_bridge_pid(runner_config) -> None:
    # `bool` is a subclass of `int`; a sidecar carrying "bridge_pid": true must not
    # persist pid 1 (alive on every host -> a row that reads live forever). Same guard
    # as _row_int / procutil / pty_keeper (#1182).
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    inst = RemoteControlInstance(project="alpha", label="alpha")
    runner._apply_pty_info(
        inst,
        {"bridge_pid": True, "bridge_proc_start": 123.0, "state": "ready"},
        _FakeProc(alive=True),
    )
    assert inst.bridge_pid is None  # bool rejected, not folded to pid 1
    assert inst.bridge_proc_start is None  # gated behind a valid bridge_pid


def test_await_ready_pty_returns_on_ready_without_url(runner_config, tmp_path) -> None:
    runner, _ = _pty_runner(runner_config)
    sidecar = tmp_path / "sc.json"
    sidecar.write_text(json.dumps({"state": "ready", "bridge_pid": 7}))
    info = runner._await_ready_pty(sidecar, _FakeProc(alive=True))
    assert info.get("state") == "ready"  # returns promptly on "ready", not only connect_url


def test_await_ready_pty_returns_when_keeper_exits_before_ready(
    runner_config, tmp_path, monkeypatch
) -> None:
    # A keeper (and thus bridge) that dies before publishing a connect URL must NOT block
    # _await_ready_pty until _READY_TIMEOUT — the dead-proc arm returns the last snapshot at
    # once. Drive a dead _FakeProc with a sidecar still "starting" (no connect_url) and assert
    # it returns that snapshot without one poll sleep.
    runner, _ = _pty_runner(runner_config)
    sidecar = tmp_path / "sc.json"
    sidecar.write_text(json.dumps({"state": "starting", "bridge_pid": 11}))

    def must_not_sleep(seconds: float) -> None:
        raise AssertionError(f"polled ({seconds}s) instead of returning on the dead keeper")

    # Only the module's own `time`, not the global `time.sleep`.
    clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=must_not_sleep)
    monkeypatch.setattr("clauster.spawn_coordinator.time", clock)

    info = runner._await_ready_pty(sidecar, _FakeProc(alive=False))

    assert info.get("state") == "starting"  # last snapshot, not a synthesized ready/error
    assert info.get("connect_url") is None


def test_keeper_pid_skips_sidecar_with_mismatched_proc_start(runner_config) -> None:
    # PID-reuse defense: a sidecar whose bridge_pid matches but whose bridge_proc_start drifts
    # beyond _PROC_START_TOLERANCE is a stale entry that merely recycled the pid — it must be
    # rejected so stop()/poll_once never reap an unrelated process tree. With only that sidecar
    # present, the lookup falls through to None.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 5555,
                "bridge_pid": 4242,
                "bridge_proc_start": 100.0,
                "state": "ready",
            }
        )
    )

    # same pid, but proc-start off by far more than _PROC_START_TOLERANCE (2.0s)
    assert (
        runner._recover_keeper_pid(
            "alpha", bridge_pid=4242, bridge_proc_start=1000.0, bridge_start_ticks=None
        )
        is None
    )
    # the in-tolerance lookup still resolves the keeper, proving the skip is the proc-start guard
    assert (
        runner._recover_keeper_pid(
            "alpha", bridge_pid=4242, bridge_proc_start=100.5, bridge_start_ticks=None
        )
        == 5555
    )


def test_recover_keeper_pid_returns_none_when_keeper_pid_missing(runner_config) -> None:
    # A matched sidecar (pid + proc-start) that carries no usable keeper_pid yields None rather
    # than a bogus pid — the runner must never hand stop()/poll_once a non-int to signal.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "beta-1700000000000-0.keeper.json").write_text(
        json.dumps({"keeper_pid": None, "bridge_pid": 4242, "bridge_proc_start": 100.0})
    )

    assert (
        runner._recover_keeper_pid(
            "beta", bridge_pid=4242, bridge_proc_start=100.0, bridge_start_ticks=None
        )
        is None
    )


def _states_until_keeper_ready(tmp_path, monkeypatch, argv) -> list:
    """Run ``run_keeper`` until it publishes "ready", then reap the bridge so it returns.

    Deterministic — the bridge BLOCKS until killed, so "ready" (published once the URL
    timeout lapses while the bridge is alive) is always observed before the bridge can
    exit. There is no wall-clock margin to lose under load: the old form let a short-lived
    `sleep(0.6)` bridge race the keeper's ~0.5s select loop, which flaked the suite under
    contention. run_keeper stays on the MAIN thread (it calls ``signal.signal``); a watcher
    thread reaps the bridge by the pid the sidecar publishes once "ready" lands.
    """
    import contextlib
    import os
    import signal as _signal
    import threading

    from clauster import pty_keeper

    states: list = []
    pid_box: list = []
    ready = threading.Event()

    def _capture(_sc, base):
        states.append(base.get("state"))
        if base.get("bridge_pid"):
            pid_box[:] = [base["bridge_pid"]]
        if base.get("state") == "ready":
            ready.set()

    monkeypatch.setattr(pty_keeper, "_write_sidecar", _capture)
    monkeypatch.setattr(pty_keeper, "_URL_TIMEOUT", 0.2)

    def _reap_when_ready() -> None:
        ready.wait(timeout=10)  # fires in ~0.5s in practice; bound the wait either way
        if pid_box:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid_box[0], _signal.SIGKILL)

    watcher = threading.Thread(target=_reap_when_ready, daemon=True)
    watcher.start()
    prev = _signal.getsignal(_signal.SIGHUP)
    try:
        pty_keeper.run_keeper(argv, tmp_path / "sc.json")
    finally:
        _signal.signal(_signal.SIGHUP, prev)  # keeper sets SIG_IGN; restore for other tests
    watcher.join(timeout=5)
    return states


@_POSIX_ONLY
def test_keeper_marks_ready_on_resume_without_url(tmp_path, monkeypatch) -> None:
    # A --continue resume that never prints a connect URL must still reach "ready"
    # (it reconnected) instead of being stuck "starting" -> a false ERROR upstream.
    argv = [sys.executable, "-c", "import time; time.sleep(30)", "--continue"]
    states = _states_until_keeper_ready(tmp_path, monkeypatch, argv)
    assert "ready" in states  # marked ready on the resume timeout, not stuck "starting"


@_POSIX_ONLY
def test_keeper_fresh_start_no_url_becomes_ready(tmp_path, monkeypatch) -> None:
    # A FRESH start (no --continue) that stays alive past the URL timeout without a URL
    # must reach "ready", not stay "starting". Newer claude builds connect without ever
    # printing the claude.ai/code/session_… line, so gating readiness on the URL would
    # leave a healthy bridge stuck -> upstream false-ERROR -> the "external session
    # active" misclassification. Mirrors the resume case above.
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    states = _states_until_keeper_ready(tmp_path, monkeypatch, argv)
    assert "ready" in states  # promoted on liveness once it survives the URL timeout


def test_keeper_read_loop_uses_poll_not_select() -> None:
    # Regression: the keeper read loop must use poll(), not select.select(), which raises
    # "filedescriptor out of range" once the PTY master fd >= FD_SETSIZE (1024) — crashing a
    # long-lived keeper (and flaking the -n0 full suite as fds accumulated).
    import inspect

    from clauster import pty_keeper

    src = inspect.getsource(pty_keeper.run_keeper)
    assert "select.select(" not in src, "keeper read loop uses select() (FD_SETSIZE-limited)"
    # Assert on poller.poll( specifically — a bare ".poll(" is already satisfied by the
    # run_keeper proc.poll() liveness calls, so it would not catch a regression to select().
    assert "poller.poll(" in src, "keeper read loop must wait on poller.poll(), not select()"


def test_signal_stop_twice_sends_two_signals(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr("clauster.runner.os.kill", lambda pid, sig: calls.append(pid))
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)

    SessionRunner._signal_stop(1234, twice=False)
    assert calls == [1234]
    calls.clear()
    SessionRunner._signal_stop(1234, twice=True)
    assert calls == [1234, 1234]  # the flag-form TUI needs the confirming second press


def test_signal_stop_swallows_oserror(monkeypatch, caplog) -> None:
    # runner.py 2379-2382: a stop signal to an already-exited/unsignalable pid must be a
    # no-op (logged at DEBUG), never raised out of stop(). Force os.kill to raise OSError
    # so the handler runs on every OS (Windows os.kill can't be exercised with a real pid).
    def boom(_pid: int, _sig: int) -> None:
        raise OSError("not signalable")

    monkeypatch.setattr("clauster.runner.os.kill", boom)
    with caplog.at_level("DEBUG", logger="clauster.runner"):
        SessionRunner._signal_stop(1234)  # must not raise
    assert any("was a no-op" in r.getMessage() for r in caplog.records)


# ----- integration: real keeper + fake claude flag form ---------------------


@_POSIX_ONLY
async def test_spawn_pty_reaches_running_then_stops(runner_config) -> None:
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.resume_mode == "pty"
        assert inst.status is InstanceStatus.RUNNING
        assert inst.url is not None and "/code/session_" in inst.url
        assert isinstance(inst.bridge_pid, int)
        assert isinstance(inst.keeper_pid, int)
        assert inst.bridge_pid != inst.keeper_pid  # bridge is the keeper's child
        # the keeper-tracked bridge passes the same liveness check as a subcommand bridge
        assert procutil.is_live_bridge(inst.bridge_pid, inst.bridge_proc_start) is True
        # …and the keeper is carried as a full start identity (#1178 / #1402), the same
        # PID-reuse defense: the snapshot must be the real values, or they prove nothing.
        # Compared against `proc_start_pair`, the one call the spawn itself makes — Linux
        # stamps the boot-relative half, and elsewhere there is no /proc to read it from and
        # the epoch stands alone, which on those platforms does not drift anyway.
        assert (inst.keeper_proc_start, inst.keeper_start_ticks) == procutil.proc_start_pair(
            inst.keeper_pid
        )
        assert (
            procutil.is_live_keeper(
                inst.keeper_pid,
                inst.keeper_proc_start,
                start_ticks=inst.keeper_start_ticks,
            )
            is True
        )
    finally:
        stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    # both the bridge and its keeper are gone after stop
    assert procutil.proc_create_time(inst.bridge_pid) is None
    assert procutil.proc_create_time(inst.keeper_pid) is None


# Names the keeper imports when it starts: two from the standard library and one dependency.
_SHADOWED_MODULES = ("json", "argparse", "psutil")


@_POSIX_ONLY
async def test_spawn_pty_keeper_never_imports_a_project_module(runner_config, tmp_path) -> None:
    # TASK-616: the keeper ran `python -m` with the project as its working directory, so
    # a project file named like a module it imports ran inside the keeper. Each planted
    # file records its import; none may run, while the bridge still runs in the project.
    project = runner_config[0].projects_root / "alpha"
    marker = tmp_path / "shadow-imported"
    for name in _SHADOWED_MODULES:
        (project / f"{name}.py").write_bytes(
            f"open({str(marker)!r}, 'a').write({name!r} + '\\n')\n".encode()
        )
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert not marker.exists(), marker.read_text(encoding="utf-8")
        assert inst.status is InstanceStatus.RUNNING
        sidecar = SessionRunner._sidecar_path_for(Path(inst.bridge_debug_log_path))
        keeper_cwd = procutil.proc_cwd(inst.keeper_pid)
        bridge_cwd = procutil.proc_cwd(inst.bridge_pid)
        assert keeper_cwd is not None and bridge_cwd is not None
        # The keeper runs in its own log directory, and only the bridge in the project.
        assert keeper_cwd.resolve() == sidecar.parent.resolve()
        assert bridge_cwd.resolve() == project.resolve()
    finally:
        await runner.stop(inst.instance_id)


def test_popen_keeper_makes_paths_absolute_before_it_moves_the_keeper(
    runner_config, monkeypatch, tmp_path
) -> None:
    # TASK-616: the keeper starts in the sidecar's directory, not in the project, so a
    # relative path must not resolve against a different directory in the keeper.
    captured: dict = {}
    real_popen = subprocess.Popen

    def _fake_popen(cmd, **kwargs):
        if "--sidecar" not in cmd:  # not the keeper: Windows runs icacls for the locks dir
            return real_popen(cmd, **kwargs)
        captured.update(kwargs, cmd=cmd)
        return types.SimpleNamespace(pid=4321)

    # The bridge env overlay probes nvm through bash; keep that off the stubbed Popen.
    monkeypatch.setattr(procutil, "cached_nvm_default_node_bin_dir", lambda: None)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.chdir(tmp_path)
    base = Path.cwd()  # what the relative paths resolve against (a resolved tmp_path)
    (base / "logs").mkdir()
    runner, _ = _pty_runner(runner_config)
    runner._launch._popen_keeper(
        Path("proj"),
        Path("logs") / "b.keeper.json",
        ["claude", "--remote-control"],
        Path("logs") / "b.screen.json",
        state_dir=Path("state"),
    )
    cmd = captured["cmd"]
    assert captured["cwd"] == str(base / "logs")

    def _value(flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    assert _value("--cwd") == str(base / "proj")
    assert _value("--sidecar") == str(base / "logs" / "b.keeper.json")
    assert _value("--screen-sidecar") == str(base / "logs" / "b.screen.json")
    assert _value("--state-dir") == str(base / "state")


@_POSIX_ONLY
async def test_spawn_pty_passes_an_absolute_debug_file(
    runner_config, monkeypatch, tmp_path
) -> None:
    # TASK-616: the bridge resolves `--debug-file` in the project and the keeper reads it back
    # from its own log directory, so a relative `state_dir` must not reach either as relative.
    config, claude_json = runner_config
    monkeypatch.chdir(tmp_path)
    runner = SessionRunner(
        ClausterConfig(
            projects_root=config.projects_root,
            state_dir=Path("rel-state"),
            claude={"binary": config.claude.binary, "launch_mode": "pty"},
        ),
        claude_json=claude_json,
    )
    seen: list[list[str]] = []

    def _capture(self, cwd, sidecar, bridge_argv, screen_sidecar=None, *, state_dir):
        seen.append(list(bridge_argv))
        raise OSError("launch stubbed out")

    monkeypatch.setattr(BridgeLaunch, "_popen_keeper", _capture)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR  # the stub refused the launch
    (argv,) = seen
    debug_file = Path(argv[argv.index("--debug-file") + 1])
    assert debug_file.is_absolute()
    assert debug_file.is_relative_to(Path.cwd() / "rel-state")


# A stand-in for the one-file bootloader a frozen keeper launch now is (TASK-503): it starts
# the real keeper as its only child and waits for it. Its cmdline carries the keeper's argv
# unchanged, exactly as the real bootloader's does, so it passes the keeper cmdline gate too.
# FAKE_BOOTLOADER_DELAY stands in for the unpack the real one does before Python starts.
_BOOTLOADER = (
    "import os, subprocess, sys, time;"
    "time.sleep(float(os.environ.get('FAKE_BOOTLOADER_DELAY', '0')));"
    "sys.exit(subprocess.call(sys.argv[1:]))"
)


def _launch_through_a_bootloader(monkeypatch) -> list:
    """Make every keeper launch a two-process one; return the launched ``Popen`` handles."""
    real_cmd = BridgeLaunch._keeper_launch_cmd
    real_popen = BridgeLaunch._popen_keeper
    launched: list = []

    def _cmd(*args, **kwargs):
        return [sys.executable, "-c", _BOOTLOADER, *real_cmd(*args, **kwargs)]

    def _popen(self, *args, **kwargs):
        proc = real_popen(self, *args, **kwargs)
        launched.append(proc)
        return proc

    monkeypatch.setattr(BridgeLaunch, "_keeper_launch_cmd", staticmethod(_cmd))
    monkeypatch.setattr(BridgeLaunch, "_popen_keeper", _popen)
    return launched


def _sidecar_of(inst) -> dict:
    sidecar = SessionRunner._sidecar_path_for(Path(inst.bridge_debug_log_path))
    return json.loads(sidecar.read_text(encoding="utf-8"))


@_POSIX_ONLY
async def test_spawn_pty_records_the_keeper_not_its_bootloader(runner_config, monkeypatch) -> None:
    # TASK-503: a frozen keeper is a bootloader plus the Python child that holds the PTY. The
    # row must name the child (the pid in the sidecar), with that child's own start pair.
    launched = _launch_through_a_bootloader(monkeypatch)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.RUNNING
        (launcher,) = launched
        assert inst.keeper_pid == _sidecar_of(inst)["keeper_pid"]
        assert inst.keeper_pid != launcher.pid
        assert psutil.Process(inst.keeper_pid).ppid() == launcher.pid
        assert (inst.keeper_proc_start, inst.keeper_start_ticks) == procutil.proc_start_pair(
            inst.keeper_pid
        )
        assert procutil.is_live_keeper(
            inst.keeper_pid, inst.keeper_proc_start, start_ticks=inst.keeper_start_ticks
        )
        assert runner._procs[inst.instance_id] is launcher  # still held, to be reaped
    finally:
        stopped = await runner.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert procutil.proc_create_time(inst.bridge_pid) is None
    assert procutil.proc_create_time(inst.keeper_pid) is None
    # stop() itself reaped the bootloader (no zombie left behind once the handle is dropped),
    # and never signalled it: it exited by itself after its keeper.
    assert inst.instance_id not in runner._procs
    assert launcher.returncode is not None
    assert launcher.returncode >= 0


@_POSIX_ONLY
async def test_startup_watch_adopts_a_keeper_that_starts_late(runner_config, monkeypatch) -> None:
    # A bootloader slow to unpack starts its keeper after the synchronous readiness wait, so
    # the row first carries the launch pid; the startup watch must adopt the keeper's own.
    monkeypatch.setenv("FAKE_BOOTLOADER_DELAY", "0.6")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.1)
    launched = _launch_through_a_bootloader(monkeypatch)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        (launcher,) = launched
        assert inst.status is InstanceStatus.STARTING
        assert inst.keeper_pid == launcher.pid  # nothing to adopt yet
        for _ in range(100):
            if inst.status is InstanceStatus.RUNNING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.RUNNING
        assert inst.keeper_pid == _sidecar_of(inst)["keeper_pid"] != launcher.pid
        assert (inst.keeper_proc_start, inst.keeper_start_ticks) == procutil.proc_start_pair(
            inst.keeper_pid
        )
    finally:
        await runner.stop(inst.instance_id)
    assert procutil.proc_create_time(inst.keeper_pid) is None


@_POSIX_ONLY
async def test_spawn_pty_surfaces_the_keeper_log_when_it_dies_before_its_sidecar(
    runner_config, monkeypatch
) -> None:
    # A bootloader that cannot unpack (a full temp dir) reports only to the keeper's own log
    # and exits before any sidecar exists: the card must say why, redacted.
    failing = (
        "import sys; sys.stderr.write('[PYI-1:ERROR] Could not create temporary directory! "
        "token sk-ant-api03-SECRETSECRETSECRET\\n'); sys.exit(255)"
    )
    monkeypatch.setattr(
        BridgeLaunch,
        "_keeper_launch_cmd",
        staticmethod(lambda *a, **k: [sys.executable, "-c", failing]),
    )
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.ERROR
    assert inst.error_detail is not None
    assert "Could not create temporary directory" in inst.error_detail
    assert "SECRETSECRETSECRET" not in inst.error_detail


@_POSIX_ONLY
async def test_startup_watch_surfaces_the_keeper_log_after_a_late_failure(
    runner_config, monkeypatch
) -> None:
    # The same unpack failure, but slower than the readiness wait: the spawn returns
    # STARTING, and the startup watch is what sees the exit. It must say why too.
    failing = (
        "import sys, time; time.sleep(0.6); "
        "sys.stderr.write('[PYI-1:ERROR] Could not create temporary directory! "
        "token sk-ant-api03-LATEFAILLATEFAILLATEFAIL\\n'); sys.exit(255)"
    )
    monkeypatch.setattr(
        BridgeLaunch,
        "_keeper_launch_cmd",
        staticmethod(lambda *a, **k: [sys.executable, "-c", failing]),
    )
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.1)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    assert inst.error_detail is None
    for _ in range(100):
        if inst.status is not InstanceStatus.STARTING:
            break
        await asyncio.sleep(0.1)
    assert inst.status is not InstanceStatus.STARTING
    assert inst.error_detail is not None
    assert "Could not create temporary directory" in inst.error_detail
    assert "LATEFAILLATEFAILLATEFAIL" not in inst.error_detail


def test_keeper_failure_detail_prefers_the_sidecar_error(tmp_path) -> None:
    from clauster.spawn_coordinator import SpawnCoordinator

    sidecar = tmp_path / "k.keeper.json"
    sidecar.with_suffix(".log").write_bytes(b"from the log\n")
    detail = SpawnCoordinator._keeper_failure_detail
    assert detail(sidecar, {"error": "openpty failed: boom"}) == "openpty failed: boom"
    assert detail(sidecar, {"state": "exited"}) is None  # a sidecar without an error
    assert detail(sidecar, {}) == "from the log"  # no sidecar at all: the keeper's own log


@_POSIX_ONLY
async def test_startup_watch_keeps_a_late_sidecar_error_while_the_launch_lingers(
    runner_config, monkeypatch
) -> None:
    # A keeper writes an error sidecar after the readiness wait while its launch is still
    # alive (a frozen bootloader deleting its unpack dir): the watch marks ERROR and must
    # keep the reason, because it never looks at the row again.
    def _cmd(sidecar, *a, **k):
        code = (
            "import json, sys, time; time.sleep(0.6); "
            f"open({str(sidecar)!r}, 'w').write(json.dumps("
            "{'state': 'error', 'error': 'openpty failed: boom'})); "
            "time.sleep(1.5); sys.exit(1)"
        )
        return [sys.executable, "-c", code]

    monkeypatch.setattr(BridgeLaunch, "_keeper_launch_cmd", staticmethod(_cmd))
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.1)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        for _ in range(100):
            if inst.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "openpty failed: boom"
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_startup_watch_reads_an_exited_keepers_error_as_error(runner_config, monkeypatch):
    # A keeper that recorded why it failed and then exited before the next watch tick (the
    # login screen, TASK-533) is a failed start: ERROR with its reason, not CRASHED.
    def _cmd(sidecar, *a, **k):
        code = (
            "import json, time; time.sleep(0.6); "
            f"open({str(sidecar)!r}, 'w').write(json.dumps("
            "{'state': 'exited', 'error': 'claude is not logged in on this host'}))"
        )
        return [sys.executable, "-c", code]

    monkeypatch.setattr(BridgeLaunch, "_keeper_launch_cmd", staticmethod(_cmd))
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.1)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        for _ in range(100):
            if inst.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "claude is not logged in on this host"
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_rediscover_and_stop_a_two_process_keeper_after_a_restart(
    runner_config, monkeypatch
) -> None:
    # The restart half of TASK-503: a new runner (no Popen, so no launch pid) finds the keeper
    # by its sidecar, which names the child the first runner already recorded, and its stop
    # winds the keeper and its bridge down.
    launched = _launch_through_a_bootloader(monkeypatch)
    first, _ = _pty_runner(runner_config)
    inst = await first.spawn("alpha")
    second, _ = _pty_runner(runner_config)
    try:
        assert inst.status is InstanceStatus.RUNNING
        await second.rediscover()
        found = second.get_instance_for_project("alpha")
        assert found is not None
        assert found.status is InstanceStatus.RUNNING
        assert found.keeper_pid == inst.keeper_pid != launched[0].pid
        assert found.bridge_pid == inst.bridge_pid
    finally:
        stopped = await second.stop(inst.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    assert procutil.proc_create_time(inst.bridge_pid) is None
    assert procutil.proc_create_time(inst.keeper_pid) is None
    # In a real restart init reaps the reparented bootloader; here this test process is still
    # its parent. It exited by itself (never signalled) once its keeper was gone.
    launched[0].wait(timeout=10)
    assert launched[0].returncode >= 0


@_POSIX_ONLY
async def test_poll_once_reaps_the_bootloader_after_its_keeper_exits(
    runner_config, monkeypatch
) -> None:
    # The bootloader, not the keeper, is this process's child: when the bridge exits by itself
    # the keeper and then the bootloader follow, and the poll loop must reap the bootloader
    # through its Popen or it lingers as a zombie under the server.
    launched = _launch_through_a_bootloader(monkeypatch)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        (launcher,) = launched
        SessionRunner._signal_stop(inst.bridge_pid, twice=True)
        for _ in range(100):
            if psutil.Process(launcher.pid).status() == psutil.STATUS_ZOMBIE:
                break
            await asyncio.sleep(0.1)
        # Exited but unreaped: only a waitpid on it ends the zombie.
        assert psutil.Process(launcher.pid).status() == psutil.STATUS_ZOMBIE
        assert launcher.returncode is None
        await runner.poll_once()
        assert launcher.returncode is not None
        polled: list = []
        launcher.poll = lambda: polled.append(1)  # an already-reaped launch is not re-polled
        await runner.poll_once()
        assert polled == []
    finally:
        await runner.stop(inst.instance_id)


class _Launch:
    def __init__(self, pid: int, *, exited: bool = False) -> None:
        self.pid = pid
        self._exited = exited
        self.returncode = 0 if exited else None
        self.waited: list = []

    def poll(self):
        return 0 if self._exited else None

    def wait(self, timeout=None):
        self.waited.append(timeout)
        raise subprocess.TimeoutExpired("bootloader", timeout)


async def test_release_launch_waits_only_for_a_live_bootloader(runner_config) -> None:
    runner, _ = _pty_runner(runner_config)
    cases = [
        (_Launch(500), 501, [2.0]),  # a frozen keeper's live bootloader: waited for, bounded
        (_Launch(500), 500, []),  # the launch IS the keeper (source install): nothing to wait
        (_Launch(500), None, []),  # no keeper (a standard bridge)
        (_Launch(500, exited=True), 501, []),  # already reaped
    ]
    for launch, keeper_pid, waited in cases:
        runner._procs["iid"] = launch
        await runner._release_launch("iid", keeper_pid)  # a TimeoutExpired is absorbed
        assert "iid" not in runner._procs
        assert launch.waited == waited
    await runner._release_launch("iid", 501)  # no handle at all


def test_keeper_log_tail(tmp_path) -> None:
    from clauster.spawn_coordinator import SpawnCoordinator

    sidecar = tmp_path / "k.keeper.json"
    assert SpawnCoordinator._keeper_log_tail(sidecar) is None  # no log
    log = sidecar.with_suffix(".log")
    log.write_bytes(b"  \n")
    assert SpawnCoordinator._keeper_log_tail(sidecar) is None  # empty
    log.write_bytes(b"x" * 20000 + b"\nlast line \xff\n")
    tail = SpawnCoordinator._keeper_log_tail(sidecar)
    # The 8 KiB window starts inside the x-run: that partial line is dropped, whole lines kept.
    assert tail == "last line �"
    log.write_bytes(b"first\nsecond\n")
    assert SpawnCoordinator._keeper_log_tail(sidecar) == "first\nsecond"  # small: kept whole


def test_keeper_identity_from_sidecar_keeps_the_launch_pid_without_a_distinct_child(
    runner_config, monkeypatch
) -> None:
    runner, _ = _pty_runner(runner_config)
    spawner = runner._spawner
    calls: list = []
    monkeypatch.setattr(
        "clauster.procutil.is_keeper_child_of", lambda pid, ppid: calls.append(pid) or True
    )
    # No sidecar pid yet, a malformed one, or the launch's own (a source install): no change,
    # and the gate is not even asked.
    for info in ({}, {"keeper_pid": True}, {"keeper_pid": "7"}, {"keeper_pid": 500}):
        assert spawner._keeper_identity_from_sidecar(info, 500) is True
    assert calls == []


def test_keeper_identity_from_sidecar_refuses_a_pid_that_is_not_the_launchs_child(
    runner_config, monkeypatch
) -> None:
    # The sidecar is a file on disk and the adopted pid reaches a tree kill: a pid that is not
    # the bootloader's own keeper child is refused.
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.procutil.is_keeper_child_of", lambda pid, ppid: False)
    assert runner._spawner._keeper_identity_from_sidecar({"keeper_pid": 501}, 500) is False


def test_keeper_identity_from_sidecar_fences_the_start_pair(runner_config, monkeypatch) -> None:
    # A keeper that exits, and a pid recycled, between the gate and the pair read would give
    # a pair describing another process; the second gate check refuses it.
    runner, _ = _pty_runner(runner_config)
    answers = iter([True, False])
    monkeypatch.setattr("clauster.procutil.is_keeper_child_of", lambda pid, ppid: next(answers))
    monkeypatch.setattr("clauster.procutil.proc_start_pair", lambda pid: (1.0, 2))
    assert runner._spawner._keeper_identity_from_sidecar({"keeper_pid": 501}, 500) is False

    monkeypatch.setattr("clauster.procutil.is_keeper_child_of", lambda pid, ppid: True)
    assert runner._spawner._keeper_identity_from_sidecar({"keeper_pid": 501}, 500) == (501, 1.0, 2)


async def test_adopt_keeper_identity_refuses_once_and_keeps_the_launch_pid(
    runner_config, monkeypatch, caplog
) -> None:
    from clauster.models import RemoteControlInstance

    monkeypatch.setattr("clauster.spawn_coordinator._ADOPT_KEEPER_CHILD", True)
    runner, _ = _pty_runner(runner_config)
    spawner = runner._spawner
    asked: list = []
    monkeypatch.setattr(
        type(spawner),
        "_keeper_identity_from_sidecar",
        staticmethod(lambda info, pid: asked.append(pid) or False),
    )
    inst = RemoteControlInstance(project="alpha", label="alpha", keeper_pid=500)
    launch = _Launch(500)
    with caplog.at_level("WARNING", logger="clauster.spawn_coordinator"):
        for _ in range(3):  # three startup-watch ticks
            await spawner._adopt_keeper_identity(inst, {"keeper_pid": 501}, launch)
    assert inst.keeper_pid == 500
    assert asked == [500]  # asked once, not on every tick
    assert sum("not the keeper child" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(
    ("adopt", "launch"),
    [(False, _Launch(500)), (True, _Launch(500, exited=True))],
    ids=["windows-one-process", "launch-already-reaped"],
)
async def test_adopt_keeper_identity_is_not_asked(runner_config, monkeypatch, adopt, launch):
    # Windows keeps the one-process keeper; and a reaped launch has no live keeper child (and
    # its pid could be reused), so the gate is never asked.
    from clauster.models import RemoteControlInstance

    monkeypatch.setattr("clauster.spawn_coordinator._ADOPT_KEEPER_CHILD", adopt)
    runner, _ = _pty_runner(runner_config)
    spawner = runner._spawner
    asked: list = []
    monkeypatch.setattr(
        type(spawner),
        "_keeper_identity_from_sidecar",
        staticmethod(lambda info, pid: asked.append(pid) or (501, 1.0, 2)),
    )
    inst = RemoteControlInstance(project="alpha", label="alpha", keeper_pid=500)
    await spawner._adopt_keeper_identity(inst, {"keeper_pid": 501}, launch)
    assert inst.keeper_pid == 500
    assert asked == []


async def test_adopt_keeper_identity_only_replaces_this_launchs_row(
    runner_config, monkeypatch
) -> None:
    from clauster.models import RemoteControlInstance

    monkeypatch.setattr("clauster.spawn_coordinator._ADOPT_KEEPER_CHILD", True)
    runner, _ = _pty_runner(runner_config)
    spawner = runner._spawner
    monkeypatch.setattr(
        type(spawner),
        "_keeper_identity_from_sidecar",
        staticmethod(lambda info, pid: (501, 1.0, 2)),
    )
    inst = RemoteControlInstance(
        project="alpha", label="alpha", keeper_pid=500, keeper_proc_start=9.0
    )
    inst.keeper_start_ticks = 8
    await spawner._adopt_keeper_identity(inst, {"keeper_pid": 501}, _Launch(500))
    assert (inst.keeper_pid, inst.keeper_proc_start, inst.keeper_start_ticks) == (501, 1.0, 2)

    # Already adopted (the row no longer names this launch): left alone, trio intact.
    await spawner._adopt_keeper_identity(inst, {"keeper_pid": 777}, _Launch(500))
    assert (inst.keeper_pid, inst.keeper_proc_start, inst.keeper_start_ticks) == (501, 1.0, 2)

    # The row moved to another launch while the gate ran in its thread: not overwritten.
    moved = RemoteControlInstance(project="alpha", label="alpha", keeper_pid=500)

    def _gate_then_move(info, pid):
        moved.keeper_pid = 600
        return (501, 1.0, 2)

    monkeypatch.setattr(
        type(spawner), "_keeper_identity_from_sidecar", staticmethod(_gate_then_move)
    )
    await spawner._adopt_keeper_identity(moved, {"keeper_pid": 501}, _Launch(500))
    assert moved.keeper_pid == 600


@_POSIX_ONLY
async def test_spawn_pty_no_url_does_not_falsely_run(runner_config, monkeypatch) -> None:
    """A flag-form bridge that never prints a URL must not be reported RUNNING."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    # The behaviour under test (never-RUNNING without a URL) is independent of the
    # ready-wait DURATION, so cap it instead of polling the real 15s _READY_TIMEOUT —
    # this is the single slowest test in the suite (~15s) and the floor under the
    # parallel run. _await_ready reads these module globals at call time.
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.5)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_POLL_INTERVAL", 0.05)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is not InstanceStatus.RUNNING  # STARTING (watch will ERROR it)
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_spawn_pty_not_logged_in_is_an_error_naming_the_login(runner_config, monkeypatch):
    """TASK-533: a flag-form bridge at claude's first-run login screen is an ERROR row.

    It used to go STARTING then RUNNING at the keeper's URL timeout, and the card read
    "Running · Preparing connect link…" while claude waited at a screen nobody can answer.
    """
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_not_logged_in")
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.ERROR
        assert inst.url is None
        assert "not logged in" in (inst.error_detail or "")
        # The keeper stops the bridge rather than leave it at the screen, after the delay
        # that lets the runner read the error while the bridge is still alive.
        for _ in range(300):
            if procutil.proc_create_time(inst.bridge_pid) is None:
                break
            await asyncio.sleep(0.05)
        assert procutil.proc_create_time(inst.bridge_pid) is None
        assert inst.status is InstanceStatus.ERROR
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_spawn_pty_at_the_settings_error_screen_is_an_error_naming_it(
    runner_config, monkeypatch
):
    """TASK-554: a flag-form bridge at claude's Settings Error screen is an ERROR row.

    It used to go STARTING then RUNNING at the keeper's URL timeout with no link, while
    claude waited at a screen nobody can answer. The card names the screen and the value.
    """
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_settings_error")
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.ERROR
        assert inst.url is None
        detail = inst.error_detail or ""
        assert "Settings Error screen" in detail
        assert "/srv/projects/alpha/.claude/settings.json" in detail
        assert "permissions.defaultMode: Invalid value." in detail
        for _ in range(300):
            if procutil.proc_create_time(inst.bridge_pid) is None:
                break
            await asyncio.sleep(0.05)
        assert procutil.proc_create_time(inst.bridge_pid) is None  # stopped, not left there
        assert inst.status is InstanceStatus.ERROR
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_late_settings_error_screen_is_an_error_not_a_crash(runner_config, monkeypatch):
    """TASK-554: the screen drawn after the readiness wait ends ERROR through the watch."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_settings_error")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "1.0")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_POLL_INTERVAL", 0.05)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING  # past the readiness wait
        for _ in range(200):
            await runner.poll_once()
            if inst.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.ERROR
        assert "Settings Error screen" in (inst.error_detail or "")
        assert runner._registry._crash_counts.get("alpha", 0) == 0
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_late_login_screen_is_an_error_not_a_crash(runner_config, monkeypatch):
    """TASK-533: the login screen drawn after the readiness wait still ends ERROR.

    The startup watch owns the row then, so the poll loop leaves it alone (TASK-545). The
    keeper also keeps the bridge up while the watch reads the error, so the poll loop never
    sees a dead STARTING bridge to call CRASHED.
    """
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_not_logged_in")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "1.0")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_POLL_INTERVAL", 0.05)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING  # past the readiness wait
        for _ in range(200):  # the poll loop's cadence, compressed
            await runner.poll_once()
            if inst.status is not InstanceStatus.STARTING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.ERROR
        assert "not logged in" in (inst.error_detail or "")
        assert runner._registry._crash_counts.get("alpha", 0) == 0
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_startup_watch_never_shows_error_without_its_detail(runner_config, monkeypatch):
    """TASK-542: no reader sees the ERROR row before its reason is on it.

    The watch used to set ERROR, then wait on a thread for the detail, so a reader in that
    wait saw ERROR with no reason (a macOS CI flake in the test above). A slow detail read
    makes the old window wide on any host.
    """
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_not_logged_in")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW", "1.0")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_POLL_INTERVAL", 0.05)
    _slow_keeper_failure_detail(monkeypatch)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _watch_until_resolved(inst)
        assert inst.status is InstanceStatus.ERROR
        assert "not logged in" in (inst.error_detail or "")
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_startup_watch_sets_a_dead_keepers_reason_with_its_status(
    runner_config, monkeypatch
) -> None:
    """TASK-542: the same order on the watch's dead-keeper branch.

    The keeper writes its sidecar error and exits after the readiness wait, so the watch
    finds it dead with a reason, and the row must never read ERROR without that reason. The
    sidecar has an ``error`` but no ``state``: the live branch reads that as STARTING while the
    keeper lives, so normally the dead-keeper branch ends the row. A keeper that exits during
    a live-branch tick ends it through the live branch instead, still with its reason.
    """
    keeper = (
        "import json, sys, time; time.sleep(0.6); "
        "open(sys.argv[1], 'w').write(json.dumps({'error': 'keeper said no'}))"
    )
    monkeypatch.setattr(
        BridgeLaunch,
        "_keeper_launch_cmd",
        staticmethod(lambda sidecar, *a, **k: [sys.executable, "-c", keeper, str(sidecar)]),
    )
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.1)
    _slow_keeper_failure_detail(monkeypatch)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _watch_until_resolved(inst)
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "keeper said no"
    finally:
        await runner.stop(inst.instance_id)


def _late_keeper(monkeypatch, sidecar_json: str) -> list[Path]:
    """Launch a keeper that writes ``sidecar_json`` after the readiness wait, then exits.

    The keeper waits for a ``.go`` file next to its sidecar, which
    :func:`_poll_after_keeper_exit` creates once the spawn returned. A fixed sleep raced the
    readiness wait on a slow runner (macOS CI), and the spawn then read the error itself.
    The returned list receives the sidecar path when the keeper launches.
    """
    keeper = (
        "import os, sys, time\n"
        "go = sys.argv[1] + '.go'\n"
        "end = time.monotonic() + 30\n"
        "while not os.path.exists(go) and time.monotonic() < end:\n"
        "    time.sleep(0.01)\n"
        f"open(sys.argv[1], 'w').write({sidecar_json!r})\n"
    )
    sidecars: list[Path] = []

    def launch(sidecar, *a, **k):
        sidecars.append(Path(sidecar))
        return [sys.executable, "-c", keeper, str(sidecar)]

    monkeypatch.setattr(BridgeLaunch, "_keeper_launch_cmd", staticmethod(launch))
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.1)
    # Wide enough that the poll below runs after the keeper exits and before the first tick,
    # also on a slow CI runner (macOS).
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 3.0)
    return sidecars


def _lifecycle_events(runner, monkeypatch) -> list[str]:
    """Record every lifecycle event the runner emits, in order."""
    seen: list[str] = []
    real = runner._record._emit_lifecycle

    def spy(event, instance):
        seen.append(event)
        return real(event, instance)

    monkeypatch.setattr(runner._record, "_emit_lifecycle", spy)
    return seen


async def _poll_after_keeper_exit(runner, inst, sidecars: list[Path]) -> subprocess.Popen:
    """Let the keeper write and exit, give the row its dead bridge pid, and poll once."""
    proc = runner._registry._procs[inst.instance_id]
    inst.bridge_pid = proc.pid  # the keeper here is also the bridge, and dies with it
    (sidecar,) = sidecars
    Path(f"{sidecar}.go").touch()  # the spawn returned: the keeper may write now
    await asyncio.to_thread(proc.wait, 10)
    await runner.poll_once()  # between the keeper's exit and the watch's first tick
    return proc


@_POSIX_ONLY
async def test_poll_between_keeper_error_and_watch_tick_is_not_a_crash(
    runner_config, monkeypatch
) -> None:
    """TASK-545: a keeper error read by the poll loop first is still ERROR, not a crash.

    The keeper writes its sidecar error and exits after the readiness wait. A poll that ran
    before the next watch tick used to read the dead STARTING row as CRASHED, count it, and
    announce it, and the watch then found the row resolved and left it so.
    """
    sidecars = _late_keeper(monkeypatch, '{"error": "keeper said no"}')
    runner, _ = _pty_runner(runner_config)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _poll_after_keeper_exit(runner, inst, sidecars)
        assert inst.status is InstanceStatus.STARTING, "the poll loop decided a watched start"
        await runner._startup_watches[inst.instance_id]
        assert inst.status is InstanceStatus.ERROR
        assert inst.error_detail == "keeper said no"
        assert runner._registry._crash_counts.get("alpha", 0) == 0
        assert "crash" not in events
        assert inst.task_limit_note is None
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
@pytest.mark.parametrize("grace", [30, 0], ids=["before-deadline", "on-deadline-tick"])
async def test_pty_keeper_death_between_the_watchs_reads_is_the_next_ticks(
    runner_config, monkeypatch, grace
) -> None:
    """TASK-545: a keeper that dies after the watch read it alive is the next tick's death.

    The watch reads the keeper alive, then reads its sidecar. A death in that gap used to end
    the row ERROR on a second liveness read, and on the grace deadline's tick as "alive but
    never registered" with Clauster's generic reason. The next tick now counts the crash once.
    """
    sidecars = _late_keeper(monkeypatch, '{"state": "exited", "bridge_exit": 1}')
    runner, _ = _pty_runner(runner_config)
    runner._config.claude.startup_grace_seconds = grace
    events = _lifecycle_events(runner, monkeypatch)
    real_adopt = runner._spawner._adopt_keeper_identity

    async def adopt_then_die(instance, info, proc):
        # Only the watch's call: the spawn's own call comes before the watch exists.
        watching = instance.instance_id in runner._registry._startup_watches
        if watching and proc.poll() is None:
            (sidecar,) = sidecars
            Path(f"{sidecar}.go").touch()
            await asyncio.to_thread(proc.wait, 10)  # dead before the sidecar is applied
        return await real_adopt(instance, info, proc)

    monkeypatch.setattr(runner._spawner, "_adopt_keeper_identity", adopt_then_die)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    await runner.poll_once()  # this runner is the one that announces crashes
    assert runner._poll_loop.reports_crashes
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        watch = runner._startup_watches.get(inst.instance_id)
        if watch is not None:
            await watch
        assert inst.status is InstanceStatus.CRASHED
        assert runner._registry._crash_counts["alpha"] == 1
        assert events.count("crash") == 1
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_pty_startup_crash_with_a_poll_in_the_gap_is_counted_once(
    runner_config, monkeypatch
) -> None:
    """TASK-545: a real startup crash (no sidecar error) is counted and announced once.

    The watch owns it now, so it also records the task-limit reason the poll loop would.
    """
    sidecars = _late_keeper(monkeypatch, '{"state": "exited", "bridge_exit": 1}')
    monkeypatch.setattr(
        "clauster.poll_loop.task_limits.crash_note", lambda base: f"limit hit by {base.pid}"
    )
    runner, _ = _pty_runner(runner_config)
    events = _lifecycle_events(runner, monkeypatch)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        pid = runner._registry._procs[inst.instance_id].pid
        runner._poll_loop._task_counts[inst.instance_id] = task_limits.TaskEventCount(
            pid=pid, cgroup=Path("/nonexistent"), own=0, parent=None
        )
        await _poll_after_keeper_exit(runner, inst, sidecars)
        assert inst.status is InstanceStatus.STARTING, "the poll loop decided a watched start"
        await runner._startup_watches[inst.instance_id]
        assert inst.status is InstanceStatus.CRASHED
        assert runner._registry._crash_counts["alpha"] == 1
        assert events.count("crash") == 1
        assert inst.task_limit_note == f"limit hit by {pid}"
        await runner.poll_once()
        assert runner._registry._crash_counts["alpha"] == 1
        assert events.count("crash") == 1
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_pty_grace_deadline_gives_a_reason(runner_config, monkeypatch) -> None:
    """TASK-544: a pty row at the grace deadline shows a reason, with its status.

    The deadline read the standard launch's stderr file, which a pty launch never writes, so
    the row kept no reason for good. The keeper's sidecar is present here.
    """
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_no_url")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    monkeypatch.setattr("clauster.spawn_coordinator._READY_POLL_INTERVAL", 0.05)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.05)
    runner, _ = _pty_runner(runner_config)
    runner._config.claude.startup_grace_seconds = 0.5
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING
        await _watch_until_resolved(inst)
        assert inst.status is InstanceStatus.ERROR
        assert "did not register" in (inst.error_detail or "")
        assert "0.5 seconds" in (inst.error_detail or "")
    finally:
        await runner.stop(inst.instance_id)


def _git(*args: str) -> None:
    subprocess.run(
        [shutil.which("git") or "git", *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
    )


_NEEDS_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@_NEEDS_GIT
def test_repo_has_no_commit_only_for_an_unborn_head(tmp_path) -> None:
    """TASK-555: only a repository before its first commit counts as having no commit."""
    empty, full = tmp_path / "empty", tmp_path / "full"
    _git("init", "-q", str(empty))
    _git("init", "-q", str(full))
    _git(
        "-C", str(full), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
        "commit", "-q", "--allow-empty", "-m", "first",
    )  # fmt: skip
    assert spawn_coordinator._repo_has_no_commit(empty) is True
    assert spawn_coordinator._repo_has_no_commit(full) is False
    # Not known is not "no commit": the spawn goes on and claude answers for itself.
    assert spawn_coordinator._repo_has_no_commit(tmp_path / "missing") is False


def test_repo_has_no_commit_is_false_without_git(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("clauster.spawn_coordinator.shutil.which", lambda name: None)
    assert spawn_coordinator._repo_has_no_commit(tmp_path) is False


def test_repo_has_no_commit_is_false_when_git_cannot_run(tmp_path, monkeypatch) -> None:
    def _fail(*a, **k):
        raise subprocess.TimeoutExpired("git", 10)

    monkeypatch.setattr("clauster.spawn_coordinator.subprocess.run", _fail)
    assert spawn_coordinator._repo_has_no_commit(tmp_path) is False


@_POSIX_ONLY
@_NEEDS_GIT
async def test_worktree_pty_in_a_repo_with_no_commit_names_the_missing_commit(
    runner_config, monkeypatch
) -> None:
    """TASK-555: the card names the missing commit, and no keeper is launched.

    claude's flag form exits at once with "Failed to resolve base branch" and prints that only
    on its terminal, so the row used to end ERROR with no reason.
    """
    config, _ = runner_config
    alpha = config.projects_root / "alpha"
    shutil.rmtree(alpha / ".git")
    _git("init", "-q", str(alpha))
    launched: list[object] = []
    monkeypatch.setattr(
        BridgeLaunch, "_popen_keeper", lambda *a, **k: launched.append(a) or pytest.fail()
    )
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha", spawn_mode="worktree")
    assert inst.status is InstanceStatus.ERROR
    assert "no commit" in (inst.error_detail or "")
    assert launched == []
    assert inst.instance_id not in runner._registry._procs


@_POSIX_ONLY
@_NEEDS_GIT
async def test_same_dir_pty_in_a_repo_with_no_commit_still_starts(runner_config) -> None:
    """TASK-555: only worktree mode needs a commit, so a same-dir session starts as before."""
    config, _ = runner_config
    alpha = config.projects_root / "alpha"
    shutil.rmtree(alpha / ".git")
    _git("init", "-q", str(alpha))
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha", spawn_mode="same-dir")
    try:
        assert inst.status is InstanceStatus.RUNNING
        assert inst.error_detail is None
    finally:
        await runner.stop(inst.instance_id)


@pytest.mark.parametrize(
    ("info", "expected"), [({"error": "boom"}, "boom"), ({"state": "exited"}, None)]
)
async def test_failure_detail_soon_does_not_suspend_on_a_sidecar(
    runner_config, tmp_path, info, expected
):
    """TASK-542: a reason from a read sidecar is fetched with no await.

    While the reason is fetched the row is still STARTING. Any suspension there would let the
    poll loop read a dead bridge on that row as a crash (counted and announced) before the
    watch sets ERROR. The coroutine must finish on its first step.
    """
    runner, _ = _pty_runner(runner_config)
    coro = runner._spawner._failure_detail_soon(tmp_path / "k.keeper.json", info)
    with pytest.raises(StopIteration) as done:
        coro.send(None)
    assert done.value.value == expected


def _slow_keeper_failure_detail(monkeypatch) -> None:
    """Make the detail read slow, so a reader in an await after the status change sees it."""
    real_detail = SpawnCoordinator._keeper_failure_detail

    def slow_detail(cls, sidecar, info):
        time.sleep(0.5)
        return real_detail(sidecar, info)

    monkeypatch.setattr(SpawnCoordinator, "_keeper_failure_detail", classmethod(slow_detail))


async def _watch_until_resolved(inst) -> None:
    """Sample the row until it leaves STARTING; fail if it ever reads ERROR with no reason."""
    for _ in range(500):
        if inst.status is InstanceStatus.ERROR:
            assert inst.error_detail is not None, "ERROR row seen without its reason"
        if inst.status is not InstanceStatus.STARTING:
            return
        await asyncio.sleep(0.02)
    pytest.fail("the row never left STARTING")


@_POSIX_ONLY
async def test_spawn_pty_promoted_by_startup_watch(runner_config, monkeypatch) -> None:
    """A pty bridge slow to print its URL is promoted to RUNNING by the startup-watch."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pty_slow")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.3)
    monkeypatch.setattr("clauster.spawn_coordinator._STARTUP_WATCH_INTERVAL", 0.25)
    runner, _ = _pty_runner(runner_config)
    inst = await runner.spawn("alpha")
    try:
        assert inst.status is InstanceStatus.STARTING  # too slow for the synchronous wait
        for _ in range(50):  # the background watch reads the sidecar and promotes it
            if inst.status is InstanceStatus.RUNNING:
                break
            await asyncio.sleep(0.1)
        assert inst.status is InstanceStatus.RUNNING
        assert inst.url is not None and "/code/session_" in inst.url
    finally:
        await runner.stop(inst.instance_id)


@_POSIX_ONLY
async def test_resume_pty_while_standard_live_returns_pty_not_standard(runner_config) -> None:
    """Resuming a STOPPED pty session must revive the pty — never a live standard bridge.

    #777 allows a standard bridge and pty sessions to coexist in one project. The mode
    resolution + pty idempotency must key on the SPECIFIC instance being resumed, not a
    mode-agnostic "first live instance for the project" scan — otherwise a resume of the
    stopped pty silently hands back the running standard bridge (Greptile P1).
    """
    runner, _ = _pty_runner(runner_config)  # config default = pty
    # A live standard bridge for the project (explicit picker overrides the pty default).
    standard = await runner.spawn("alpha", resume_mode="standard")
    assert standard.resume_mode == "standard" and standard.status is InstanceStatus.RUNNING
    # A pty session for the SAME project, then stop it -> a resumable STOPPED pty card.
    pty = await runner.spawn("alpha", resume_mode="pty")
    assert pty.resume_mode == "pty" and pty.instance_id != standard.instance_id
    stopped = await runner.stop(pty.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    # The standard bridge is still live at this point (independent axis).
    assert runner.get_instance(standard.instance_id).status is InstanceStatus.RUNNING
    try:
        resumed = await runner.resume(pty.instance_id)  # resume the STOPPED pty
        # The invariant: the resume comes back as a PTY bridge, and is NOT the live
        # standard bridge handed back. (The pre-fix bug returned `standard` verbatim.)
        assert resumed.resume_mode == "pty"
        assert resumed is not standard
        assert resumed.instance_id != standard.instance_id
        assert resumed.status is InstanceStatus.RUNNING
        # The live standard bridge is untouched by the pty resume.
        assert runner.get_instance(standard.instance_id).status is InstanceStatus.RUNNING
    finally:
        await runner.stop(resumed.instance_id)
        await runner.stop(standard.instance_id)


@_POSIX_ONLY
async def test_resume_standard_only_still_returns_standard(runner_config) -> None:
    """Mirror of the P1 case: resume while only a standard bridge exists resolves standard.

    Guards against an over-correction — the mode-aware fix must not misfire the other way
    (e.g. treat a standard resume as pty) when no pty session exists for the project.
    """
    runner, _ = _pty_runner(runner_config)
    standard = await runner.spawn("alpha", resume_mode="standard")
    stopped = await runner.stop(standard.instance_id)
    assert stopped.status is InstanceStatus.STOPPED
    try:
        resumed = await runner.resume(standard.instance_id)
        assert resumed.resume_mode == "standard"
        assert resumed.status is InstanceStatus.RUNNING
    finally:
        await runner.stop(resumed.instance_id)


@_POSIX_ONLY
async def test_resume_already_live_pty_is_idempotent(runner_config) -> None:
    """Resuming an already-RUNNING pty returns that same instance (no second bridge).

    Exercises the pty idempotency branch keyed on resume_target: a resume of a live
    session must hand back the exact instance, not spawn a duplicate keeper.
    """
    runner, _ = _pty_runner(runner_config)
    pty = await runner.spawn("alpha", resume_mode="pty")
    assert pty.status is InstanceStatus.RUNNING
    try:
        again = await runner.resume(pty.instance_id)  # still live -> idempotent return
        assert again is pty
        assert again.instance_id == pty.instance_id
        assert runner.running_count() == 1  # no duplicate bridge
    finally:
        await runner.stop(pty.instance_id)


@_POSIX_ONLY
async def test_spawn_pty_with_worktree_skips_collision_warning(runner_config, caplog) -> None:
    """A pty spawn WITH a worktree isolates each session, so no no-worktree warning fires."""
    import logging

    runner, _ = _pty_runner(runner_config)  # "alpha" is a git repo -> worktree allowed
    with caplog.at_level(logging.WARNING, logger="clauster.runner"):
        inst = await runner.spawn("alpha", resume_mode="pty", spawn_mode="worktree")
    try:
        assert inst.spawn_mode == "worktree" and inst.resume_mode == "pty"
        assert not any("without a worktree" in r.message for r in caplog.records)
    finally:
        await runner.stop(inst.instance_id)


async def test_stop_cleans_keeper_when_bridge_pid_absent(runner_config, monkeypatch) -> None:
    """Stopping a pty bridge whose bridge pid is already gone still reaps the keeper."""
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    inst = RemoteControlInstance(
        project="alpha",
        label="alpha",
        resume_mode="pty",
        keeper_pid=4242,
        keeper_proc_start=123.5,
        keeper_start_ticks=4200,
        bridge_pid=None,
        status=InstanceStatus.RUNNING,
    )
    runner._instances[inst.instance_id] = inst
    forwarded: list[tuple[int, float | None, int | None]] = []
    monkeypatch.setattr(
        runner,
        "_cleanup_keeper",
        lambda pid, *, keeper_proc_start, keeper_start_ticks: forwarded.append(
            (pid, keeper_proc_start, keeper_start_ticks)
        ),
    )

    stopped = await runner.stop(inst.instance_id)
    # stop() must forward the RECORDED keeper pair, not just the pid (#1303 review): an edit
    # that dropped either kwarg would silently bypass the recycled-pid gate; assert it does not.
    assert forwarded == [(4242, 123.5, 4200)]
    assert stopped.status is InstanceStatus.STOPPED


def _live_pty_instance(log_path: Path | None, *, resume_mode: str = "pty"):
    """Return a RUNNING bridge row with a live bridge pid and no keeper pid."""
    from clauster.models import RemoteControlInstance

    return RemoteControlInstance(
        project="alpha",
        label="alpha",
        resume_mode=resume_mode,
        bridge_pid=4343,
        bridge_proc_start=100.0,
        bridge_debug_log_path=log_path,
        status=InstanceStatus.RUNNING,
    )


def _stub_stop_waits(
    runner, monkeypatch, seen: list, *, consume: bool = False, forced: bool = False
) -> None:
    """Make ``stop`` see a live bridge, and record the stop request while it waits.

    ``consume`` plays the keeper: it removes the request, as the first Ctrl-C does.
    ``forced`` is what the wait reports: the grace ran out and the tree was force-killed.
    """
    monkeypatch.setattr(procutil, "is_live_bridge", lambda *a, **k: True)
    signals: list = []
    monkeypatch.setattr(
        runner, "_signal_stop", lambda pid, *, twice=False: signals.append((pid, twice))
    )
    seen.append(signals)

    async def _await_exit(name, pid, proc_start, *, start_ticks, boot_id):
        found = sorted(runner._config.state_dir.rglob("*.keeper.stop"))
        seen.append([p.name for p in found])
        if consume:
            for request in found:
                request.unlink()
        return forced

    monkeypatch.setattr(runner, "_await_exit", _await_exit)


async def test_windows_pty_stop_asks_the_keeper_instead_of_signalling(
    runner_config, monkeypatch, caplog
) -> None:
    """A Windows pty stop writes the keeper's stop request; no signal is sent (TASK-237)."""
    runner, _ = _pty_runner(runner_config)
    log_path = runner_config[0].state_dir / "logs" / "alpha-1700000000000-1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    inst = _live_pty_instance(log_path)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen, consume=True)

    with caplog.at_level("WARNING", logger="clauster.runner"):
        stopped = await runner.stop(inst.instance_id)

    signals, requests_during_wait = seen
    assert signals == []  # CTRL_BREAK cannot reach the keeper's ConPTY
    assert requests_during_wait == ["alpha-1700000000000-1.keeper.stop"]
    assert stopped.status is InstanceStatus.STOPPED
    assert "keeper" not in caplog.text  # the keeper took the request: nothing to warn about


async def test_windows_pty_stop_warns_when_the_keeper_ignores_the_request(
    runner_config, monkeypatch, caplog
) -> None:
    """A request still there after the wait was never relayed: clear it, and say so."""
    runner, _ = _pty_runner(runner_config)
    log_path = runner_config[0].state_dir / "logs" / "alpha-1700000000000-1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    inst = _live_pty_instance(log_path)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen)  # no keeper consumes the request

    with caplog.at_level("WARNING", logger="clauster.runner"):
        await runner.stop(inst.instance_id)

    assert seen[1] == ["alpha-1700000000000-1.keeper.stop"]
    assert not (log_path.parent / "alpha-1700000000000-1.keeper.stop").exists()  # cleared
    assert "the keeper did not take the stop request" in caplog.text
    assert "cloud session may remain" in caplog.text


async def test_windows_pty_stop_warns_when_the_bridge_outlives_a_relayed_stop(
    runner_config, monkeypatch, caplog
) -> None:
    """The keeper took the request but the grace ran out: the force kill is reported."""
    runner, _ = _pty_runner(runner_config)
    log_path = runner_config[0].state_dir / "logs" / "alpha-1700000000000-1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    inst = _live_pty_instance(log_path)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen, consume=True, forced=True)

    with caplog.at_level("WARNING", logger="clauster.runner"):
        await runner.stop(inst.instance_id)

    assert "did not exit after the keeper relayed the stop" in caplog.text
    assert "cloud session may remain" in caplog.text
    assert "did not take the stop request" not in caplog.text  # one warning, the right one


@pytest.mark.parametrize(("alive", "forced"), [(True, True), (False, False)])
async def test_await_exit_reports_whether_it_force_killed(
    runner_config, monkeypatch, alive, forced
) -> None:
    """The wait says when the grace ran out, so a gentle stop's caller can report it."""
    runner, _ = _pty_runner(runner_config)
    kills: list[int] = []
    monkeypatch.setattr(procutil, "is_live_bridge", lambda *a, **k: alive)
    monkeypatch.setattr(procutil, "force_kill_tree", kills.append)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    result = await runner._await_exit("alpha", 4343, 100.0, start_ticks=None, boot_id=None)

    assert result is forced
    assert kills == ([4343] if forced else [])


async def test_windows_pty_stop_clears_the_request_when_the_wait_fails(
    runner_config, monkeypatch
) -> None:
    """A stop that fails (or is cancelled) mid-wait still removes its request."""
    runner, _ = _pty_runner(runner_config)
    log_path = runner_config[0].state_dir / "logs" / "alpha-1700000000000-1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    inst = _live_pty_instance(log_path)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(procutil, "is_live_bridge", lambda *a, **k: True)

    async def _await_exit(*a, **k):
        raise RuntimeError("wait failed")

    monkeypatch.setattr(runner, "_await_exit", _await_exit)

    with pytest.raises(RuntimeError, match="wait failed"):
        await runner.stop(inst.instance_id)

    assert not (log_path.parent / "alpha-1700000000000-1.keeper.stop").exists()


async def test_posix_pty_stop_still_signals_twice(runner_config, monkeypatch) -> None:
    """Off Windows the pty stop is the two SIGINTs, and no stop request is written."""
    runner, _ = _pty_runner(runner_config)
    log_path = runner_config[0].state_dir / "logs" / "alpha-1700000000000-1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    inst = _live_pty_instance(log_path)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "linux")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen)

    await runner.stop(inst.instance_id)

    assert seen == [[(4343, True)], []]


async def test_windows_standard_stop_still_signals(runner_config, monkeypatch) -> None:
    """A Windows standard bridge shares Clauster's console, so it keeps CTRL_BREAK."""
    runner, _ = _pty_runner(runner_config)
    inst = _live_pty_instance(None, resume_mode="standard")
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen)

    await runner.stop(inst.instance_id)

    assert seen == [[(4343, False)], []]


async def test_windows_pty_stop_without_a_log_path_warns(
    runner_config, monkeypatch, caplog
) -> None:
    """No sidecar to address means a force kill; the stop says so instead of hiding it."""
    runner, _ = _pty_runner(runner_config)
    inst = _live_pty_instance(None)
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list = []
    _stub_stop_waits(runner, monkeypatch, seen)

    with caplog.at_level("WARNING", logger="clauster.runner"):
        await runner.stop(inst.instance_id)

    assert seen == [[], []]
    assert "no keeper sidecar is known" in caplog.text


def test_request_keeper_stop_reports_a_failed_write(runner_config, caplog) -> None:
    """A request that cannot be written is logged with the force-kill consequence."""
    runner, _ = _pty_runner(runner_config)
    inst = _live_pty_instance(runner_config[0].state_dir / "no-such-dir" / "alpha-1-1.log")

    with caplog.at_level("WARNING", logger="clauster.runner"):
        assert runner._request_keeper_stop(inst) is None

    assert "could not write the keeper stop request" in caplog.text
    assert "force-killed" in caplog.text


def test_clear_keeper_stop_logs_a_failed_unlink(tmp_path, monkeypatch, caplog) -> None:
    """A request that cannot be removed is logged as a warning, never raised."""
    request = tmp_path / "alpha-1-1.keeper.stop"

    def _refuse(self, missing_ok: bool = False) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "unlink", _refuse)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        taken = SessionRunner._clear_keeper_stop(request, "inst-1")

    assert taken is False  # not known to be taken: no claim that the keeper relayed it
    assert "could not remove the keeper stop request" in caplog.text
    assert "inst-1" in caplog.text


def test_clear_keeper_stop_is_quiet_when_the_keeper_took_it(tmp_path, caplog) -> None:
    """No request left means the keeper relayed the stop: the normal case logs nothing."""
    with caplog.at_level("DEBUG", logger="clauster.runner"):
        taken = SessionRunner._clear_keeper_stop(tmp_path / "alpha-1-1.keeper.stop", "inst-1")

    assert taken is True
    assert caplog.text == ""


def test_stop_request_prunes_with_its_log_set() -> None:
    """A leftover stop request belongs to its spawn's log set, so retention removes it."""
    assert SessionRunner._log_set_key("alpha-1700000000000-1.keeper.stop") == (
        "alpha-1700000000000-1"
    )


async def test_rediscover_restores_persisted_resume_mode(runner_config, monkeypatch) -> None:
    """A pty bridge rediscovered after a restart keeps its persisted resume_mode."""
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "intentional_stop": True, "resume_mode": "pty"}}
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
    assert runner.get_instance_for_project("alpha").resume_mode == "pty"


async def test_rediscover_recovers_keeper_pid_from_sidecar(runner_config, monkeypatch) -> None:
    """A rediscovered pty bridge recovers its keeper pid from the matching sidecar.

    The log path is timestamped (not derivable after a restart), so the sidecar is
    located by globbing the log dir and matching ``bridge_pid``. Without this, the
    keeper would be unmanaged and leak on stop.
    """
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "intentional_stop": True, "resume_mode": "pty"}}
    )
    # A sidecar the keeper would have written, naming the live bridge pid (4242)
    # and its proc-start (12345.0 — what the patched jiffies_to_epoch below yields
    # for the pointer's "1000").
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-1.keeper.json").write_text(
        json.dumps({"keeper_pid": 9999, "bridge_pid": 4242, "bridge_proc_start": 12345.0})
    )
    # A stale sidecar that RECYCLED the same pid but has a different proc-start must
    # be rejected (PID-reuse defense), even though its bridge_pid matches.
    (log_dir / "alpha-1699999999999-1.keeper.json").write_text(
        json.dumps({"keeper_pid": 1111, "bridge_pid": 4242, "bridge_proc_start": 88888.0})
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
    assert inst.resume_mode == "pty"
    assert inst.keeper_pid == 9999


async def test_rediscover_reattaches_live_pty_keeper_without_pointer(
    runner_config, monkeypatch
) -> None:
    """A self-spawned pty bridge with no pointer but a live keeper reattaches as RUNNING.

    The flag-form bridge writes no Anthropic ``bridge-pointer.json``, so rediscover keys
    on the keeper sidecar instead: a live keeper (``is_keeper_process``) holding a ready,
    live bridge is rebuilt as a managed RUNNING instance — not orphaned behind a STOPPED
    card while the detached keeper leaks.
    """
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 9999,
                "bridge_pid": 4242,
                "bridge_proc_start": 12345.0,
                "session_id": "session_x",
                "connect_url": "https://claude.ai/code/session_x",
                "state": "ready",
            }
        )
    )
    # The bridge's parse-source the WS reads — present, as a live bridge's would be.
    (log_dir / "alpha-1700000000000-0.log").write_text("bridge output\n")
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: pid == 9999)
    monkeypatch.setattr("clauster.procutil.is_live_bridge", lambda pid, start, **k: pid == 4242)
    monkeypatch.setattr("clauster.procutil.proc_create_time", lambda pid: 8888.0)
    # Pinned, not left to the host: pid 9999 may genuinely exist on the machine running the
    # suite, and the real `proc_start_ticks` would then stamp a stranger's tick count here.
    monkeypatch.setattr("clauster.procutil.proc_start_ticks", lambda pid: 999999)
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda ticks: 8888.0)

    await runner.rediscover()

    inst = runner.get_instance_for_project("alpha")
    assert inst.status is InstanceStatus.RUNNING  # re-managed, not orphaned
    assert inst.resume_mode == "pty"
    assert inst.keeper_pid == 9999  # so stop()/poll_once own the survivor
    # The sidecar records neither half, so both are snapshotted at classification, from one
    # `proc_start_pair` read (#1178 / #1402) — a keeper adopted here must carry the whole
    # identity, or the reuse defense is inert on the very path where a pid is most likely to
    # be stale, and the drift defense is missing where a restart just made it matter.
    assert (inst.keeper_proc_start, inst.keeper_start_ticks) == (8888.0, 999999)
    assert inst.bridge_pid == 4242
    assert inst.intentional_stop is False
    assert inst.url == "https://claude.ai/code/session_x"
    # Re-bind the live tail: the bridge's log path is derived from the matched sidecar's
    # shared spawn-set stem, so `/ws/bridge-log` resolves a real path after a reattach
    # instead of 1008-ing the tail to death (#584).
    assert inst.bridge_debug_log_path == log_dir / "alpha-1700000000000-0.log"
    assert inst.bridge_raw_log_path == log_dir / "alpha-1700000000000-0.log"


async def test_rediscover_pty_missing_log_leaves_tail_unbound(runner_config, monkeypatch):
    """If retention pruned the reattached pty bridge's log set, the tail source is left None
    (not a dangling path), so `/ws/bridge-log` 1008s and the operator sees the "disconnected"
    banner — a prompt to act — rather than a silently-empty live panel (#584 review)."""
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 9999,
                "bridge_pid": 4242,
                "bridge_proc_start": 12345.0,
                "state": "ready",
            }
        )
    )
    # Note: the `<stem>.log` parse-source is deliberately absent (pruned).
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: pid == 9999)
    monkeypatch.setattr("clauster.procutil.is_live_bridge", lambda pid, start, **k: pid == 4242)

    await runner.rediscover()

    inst = runner.get_instance_for_project("alpha")
    assert inst.status is InstanceStatus.RUNNING  # still re-managed (Stop/observe restored)
    assert inst.bridge_debug_log_path is None  # no dangling path → WS 1008s, banner shows
    assert inst.bridge_raw_log_path is None


async def test_rediscover_pty_dead_keeper_falls_back_to_stopped(
    runner_config, monkeypatch
) -> None:
    """A pty sidecar whose keeper pid is no longer a keeper (dead/recycled) → STOPPED.

    The liveness guard fails closed: a stale sidecar must not reattach an unrelated
    process, so rediscover resurrects the resumable STOPPED card instead.
    """
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 9999,
                "bridge_pid": 4242,
                "bridge_proc_start": 12345.0,
                "state": "ready",
            }
        )
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: False)

    await runner.rediscover()

    inst = runner.get_instance_for_project("alpha")
    assert inst.status is InstanceStatus.STOPPED
    assert inst.resume_mode == "pty"  # resume affordance preserved
    assert inst.keeper_pid is None


async def test_rediscover_pty_unready_sidecar_falls_back_to_stopped(
    runner_config, monkeypatch
) -> None:
    """A pty keeper still mid-startup (sidecar ``state != "ready"``) is not reattached.

    Only a ``"ready"`` keeper reattaches as RUNNING even when the process looks alive;
    a ``"starting"`` one falls back to STOPPED (the orphan sweep can reap a stuck one).
    """
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 9999,
                "bridge_pid": 4242,
                "bridge_proc_start": 12345.0,
                "state": "starting",
            }
        )
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: True)
    monkeypatch.setattr("clauster.procutil.is_live_bridge", lambda pid, start, **k: True)

    await runner.rediscover()

    assert runner.get_instance_for_project("alpha").status is InstanceStatus.STOPPED


async def test_rediscover_pty_reattach_rejects_stale_bridge_pid(
    runner_config, monkeypatch
) -> None:
    """Reattach fails closed when the bridge pid no longer matches (PID reuse)."""
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 9999,
                "bridge_pid": 4242,
                "bridge_proc_start": 12345.0,
                "state": "ready",
            }
        )
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: True)
    monkeypatch.setattr("clauster.procutil.is_live_bridge", lambda pid, start, **k: False)

    await runner.rediscover()

    assert runner.get_instance_for_project("alpha").status is InstanceStatus.STOPPED


async def test_rediscover_pty_reattach_skips_malformed_sidecar_pids(
    runner_config, monkeypatch
) -> None:
    """A ready sidecar with a non-integer keeper/bridge pid is skipped (falls to STOPPED)."""
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps({"keeper_pid": 9999, "bridge_pid": None, "state": "ready"})
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: True)

    await runner.rediscover()

    assert runner.get_instance_for_project("alpha").status is InstanceStatus.STOPPED


async def test_rediscover_pty_reattach_without_proc_start_uses_cmdline_liveness(
    runner_config, monkeypatch
) -> None:
    """A ready sidecar missing bridge_proc_start still reattaches via cmdline+alive.

    Documents the intentional PID-guard degradation (mirrors is_live_process and
    _recover_keeper_pid): with no recorded proc-start the bridge is matched by pid +
    cmdline only, and the instance carries bridge_proc_start=None rather than refusing
    to reattach a live keeper. The keeper side is still gated by is_keeper_process.
    """
    from clauster.state import StateStore

    config, claude_json = runner_config
    StateStore(config.state_dir).save(
        {"alpha": {"label": "alpha", "resume_mode": "pty", "intentional_stop": False}}
    )
    log_dir = config.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # sidecar with NO bridge_proc_start field
    (log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps({"keeper_pid": 9999, "bridge_pid": 4242, "state": "ready"})
    )
    runner = SessionRunner(config, claude_json=claude_json)
    monkeypatch.setattr("clauster.pointers.pointer_for_project", lambda path: None)
    monkeypatch.setattr("clauster.procutil.is_keeper_process", lambda pid: True)
    # returns True ONLY when proc_start arrived as None -> proves the degraded path was taken
    monkeypatch.setattr("clauster.procutil.is_live_bridge", lambda pid, start, **k: start is None)

    await runner.rediscover()

    inst = runner.get_instance_for_project("alpha")
    assert inst.status is InstanceStatus.RUNNING
    assert inst.keeper_pid == 9999 and inst.bridge_pid == 4242
    assert inst.bridge_proc_start is None  # matched by cmdline+alive, no proc-start recorded


def _patch_keeper_start(monkeypatch, *, epoch, ticks) -> None:
    """Pin both halves of pid 777's start identity for the `_cleanup_keeper` tests.

    `epoch` and `ticks` are zero-arg callables so a test can move either half mid-run.
    Pinned rather than left to the real readers because pid 777 may genuinely exist on
    the host running the suite, which would make `proc_start_ticks` answer a real value
    and the assertions depend on the machine.
    """
    monkeypatch.setattr(procutil, "proc_create_time", lambda pid: epoch())
    monkeypatch.setattr(procutil, "proc_start_ticks", lambda pid: ticks())
    monkeypatch.setattr(procutil, "proc_start_pair", lambda pid: (epoch(), ticks()))
    # The grace loop's own probe, pinned to the same fiction: gone exactly when neither half
    # of the identity is readable, so a host on which pid 777 really exists cannot decide it.
    monkeypatch.setattr(procutil, "proc_is_gone", lambda pid: epoch() is None and ticks() is None)


def test_cleanup_keeper_forces_a_lingering_keeper(runner_config, monkeypatch) -> None:
    """If the keeper outlives its bridge, _cleanup_keeper force-kills then reaps it."""
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 1.0, ticks=lambda: 4200)  # always "alive"
    # ...and is still genuinely a keeper. Since #1088 a keeper pid can come from a row
    # another process wrote, so the force-kill re-verifies by cmdline first.
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777]


def test_cleanup_keeper_winds_down_a_keeper_on_a_btime_less_procfs(
    runner_config, monkeypatch
) -> None:
    """A procfs with no ``btime`` no longer makes the grace loop skip the wind-down (#1402).

    gVisor, some container runtimes and WSL1 have no ``btime`` line, and psutil's
    ``create_time`` ends in ``+ boot_time()`` — so it is unavailable for a keeper that is
    plainly running, while ``/proc/<pid>/stat`` field 22 reads fine. The loop's old probe was
    ``proc_create_time(pid) is None``, so on that host it declared every lingering keeper
    already gone, returned before the identity compare, and force-killed nothing while
    logging nothing. `procutil.proc_is_gone` asks the status instead and needs no clock.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    # No readable epoch anywhere — only the boot-relative half exists on this host.
    _patch_keeper_start(monkeypatch, epoch=lambda: None, ticks=lambda: 4200)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777], "a keeper with no readable epoch was never wound down"


def test_cleanup_keeper_reaches_the_cmdline_gate_without_a_clock(
    runner_config, monkeypatch
) -> None:
    """The grace loop runs out on a btime-less procfs, so the cmdline gate runs there too.

    Before #1402 the loop's ``proc_create_time is None`` probe returned early on that host,
    so ``is_keeper_process`` — which constructs ``psutil.Process`` outside any
    ``RuntimeError`` arm — was never reached. It is now, and it must not need a clock:
    ``pyproject.toml`` floors psutil at 7.1 for exactly that. This drives the REAL gate
    (not a stub) with a Process shaped like psutil 7.1+ on that host: constructor, status
    and cmdline need no clock, ``create_time`` raises the way psutil does.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: None, ticks=lambda: 4200)

    class _KeeperWithoutAClock:
        def __init__(self, pid):
            pass  # psutil >= 7.1: identity from the boot-relative start, no clock

        def status(self):
            return psutil.STATUS_RUNNING

        def cmdline(self):
            return [sys.executable, "-m", "clauster.pty_keeper", "--sidecar", "/tmp/k.json"]

        def create_time(self):
            raise RuntimeError("no btime line in /proc/stat")

    monkeypatch.setattr(procutil.psutil, "Process", _KeeperWithoutAClock)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777], "the real cmdline gate must pass a clockless keeper through"


def test_cleanup_keeper_spares_rather_than_raises_when_the_constructor_wants_a_clock(
    runner_config, monkeypatch, caplog
) -> None:
    """A clock-hungry ``psutil.Process`` (pre-7.1) at the cmdline gate spares, never raises.

    The floor makes this unreachable on a compliant install; the arm in
    ``is_keeper_process`` is defence in depth for it. A raise here propagated out of
    ``asyncio.to_thread`` in ``stop()`` past the STOPPED transition and the worktree unlock,
    leaving a card RUNNING over a bridge that was already SIGINT-ed. Sparing leaks a keeper
    an operator can end by hand, which is the recoverable direction.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: None, ticks=lambda: 4200)

    class _ClockHungryConstructor:
        def __init__(self, pid):
            raise RuntimeError("no btime line in /proc/stat")

    monkeypatch.setattr(procutil.psutil, "Process", _ClockHungryConstructor)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._cleanup_keeper(
            777, keeper_proc_start=None, keeper_start_ticks=None
        )  # must return, not raise
    assert forced == []
    assert "no longer that keeper" in caplog.text


def test_cleanup_keeper_kills_the_root_when_the_tree_cannot_read_a_clock(
    runner_config, monkeypatch
) -> None:
    """The REAL ``force_kill_tree`` on a btime-less procfs kills the keeper instead of raising.

    The 7.1 floor keeps the constructor off the clock, but ``Process.children`` still reads
    the epoch on its own, so on that host the wind-down reached ``force_kill_tree`` and
    raised out of ``asyncio.to_thread`` past the STOPPED transition. This drives the real
    kill path, not a stub: the gate passes a clockless keeper through, and the kill lands
    on the root even though its tree cannot be read.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: None, ticks=lambda: 4200)
    killed: list[int] = []

    class _KeeperWithoutATree:
        def __init__(self, pid):
            self.pid = pid  # psutil >= 7.1: no clock in the constructor

        def status(self):
            return psutil.STATUS_RUNNING

        def cmdline(self):
            return [sys.executable, "-m", "clauster.pty_keeper", "--sidecar", "/tmp/k.json"]

        def children(self, recursive=False):
            raise RuntimeError("no btime line in /proc/stat")

        def kill(self):
            killed.append(self.pid)

    monkeypatch.setattr(procutil.psutil, "Process", _KeeperWithoutATree)

    runner._cleanup_keeper(
        777, keeper_proc_start=None, keeper_start_ticks=None
    )  # must return, not raise
    assert killed == [777], "the root must die even when its tree cannot be read"


def test_cleanup_keeper_force_kills_through_a_clock_step(runner_config, monkeypatch) -> None:
    """An NTP step during the grace no longer spares a keeper that never moved (#1403).

    `proc_create_time` is `starttime/CLK_TCK + boot_time()`, and btime tracks the live
    realtime-vs-uptime offset, so a clock correction between the two samples shifts the
    epoch under a process that never restarted. The boot-relative tick count does not move,
    so the identity gate holds and the lingering keeper is still wound down.

    The mid-run epoch step is deliberately inert against the shipped code — it is there to
    prove the epoch is IGNORED once ticks are available. It reddens if the tick branch ever
    regains an epoch conjunct, and it inverts against the pre-#1403 epoch-only compare.
    """
    runner, _ = _pty_runner(runner_config)
    state = {"epoch": 1.0, "sleeps": 0}

    def _sleep(_s) -> None:
        state["sleeps"] += 1
        if state["sleeps"] == 8:  # NTP steps the clock just as the grace expires
            state["epoch"] = 2.0

    monkeypatch.setattr("clauster.runner.time.sleep", _sleep)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: state["epoch"], ticks=lambda: 4200)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777], "clock drift, not a pid recycle, spared a keeper that never moved"


def test_cleanup_keeper_refuses_a_keeper_whose_ticks_moved(runner_config, monkeypatch) -> None:
    """A changed tick count is a recycled pid, and force-killing its tree is refused (#1403).

    The mirror of the drift test: the wall clock stands still, so the epoch compare would
    pass, but the boot-relative start is a different one — a different process holds the pid.
    """
    runner, _ = _pty_runner(runner_config)
    state = {"ticks": 4200, "sleeps": 0}

    def _sleep(_s) -> None:
        state["sleeps"] += 1
        if state["sleeps"] == 8:  # grace expires; the pid now belongs to another keeper
            state["ticks"] = 9900

    monkeypatch.setattr("clauster.runner.time.sleep", _sleep)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 1.0, ticks=lambda: state["ticks"])
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)  # a keeper — not ours
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [], "force-killed a DIFFERENT keeper's tree, taking its live bridge down"


def test_cleanup_keeper_spares_a_keeper_whose_ticks_go_unreadable(
    runner_config, monkeypatch
) -> None:
    """An unreadable tick count spares the keeper rather than widening toward a kill (#1403).

    Readable at the snapshot and `None` at the re-verify (a `/proc` read that failed) is an
    *inconclusive* answer, and the rule this pins is that an inconclusive answer never
    authorizes a kill. The spared keeper then leaks with no automated path to recover it —
    `stop()` leaves the row carded, so `clauster keepers --kill` refuses it as carded and
    `forget` refuses it as live — which we accept over force-killing a stranger's tree.

    The two reads are split synthetically: both come from `/proc/<pid>/stat` in reality, so
    a real host rarely fails only the second. The split is how the branch gets exercised.
    """
    runner, _ = _pty_runner(runner_config)
    state = {"ticks": 4200, "sleeps": 0}

    def _sleep(_s) -> None:
        state["sleeps"] += 1
        if state["sleeps"] == 8:
            state["ticks"] = None

    monkeypatch.setattr("clauster.runner.time.sleep", _sleep)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    # The epoch stays readable and unchanged, so only the missing ticks can decide this.
    monkeypatch.setattr(procutil, "proc_create_time", lambda pid: 1.0)
    monkeypatch.setattr(procutil, "proc_start_ticks", lambda pid: state["ticks"])
    monkeypatch.setattr(procutil, "proc_start_pair", lambda pid: (1.0, state["ticks"]))
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [], "an unreadable tick count must spare the keeper, never widen the kill"


def test_cleanup_keeper_refuses_to_force_kill_a_recycled_pid(runner_config, monkeypatch) -> None:
    """A pid that is no longer a keeper is never force-killed (#1088).

    `_cleanup_keeper` force-kills a whole process TREE. The pid used to be reachable only as
    this process's own child; since #1088 it can arrive from a persisted row another process
    wrote, and by the time the grace expires the original keeper may be gone and its pid
    recycled onto something unrelated. Killing that tree would take out a stranger.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 1.0, ticks=lambda: 4200)  # still "alive"
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: False)  # ...but not ours
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [], "a recycled pid's process tree must never be force-killed"


def test_cleanup_keeper_refuses_a_pid_recycled_onto_a_different_keeper(
    runner_config, monkeypatch
) -> None:
    """The gap a cmdline-only gate leaves open (#1088), on a host with no tick count.

    `is_keeper_process` answers "is this pid *a* keeper", not "is it *THIS* keeper". On a
    host that spawns keepers continuously the recycled holder can itself be a keeper, so the
    gate passes and `force_kill_tree` takes down that keeper **and its live bridge**. Only
    an identity check — the start-time pair, as `procutil.kill_if_match` uses — separates
    them. The sibling test above covers the easy half (recycled onto a NON-keeper).

    Ticks are `None` here, the macOS/Windows shape: `_cleanup_keeper` falls back to the
    exact epoch compare, which is sound there because those platforms record an absolute
    timestamp at exec instead of re-deriving it from a moving boot-time baseline (#1403).
    """
    runner, _ = _pty_runner(runner_config)
    state = {"start": 1.0, "sleeps": 0}

    def _sleep(_s) -> None:
        state["sleeps"] += 1
        if state["sleeps"] == 8:  # grace expires; the pid now belongs to another keeper
            state["start"] = 2.0

    monkeypatch.setattr("clauster.runner.time.sleep", _sleep)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: state["start"], ticks=lambda: None)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)  # a keeper — not ours
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [], "force-killed a DIFFERENT keeper's tree, taking its live bridge down"


def test_cleanup_keeper_refuses_a_snapshot_with_no_readable_start(
    runner_config, monkeypatch, caplog
) -> None:
    """A snapshot that read NEITHER half never authenticates a force-kill (#1403).

    Both halves `None` is the ABSENCE of an identity, not a match, and `None == None` must
    not let an unreadable start time authorize `force_kill_tree` on a whole process tree.

    Reachable only through INTERMITTENT failure — a raced or denied `/proc` read at the
    snapshot, readable again while the grace loop probes it, unreadable once more at the
    final compare. A steadily failing read is foreclosed earlier: the loop returns on its
    first `None`. The guard is belt-and-braces for that narrow window, not a routine path.

    The refusal WARNING is asserted, not just the absence of a kill: the epoch stub is sized
    to the grace loop, so if that loop ever grows the stub runs out mid-loop, `_cleanup_keeper`
    returns at its own `is None` check, and `forced == []` would hold for the wrong reason.
    Only the warning proves the refusal came from the guard under test.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    monkeypatch.setattr(procutil, "proc_start_pair", lambda pid: (None, None))
    monkeypatch.setattr(procutil, "proc_start_ticks", lambda pid: None)
    # Readable for the 8 grace probes so the loop runs to the end, then `None` at the final
    # compare. That is what makes this test bite: with the epoch unreadable at BOTH ends,
    # dropping the `expected_start is not None` conjunct leaves `None == None` — a match that
    # would authorize the kill. Pinning 1.0 throughout would never evaluate that comparison.
    epochs = iter([1.0] * 8)
    monkeypatch.setattr(procutil, "proc_create_time", lambda pid: next(epochs, None))
    # The grace probe is `proc_is_gone` now (#1402), so it must be pinned too or the real
    # psutil answers for pid 777 and the loop exits before the guard under test.
    monkeypatch.setattr(procutil, "proc_is_gone", lambda pid: False)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [], "an unreadable start time must never authenticate a force-kill"
    assert any("no longer that keeper" in r.getMessage() for r in caplog.records), (
        "the grace loop returned early — the guard under test was never reached"
    )


def test_cleanup_keeper_forces_a_lingering_keeper_without_ticks(
    runner_config, monkeypatch
) -> None:
    """The epoch fallback still WINDS A KEEPER DOWN where no tick count exists (#1403).

    The counterexample to the test above: a platform with no `/proc` must not lose keeper
    cleanup altogether just because the boot-relative half is unavailable there.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 1.0, ticks=lambda: None)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777]


def _keeper_process_stub(create_time):
    """A `psutil.Process` shaped like a live pty keeper, its create-time pinned.

    Drives the REAL `is_keeper_process` / `is_live_keeper` gates against a fixed pid so
    the recorded-pair conjunct is exercised end to end, not through a stub of itself.
    """

    class _Keeper:
        def __init__(self, pid):
            self.pid = pid

        def status(self):
            return psutil.STATUS_RUNNING

        def cmdline(self):
            return [sys.executable, "-m", "clauster.pty_keeper", "--sidecar", "/tmp/k.json"]

        def create_time(self):
            return create_time

    return _Keeper


def test_cleanup_keeper_refuses_a_pid_recycled_before_stop_ran(
    runner_config, monkeypatch, caplog
) -> None:
    """A `keeper_pid` a row wrote can already hold a STRANGER before cleanup runs (#1303).

    The live-snapshot compare is taken off the pid at entry, so a stranger already on it
    matches ITSELF and passes — the recycle happened before this method, not during its
    grace. The RECORDED keeper pair is the only thing that rejects it: the persisted ticks
    are the original keeper's (4200), and the stranger now on the pid carries 9900. Without
    this conjunct `force_kill_tree` would take down an unrelated keeper's whole tree, and
    with it that keeper's live bridge.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    # The pid holds the STRANGER throughout: its live start (5.0 / 9900) never moves, so the
    # live-snapshot compare matches itself and passes — the exact gap #1303 closes.
    _patch_keeper_start(monkeypatch, epoch=lambda: 5.0, ticks=lambda: 9900)
    monkeypatch.setattr(procutil.psutil, "Process", _keeper_process_stub(create_time=5.0))
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    with caplog.at_level("WARNING", logger="clauster.runner"):
        # The RECORDED keeper is a DIFFERENT process — ticks 4200, not the stranger's 9900.
        runner._cleanup_keeper(777, keeper_proc_start=1.0, keeper_start_ticks=4200)
    assert forced == [], "force-killed a stranger keeper's tree the pid was recycled onto"
    assert any("no longer that keeper" in r.getMessage() for r in caplog.records), (
        "the refusal must come from the recorded-pair conjunct under test"
    )


def test_cleanup_keeper_forces_a_keeper_whose_recorded_pair_matches(
    runner_config, monkeypatch
) -> None:
    """The recorded-pair conjunct still winds down the genuine keeper it can prove (#1303).

    The counterexample to the refusal above: a keeper whose live start matches the persisted
    pair (5.0 / 4200 here) is our keeper, so cleanup must still force its lingering tree down.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 5.0, ticks=lambda: 4200)
    monkeypatch.setattr(procutil.psutil, "Process", _keeper_process_stub(create_time=5.0))
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=5.0, keeper_start_ticks=4200)
    assert forced == [777], "the recorded pair matched a genuine keeper, which must be killed"


def test_cleanup_keeper_older_row_skips_the_recorded_pair_conjunct(
    runner_config, monkeypatch
) -> None:
    """A pre-#1178 row carries no recorded keeper start, so the conjunct is skipped (#1303).

    Such a row must keep exactly today's behaviour — the live-snapshot gate decides — and
    `is_live_keeper` must never be consulted for it, never making the gate more permissive
    nor blocking on a pair the row does not have.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    _patch_keeper_start(monkeypatch, epoch=lambda: 1.0, ticks=lambda: 4200)
    monkeypatch.setattr(procutil, "is_keeper_process", lambda pid: True)

    def _must_not_run(*_a, **_kw):
        raise AssertionError("is_live_keeper consulted for a row with no recorded keeper start")

    monkeypatch.setattr(procutil, "is_live_keeper", _must_not_run)
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    runner._cleanup_keeper(777, keeper_proc_start=None, keeper_start_ticks=None)
    assert forced == [777], "an older row without a recorded pair must keep today's behaviour"


def test_cleanup_keeper_recorded_start_without_ticks_rejects_a_stranger(
    runner_config, monkeypatch, caplog
) -> None:
    """A row with a recorded keeper start but NO ticks (pre-#1402) still refuses a stranger.

    With no recorded ticks, `is_live_keeper` compares on the exact epoch bound, not the coarse
    one — the branch the tick tests above do not reach (#1303 review). The recorded epoch is the
    original keeper's (1.0); the stranger now on the pid reports 5.0, so the conjunct rejects it
    rather than force-killing an unrelated process's tree.
    """
    runner, _ = _pty_runner(runner_config)
    monkeypatch.setattr("clauster.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(procutil, "reap_if_exited", lambda pid: None)
    # The pid holds the STRANGER: its live start (5.0, no ticks) matches the live snapshot, so
    # only the recorded-pair conjunct can reject it — and here it compares on the exact epoch.
    _patch_keeper_start(monkeypatch, epoch=lambda: 5.0, ticks=lambda: None)
    monkeypatch.setattr(procutil.psutil, "Process", _keeper_process_stub(create_time=5.0))
    forced: list[int] = []
    monkeypatch.setattr(procutil, "force_kill_tree", lambda pid: forced.append(pid))

    with caplog.at_level("WARNING", logger="clauster.runner"):
        # Recorded start 1.0, NO ticks — the exact epoch compare refuses the 5.0 stranger.
        runner._cleanup_keeper(777, keeper_proc_start=1.0, keeper_start_ticks=None)
    assert forced == [], "an exact epoch mismatch must refuse the stranger even with no ticks"
    assert any("no longer that keeper" in r.getMessage() for r in caplog.records), (
        "the refusal must come from the recorded-pair conjunct's exact epoch compare"
    )


def test_backfill_starter_session_from_debug_file_on_resume(runner_config, tmp_path) -> None:
    # pty true-resume: no pointer and the keeper captured no connect URL — recover the
    # session the bridge resumed from its --debug-file so the "Open session" deep link
    # works (session_url is computed from starter_session_id).
    from clauster.models import RemoteControlInstance

    runner, _ = _pty_runner(runner_config)
    log = tmp_path / "bridge.log"
    log.write_text("[DEBUG] [remote-bridge] Unarchive session_01RESUMEDXYZABC status=409\n")
    inst = RemoteControlInstance(
        project="alpha", label="alpha", resume_mode="pty", bridge_debug_log_path=log
    )
    runner._backfill_starter_session(inst, tmp_path / "noproj")  # no pointer at this path
    assert inst.starter_session_id == "session_01RESUMEDXYZABC"
    assert inst.session_url == "https://claude.ai/code/session_01RESUMEDXYZABC?from=cli"


# ----- spawn_detailed outcome reporting (#778) --------------------------------------


async def test_spawn_detailed_standard_cap_reports_reused(runner_config) -> None:
    """The standard-singleton cap reports created=False + the cap reason (#778).

    The first spawn reports created=True; the second comes back created=False with
    the SAME instance and a reason naming the one-per-project cap — the signal the
    API turns into a 200-with-reason instead of a silent no-op.
    """
    runner, _ = _pty_runner(runner_config)
    first = await runner.spawn_detailed("alpha", resume_mode="standard")
    assert first.created is True and first.reason is None and first.warnings == []
    try:
        second = await runner.spawn_detailed("alpha", resume_mode="standard")
        assert second.created is False
        assert second.instance is first.instance
        assert "capped at one per project" in second.reason
        assert runner.running_count() == 1  # nothing new was launched
    finally:
        await runner.stop(first.instance.instance_id)


@_POSIX_ONLY
async def test_spawn_detailed_pty_no_worktree_surfaces_warning(runner_config) -> None:
    """A pty spawn without a worktree carries the collision advisory on the outcome (#778).

    The warning is non-blocking (the session still launches, created=True); a spawn
    WITH a worktree carries no advisory. This is what the API surfaces as warnings[].
    """
    runner, _ = _pty_runner(runner_config)
    bare = await runner.spawn_detailed("alpha", resume_mode="pty")
    try:
        assert bare.created is True
        assert any("without a worktree" in w for w in bare.warnings)
        assert bare.instance.status is InstanceStatus.RUNNING  # warn, never block
    finally:
        await runner.stop(bare.instance.instance_id)
    isolated = await runner.spawn_detailed("alpha", resume_mode="pty", spawn_mode="worktree")
    try:
        assert isolated.created is True and isolated.warnings == []
    finally:
        await runner.stop(isolated.instance.instance_id)


@_POSIX_ONLY
async def test_spawn_detailed_resume_of_live_pty_reports_reused(runner_config) -> None:
    """An idempotent resume of an already-live pty session reports created=False (#778)."""
    runner, _ = _pty_runner(runner_config)
    pty = await runner.spawn("alpha", resume_mode="pty", spawn_mode="worktree")
    assert pty.status is InstanceStatus.RUNNING
    try:
        again = await runner.spawn_detailed(
            "alpha", resume_mode="pty", resume=True, resume_target=pty
        )
        assert again.created is False
        assert again.instance is pty
        assert "already" in again.reason
        assert runner.running_count() == 1  # no duplicate keeper
    finally:
        await runner.stop(pty.instance_id)


# ----- resume revives the SAME instance identity (#779 precursor) -------------------


@_POSIX_ONLY
async def test_resume_pty_revives_same_instance_identity(runner_config) -> None:
    """A pty stop→resume keeps the instance_id and REPLACES the registry row.

    Pre-fix, resume minted a fresh id and the old STOPPED row lingered as a ghost
    duplicate — invisible to the project-keyed client (its fold collapsed the two),
    but a phantom card in any instance-keyed view (#779), and it broke per-instance
    derivations that must survive a stop→resume cycle (the pty worktree name).
    """
    runner, _ = _pty_runner(runner_config)
    pty = await runner.spawn("alpha", resume_mode="pty")
    assert pty.status is InstanceStatus.RUNNING
    await runner.stop(pty.instance_id)
    resumed = await runner.resume(pty.instance_id)
    try:
        assert resumed.instance_id == pty.instance_id  # same logical session
        rows = [i for i in runner.list_instances() if i.project == "alpha"]
        assert len(rows) == 1  # replaced, not duplicated
        assert rows[0] is resumed and resumed.status is InstanceStatus.RUNNING
    finally:
        await runner.stop(resumed.instance_id)


async def test_resume_standard_revives_same_instance_identity(runner_config) -> None:
    """Same identity contract for a standard bridge stop→resume."""
    runner, _ = _pty_runner(runner_config)
    std = await runner.spawn("alpha", resume_mode="standard")
    assert std.status is InstanceStatus.RUNNING
    await runner.stop(std.instance_id)
    resumed = await runner.resume(std.instance_id)
    try:
        assert resumed.instance_id == std.instance_id
        rows = [i for i in runner.list_instances() if i.project == "alpha"]
        assert len(rows) == 1
        assert rows[0] is resumed and resumed.status is InstanceStatus.RUNNING
    finally:
        await runner.stop(resumed.instance_id)


# ----- worktree passthrough for interactive sessions (#779) -------------------------


def test_pty_argv_carries_worktree_name_when_given() -> None:
    """spawn_mode="worktree" adds `--worktree <name>` to the flag-form argv (#779)."""
    # Migrated for #1157: the argv builder moved to BridgeLaunch (SessionRunner delegates).
    # It is pure — reads only self._binary — so build a bare collaborator, no init needed.
    launch = BridgeLaunch.__new__(BridgeLaunch)
    launch._binary = "claude"
    base = launch._build_pty_bridge_argv(Path("/l.log"), "alpha", "default", resume=False)
    assert "--worktree" not in base  # same-dir spawn: no worktree flag
    wt = launch._build_pty_bridge_argv(
        Path("/l.log"), "alpha", "default", resume=True, worktree_name="clauster-abcd1234"
    )
    i = wt.index("--worktree")
    assert wt[i + 1] == "clauster-abcd1234"
    assert wt[-1] == "--continue"  # resume keeps --continue alongside the worktree


def test_pty_worktree_name_stable_and_mode_gated() -> None:
    """The derived worktree name keys off the stable instance_id; same-dir gets None."""
    from clauster.models import RemoteControlInstance

    wt = RemoteControlInstance(project="alpha", label="alpha", spawn_mode="worktree")
    name = SessionRunner._pty_worktree_name(wt)
    assert name == f"clauster-{wt.instance_id[:8]}"
    assert SessionRunner._pty_worktree_name(wt) == name  # deterministic
    same_dir = RemoteControlInstance(project="alpha", label="alpha", spawn_mode="same-dir")
    assert SessionRunner._pty_worktree_name(same_dir) is None


@_POSIX_ONLY
async def test_spawn_pty_worktree_passes_flag_and_resume_reuses_name(
    runner_config, monkeypatch
) -> None:
    """A worktree pty spawn passes --worktree, and its resume reuses the SAME name.

    The name derives from the instance_id, which a resume revives — so
    `claude --continue --worktree <name>` restores the conversation in the same
    worktree (claude reuses an existing name; empirically verified).
    """
    runner, _ = _pty_runner(runner_config)
    seen: list[list[str]] = []
    seen_state_dir: list[Path] = []
    real = BridgeLaunch._popen_keeper

    def _capture(self, cwd, sidecar, bridge_argv, screen_sidecar=None, *, state_dir):
        seen.append(list(bridge_argv))
        seen_state_dir.append(state_dir)
        return real(self, cwd, sidecar, bridge_argv, screen_sidecar, state_dir=state_dir)

    monkeypatch.setattr(BridgeLaunch, "_popen_keeper", _capture)
    pty = await runner.spawn("alpha", resume_mode="pty", spawn_mode="worktree")
    assert pty.status is InstanceStatus.RUNNING
    # The spawn threads the CONFIG state_dir (not the log dir, #1486) so a `deps install`'d
    # pyte resolves against `<state_dir>/deps` in the keeper.
    assert seen_state_dir[-1] == runner._config.state_dir
    first = seen[-1]
    i = first.index("--worktree")
    expected = f"clauster-{pty.instance_id[:8]}"
    assert first[i + 1] == expected

    await runner.stop(pty.instance_id)
    resumed = await runner.resume(pty.instance_id)
    try:
        second = seen[-1]
        j = second.index("--worktree")
        assert second[j + 1] == expected  # same identity -> same worktree
        assert "--continue" in second
    finally:
        await runner.stop(resumed.instance_id)


# ----- worktree identity across a keeper-only reattach (#1241) ----------------------


def test_pty_worktree_name_prefers_an_explicit_name() -> None:
    # #1241: a session rediscovered from its keeper sidecar is carded under a FRESH
    # instance_id, so deriving the name from that id names a worktree that isn't on disk.
    # The explicit name recovered from the sidecar wins; the mode gate still applies.
    from clauster.models import RemoteControlInstance

    wt = RemoteControlInstance(
        project="alpha", label="alpha", spawn_mode="worktree", worktree_name="clauster-deadbeef"
    )
    assert SessionRunner._pty_worktree_name(wt) == "clauster-deadbeef"
    assert wt.worktree_name != f"clauster-{wt.instance_id[:8]}", "fixture must not be derivable"
    same_dir = RemoteControlInstance(
        project="alpha", label="alpha", spawn_mode="same-dir", worktree_name="clauster-deadbeef"
    )
    assert SessionRunner._pty_worktree_name(same_dir) is None


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        "",
        "clauster-DEADBEEF",  # uppercase: not a shape we mint
        "clauster-abcd123",  # 7 chars
        "clauster-abcd12345",  # 9 chars
        "clauster-abcd1234/../../etc",  # traversal past the worktrees dir
        "../clauster-abcd1234",
        "--force",  # flag-looking token
        "worktree-abcd1234",
        "clauster-abcd1234\n",  # trailing newline: the case where \Z beats $ ($ would match)
        "clauster-abcd1234\x00",  # embedded NUL from a corrupt sidecar
    ],
)
def test_recovered_worktree_name_rejects_anything_we_could_not_have_minted(value) -> None:
    # The value reaches `--worktree <name>` argv and the git-unlock path, and both of its
    # sources are on-disk files. Only the minting shape is accepted; everything else falls
    # back to the derived name rather than reaching a subprocess.
    assert SessionRunner._recovered_worktree_name(value) is None


def test_recovered_worktree_name_accepts_a_minted_name() -> None:
    assert SessionRunner._recovered_worktree_name("clauster-0a1b2c3d") == "clauster-0a1b2c3d"


@_POSIX_ONLY
async def test_keeper_sidecar_records_the_worktree_name(runner_config, monkeypatch) -> None:
    # The sidecar is the one artifact that outlives a Clauster restart, so it is where the
    # real `--worktree` name has to be recorded for a keeper-only reattach to recover it.
    runner, _ = _pty_runner(runner_config)
    pty = await runner.spawn("alpha", resume_mode="pty", spawn_mode="worktree")
    try:
        assert pty.bridge_debug_log_path is not None
        sidecar = SessionRunner._sidecar_path_for(pty.bridge_debug_log_path)
        info = json.loads(sidecar.read_text(encoding="utf-8"))
        assert info["worktree_name"] == f"clauster-{pty.instance_id[:8]}"
    finally:
        await runner.stop(pty.instance_id)


async def test_keeper_only_reattach_keeps_the_original_worktree_identity(
    runner_config, monkeypatch
) -> None:
    # #1241. A live keeper reattached with no row to take its identity from gets a fresh
    # instance_id, so the DERIVED worktree name stops matching the one on disk: a resume
    # would build a second worktree and orphan the original (uncommitted work + branch),
    # and stop()'s unlock (#1089) would target a path that does not exist. The name comes
    # off the sidecar instead — and is persisted, so it survives the NEXT restart too,
    # by which time the keeper may be gone.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 8888,
                "bridge_proc_start": 333.0,
                "state": "ready",
                "worktree_name": "clauster-0a1b2c3d",
            }
        )
    )
    saved = {
        "project_name": "alpha",
        "label": "alpha",
        "spawn_mode": "worktree",
        "resume_mode": "pty",
    }
    monkeypatch.setattr("clauster.runner.procutil.is_keeper_process", lambda pid: pid == 7777)
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, start=None, **k: pid == 8888
    )

    [inst] = runner._reattach_pty_from_sidecar("alpha", saved, exclude_pids=frozenset())

    assert inst.worktree_name == "clauster-0a1b2c3d"
    assert SessionRunner._pty_worktree_name(inst) == "clauster-0a1b2c3d"
    assert inst.instance_id[:8] != "0a1b2c3d", "the fresh id must not accidentally derive it"

    # It round-trips through the real store: a later restart rebuilds the row, and by then
    # the sidecar's keeper may be gone — which is exactly when the Resume happens.
    runner._instances[inst.instance_id] = inst
    store = runner.persistence.state_store()
    store.save(runner._persist_subset())
    row = store.load()[inst.instance_id]
    assert row["worktree_name"] == "clauster-0a1b2c3d"
    rebuilt = runner._stopped_from_row(inst.instance_id, row)
    assert SessionRunner._pty_worktree_name(rebuilt) == "clauster-0a1b2c3d"


@pytest.mark.parametrize("note", [None, "the screen could not be rendered"])
def test_keeper_reattach_carries_the_sidecar_note_onto_the_card(
    runner_config, monkeypatch, note
) -> None:
    # #1390, the OTHER (path, field) pair. This leg builds a RUNNING card straight from a
    # `ready` sidecar, which is exactly the state a screen-fault session promotes into with
    # `connect_url: null` — so it is a path that really can produce running-with-no-link.
    # Dropping the note here would make the advisory vanish on the next Clauster restart
    # while the missing link stayed.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 8888,
                "bridge_proc_start": 333.0,
                "state": "ready",
                "connect_url": None,
                "note": note,
            }
        )
    )
    monkeypatch.setattr("clauster.runner.procutil.is_keeper_process", lambda pid: pid == 7777)
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, start=None, **k: pid == 8888
    )

    [inst] = runner._reattach_pty_from_sidecar(
        "alpha",
        {"project_name": "alpha", "label": "alpha", "resume_mode": "pty"},
        exclude_pids=frozenset(),
    )

    assert inst.status is InstanceStatus.RUNNING  # the note never downgrades the row
    assert inst.url is None
    assert inst.notice == note  # `None` arm is the positive control: no note, no chip


async def test_pty_sidecar_reattach_stamps_the_current_boot_id(runner_config, monkeypatch) -> None:
    # #1401: the sidecar records no boot id, but the live keeper proves the current boot, so
    # the reattached instance must be STAMPED with it — otherwise the persisted row loses the
    # cross-boot defense on the next restart, on a row this method itself creates.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "alpha-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {"keeper_pid": 7777, "bridge_pid": 8888, "bridge_proc_start": 333.0, "state": "ready"}
        )
    )
    saved = {"project_name": "alpha", "label": "alpha", "resume_mode": "pty"}
    monkeypatch.setattr("clauster.runner.procutil.is_keeper_process", lambda pid: pid == 7777)
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, start=None, **k: pid == 8888
    )
    monkeypatch.setattr("clauster.runner.procutil.proc_boot_id", lambda: "live-boot-uuid")

    [inst] = runner._reattach_pty_from_sidecar("alpha", saved, exclude_pids=frozenset())

    assert inst.bridge_boot_id == "live-boot-uuid", (
        "the reattached row must carry the live boot id"
    )


@_POSIX_ONLY
async def test_resume_keeps_an_explicit_worktree_name(runner_config, monkeypatch) -> None:
    # A resume mints a new instance object and copies only the identity across. The
    # explicit name has to come with it — otherwise the very session the recovery was for
    # resumes into a NEW worktree on its first Resume, which is the harm #1241 describes.
    runner, _ = _pty_runner(runner_config)
    seen: list[list[str]] = []
    real = BridgeLaunch._popen_keeper

    def _capture(self, cwd, sidecar, bridge_argv, screen_sidecar=None, *, state_dir):
        seen.append(list(bridge_argv))
        return real(self, cwd, sidecar, bridge_argv, screen_sidecar, state_dir=state_dir)

    monkeypatch.setattr(BridgeLaunch, "_popen_keeper", _capture)
    pty = await runner.spawn("alpha", resume_mode="pty", spawn_mode="worktree")
    await runner.stop(pty.instance_id)
    # Stand in for the rediscovered card: same id, but an explicit name that its id does
    # NOT derive — exactly what `_reattach_pty_from_sidecar` produces.
    runner._instances[pty.instance_id].worktree_name = "clauster-0a1b2c3d"

    resumed = await runner.resume(pty.instance_id)
    try:
        argv = seen[-1]
        assert argv[argv.index("--worktree") + 1] == "clauster-0a1b2c3d"
        assert resumed.worktree_name == "clauster-0a1b2c3d"
    finally:
        await runner.stop(resumed.instance_id)


# ----- audited coverage gaps (2026-07 audit) ---------------------------------


def test_recover_keeper_pid_none_without_bridge_pid(runner_config) -> None:
    # runner.py 1530-1531: no bridge pid means no sidecar can be matched safely —
    # the lookup returns None instead of guessing a keeper to signal.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    assert (
        runner._recover_keeper_pid(
            "alpha", bridge_pid=None, bridge_proc_start=None, bridge_start_ticks=None
        )
        is None
    )


def test_recover_keeper_pid_skips_foreign_and_corrupt_sidecars(runner_config) -> None:
    # runner.py 1534-1535: a sidecar for a DIFFERENT bridge pid, and one that doesn't
    # parse at all, are both skipped — the recovery must never adopt another
    # bridge's keeper (that pid is what stop()/poll_once would later signal).
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        json.dumps({"keeper_pid": 7777, "bridge_pid": 1111, "bridge_proc_start": 100.0})
    )
    (runner._log_dir / "gamma-1700000000000-1.keeper.json").write_text("not json {{{")

    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=None
        )
        is None
    )


def test_recover_keeper_pid_treats_an_unfloatable_sidecar_epoch_as_absent(runner_config) -> None:
    # A sidecar is an on-disk file: `json.loads` hands back a Python int for any width, and
    # `float()` of one wider than a double raises OverflowError. That must read as "no
    # comparable epoch" (the pid-only fallback), never raise out of `rediscover`.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        json.dumps({"keeper_pid": 7777, "bridge_pid": 2222, "bridge_proc_start": 10**400})
    )
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=None
        )
        == 7777
    )


def test_recover_keeper_pid_prefers_ticks_over_a_drifted_epoch(runner_config) -> None:
    # #1399. The pointer walk recomputes its epoch with TODAY's btime while the sidecar's
    # was frozen at spawn, so a clock correction bigger than _PROC_START_TOLERANCE (2.0s;
    # a 4s spread was measured on the dogfood host) made a live keeper fail to match its
    # own bridge. The keeper pid was then lost, and stop() never cleaned up its tree.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 2222,
                "bridge_proc_start": 100.0,
                "bridge_start_ticks": 770579,
            }
        )
    )
    # Epoch 4s adrift, ticks identical -> matched on the drift-immune half.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=104.0, bridge_start_ticks=770579
        )
        == 7777
    )
    # Ticks genuinely different -> a real PID-reuse, still rejected however close the
    # epochs are. This is the branch the exact compare buys over the 2.0s slack.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=770580
        )
        is None
    )
    # A sidecar from a pre-#1399 keeper has no ticks -> the epoch arm still decides.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=104.0, bridge_start_ticks=None
        )
        is None
    )
    # Ticks alone are NOT enough: they restart at zero each boot, so a stale sidecar that
    # survived a reboot can collide on both the bridge pid and the tick count. The epoch arm
    # rejected that for free (a reboot moves it by uptime + downtime), so the tick arm keeps
    # a coarse same-boot conjunct — without it this change would NARROW the PID-reuse
    # defense, and the recovered pid reaches `_cleanup_keeper`'s force_kill_tree.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=9_000_000.0, bridge_start_ticks=770579
        )
        is None
    )


def test_recover_keeper_pid_uses_the_boot_id_across_a_clock_step(runner_config, monkeypatch):
    # #1401: `pty_keeper` now writes the boot id into the sidecar. A clock STEP larger than
    # _DRIFT_EPOCH_TOLERANCE (a VM snapshot restore) moves the pointer-walk epoch far from the
    # sidecar's frozen one, but the keeper never restarted — a matching boot id recovers it on
    # identity where the coarse epoch conjunct would have orphaned the keeper.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 2222,
                "bridge_proc_start": 100.0,
                "bridge_start_ticks": 770579,
                "boot_id": "boot-N",
            }
        )
    )
    # Epoch ~9M adrift (well past _DRIFT_EPOCH_TOLERANCE), ticks + boot id match -> recovered.
    monkeypatch.setattr("clauster.procutil.proc_boot_id", lambda: "boot-N")
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=9_000_000.0, bridge_start_ticks=770579
        )
        == 7777
    )
    # A different live boot proves the sidecar is from an earlier boot -> rejected on identity,
    # even though pid, ticks AND epoch all match here — the case a same-count reboot inside the
    # epoch window would otherwise slip through the coarse conjunct.
    monkeypatch.setattr("clauster.procutil.proc_boot_id", lambda: "boot-N+1")
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=770579
        )
        is None
    )


def test_recover_keeper_pid_boot_match_still_needs_the_epoch_when_ticks_are_missing(
    runner_config, monkeypatch
):
    # A matching boot id proves same-BOOT, not same-PROCESS-within-the-boot. When the ticks are
    # unavailable (a transient field-22 read miss), the gate must still apply the coarse
    # `_PROC_START_TOLERANCE` epoch bound — boot id alone must never front `_cleanup_keeper`'s
    # force_kill_tree on pid+boot alone.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        # No bridge_start_ticks — the ticks-missing case.
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 2222,
                "bridge_proc_start": 100.0,
                "boot_id": "boot-N",
            }
        )
    )
    monkeypatch.setattr("clauster.procutil.proc_boot_id", lambda: "boot-N")
    # Epoch within the 2.0s bound + same boot -> recovered.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.5, bridge_start_ticks=None
        )
        == 7777
    )
    # Epoch past the 2.0s bound: same boot but NOT proven the same process -> rejected, not
    # accepted on pid+boot alone (the laxer-than-before hole this closes).
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=104.0, bridge_start_ticks=None
        )
        is None
    )


def test_recover_keeper_pid_rejects_a_pid_recycled_within_one_boot(runner_config, monkeypatch):
    # runner.py 3051->3052 (#1401): the live boot id matches AND both tick counts are present,
    # but they DIFFER — a bridge pid recycled inside a single boot. Ticks restart at zero each
    # boot, so within a boot they pin the process exactly, and the epoch is NOT consulted; the
    # keeper must not be recovered on pid+boot alone (the recovered pid reaches force_kill_tree).
    # Sits between the matching-ticks boot-id test above and the ticks-missing epoch-arm test.
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    runner._log_dir.mkdir(parents=True, exist_ok=True)
    (runner._log_dir / "gamma-1700000000000-0.keeper.json").write_text(
        json.dumps(
            {
                "keeper_pid": 7777,
                "bridge_pid": 2222,
                "bridge_proc_start": 100.0,
                "bridge_start_ticks": 770579,
                "boot_id": "boot-N",
            }
        )
    )
    monkeypatch.setattr("clauster.procutil.proc_boot_id", lambda: "boot-N")
    # Positive control: matching ticks on the same boot DO recover. This proves the sidecar is
    # found, read, and the bridge pid matches, so the `is None` below can only come from the
    # tick comparison (3051->3052), not a no-sidecar / rejected-file / pid-mismatch fall-through.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=770579
        )
        == 7777
    )
    # Same boot, epoch identical, but the ticks differ -> a within-boot pid reuse, rejected.
    assert (
        runner._recover_keeper_pid(
            "gamma", bridge_pid=2222, bridge_proc_start=100.0, bridge_start_ticks=770580
        )
        is None
    )


@_POSIX_ONLY
async def test_spawn_pty_error_surfaces_keeper_error_detail(
    runner_config, tmp_path, monkeypatch
) -> None:
    # runner.py 1637->1640: a pty spawn that lands in ERROR must copy the keeper's
    # recorded reason into error_detail — the UI shows WHY, not a bare "Error".
    from clauster.models import Project, RemoteControlInstance

    runner, _ = _pty_runner(runner_config)

    async def _noop_persist() -> None:
        pass

    class _DeadProc:
        pid = 4242

        def poll(self):  # noqa: ANN202 — mimic subprocess.Popen.poll
            return 70

    monkeypatch.setattr(runner._registry, "_persist", _noop_persist)
    monkeypatch.setattr(runner._launch, "_popen_keeper", lambda *a, **k: _DeadProc())
    monkeypatch.setattr(
        runner._spawner,
        "_await_ready_pty",
        lambda sidecar, proc: {"state": "error", "error": "openpty failed: boom"},
    )
    proj = Project(name="alpha", path=runner_config[0].projects_root / "alpha")
    inst = RemoteControlInstance(project="alpha", label="alpha", resume_mode="pty")

    out = await runner._spawn_pty(
        inst, proj, "alpha", tmp_path / "alpha.log", "default", resume=False
    )

    assert out.status is InstanceStatus.ERROR
    assert out.error_detail == "openpty failed: boom"  # the keeper's reason, surfaced


@_POSIX_ONLY
async def test_spawn_pty_error_detail_is_redacted(runner_config, tmp_path, monkeypatch) -> None:
    # Invariant 4: error_detail is rendered inline on the dashboard card, and the keeper now
    # interpolates arbitrary exception text into the sidecar `error` (pty_keeper's conpty
    # read/liveness/wait/abort reasons, #1389) — text that reaches here through no redactor.
    # A session id in it is bearer-equivalent, so this writer redacts exactly as the stderr-tail
    # writer beside it does.
    from clauster.models import Project, RemoteControlInstance

    runner, _ = _pty_runner(runner_config)

    async def _noop_persist() -> None:
        pass

    class _DeadProc:
        pid = 4242

        def poll(self):  # noqa: ANN202 — mimic subprocess.Popen.poll
            return 73

    leaky = "conpty read failed: broke at https://claude.ai/code/session_01LEAKAAAAAAAAAAAAAA"
    monkeypatch.setattr(runner._registry, "_persist", _noop_persist)
    monkeypatch.setattr(runner._launch, "_popen_keeper", lambda *a, **k: _DeadProc())
    monkeypatch.setattr(
        runner._spawner,
        "_await_ready_pty",
        lambda sidecar, proc: {"state": "error", "error": leaky},
    )
    proj = Project(name="alpha", path=runner_config[0].projects_root / "alpha")
    inst = RemoteControlInstance(project="alpha", label="alpha", resume_mode="pty")

    out = await runner._spawn_pty(
        inst, proj, "alpha", tmp_path / "alpha.log", "default", resume=False
    )

    detail = out.error_detail or ""
    assert "session_01LEAKAAAAAAAAAAAAAA" not in detail  # the bearer-equivalent id is gone
    assert "session_<redacted>" in detail  # ... masked, not dropped
    assert "conpty read failed" in detail  # ... and the operator still gets the reason


@_POSIX_ONLY
async def test_spawn_pty_error_detail_absent_stays_none(
    runner_config, tmp_path, monkeypatch
) -> None:
    # The keeper records `error: null` for a state it has no reason for. Redacting must not
    # turn that absence into the string "None" on the card.
    from clauster.models import Project, RemoteControlInstance

    runner, _ = _pty_runner(runner_config)

    async def _noop_persist() -> None:
        pass

    class _DeadProc:
        pid = 4242

        def poll(self):  # noqa: ANN202 — mimic subprocess.Popen.poll
            return 70

    monkeypatch.setattr(runner._registry, "_persist", _noop_persist)
    monkeypatch.setattr(runner._launch, "_popen_keeper", lambda *a, **k: _DeadProc())
    monkeypatch.setattr(
        runner._spawner,
        "_await_ready_pty",
        lambda sidecar, proc: {"state": "error", "error": None},
    )
    proj = Project(name="alpha", path=runner_config[0].projects_root / "alpha")
    inst = RemoteControlInstance(project="alpha", label="alpha", resume_mode="pty")

    out = await runner._spawn_pty(
        inst, proj, "alpha", tmp_path / "alpha.log", "default", resume=False
    )

    assert out.status is InstanceStatus.ERROR
    assert out.error_detail is None
