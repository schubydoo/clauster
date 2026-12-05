"""Tests for the headless write CLI commands (#775, Slice B).

Each command is driven through ``clauster.__main__.main`` (so the argparse wiring
and dispatch arms are covered) with a fake engine swapped into ``cli_write`` — the
facade itself is tested in ``test_engine.py``, so here we assert the command layer:
argument plumbing (mode/spawn-mode/permission-mode/name/trust, and the removed
``--sandbox``, which still parses but only warns), the status
line vs ``--json`` output, the created-vs-already-running branch, warnings, and the
error → exit-code mapping (unknown/untrusted/bad-option → 2, capacity/failure → 1).
"""

from __future__ import annotations

import json

import pytest

from clauster import cli_write
from clauster.__main__ import main
from clauster.config import LEGACY_SANDBOX_VALUES, SANDBOX_REMOVED_NOTE
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.runner import (
    BridgeFolderUnanswered,
    CapacityExceeded,
    InvalidSpawnOption,
    NotTrusted,
    PermissionModeNotAllowed,
    SpawnError,
    SpawnOutcome,
    UnknownProject,
)


class _FakeEngine:
    """Stand-in for ClausterEngine — canned outcome/behaviour set per test."""

    def bridge_id_candidates(self, identity: str) -> list[str]:
        """Ambiguous-prefix candidates (#1099); empty unless a test sets ``candidates``."""
        return list(self.candidates)

    def bridge_id_ambiguity(self, identity: str) -> tuple[list[str], str | None]:
        """``(candidates, kind)`` (#1099/#1150); ``kind`` defaults to a prefix ambiguity."""
        cands = list(self.candidates)
        return cands, (self.candidates_kind if cands else None)

    candidates: list[str] = []
    candidates_kind: str | None = "prefix"

    outcome: SpawnOutcome | None = None
    stop_result: RemoteControlInstance | None = None
    raise_on_start: Exception | None = None
    raise_on_stop: Exception | None = None

    def __init__(self, config, *, runner=None) -> None:
        type(self).hydrated = 0
        type(self).start_kw = {}

    def __enter__(self) -> _FakeEngine:
        return self

    def __exit__(self, *exc) -> None:
        return None

    async def hydrate(self) -> None:
        type(self).hydrated += 1

    async def start(self, project, **kw):
        type(self).start_project = project
        type(self).start_kw = kw
        if type(self).raise_on_start is not None:
            raise type(self).raise_on_start
        return type(self).outcome

    async def stop(self, identity):
        type(self).stop_identity = identity
        if type(self).raise_on_stop is not None:
            raise type(self).raise_on_stop
        return type(self).stop_result


@pytest.fixture
def cfg(write_config) -> str:
    return str(write_config(""))


@pytest.fixture(autouse=True)
def _fake_engine(monkeypatch):
    _FakeEngine.outcome = None
    _FakeEngine.stop_result = None
    _FakeEngine.raise_on_start = None
    _FakeEngine.raise_on_stop = None
    monkeypatch.setattr(cli_write, "ClausterEngine", _FakeEngine)


def _inst(iid: str = "abc1234567", **kw) -> RemoteControlInstance:
    return RemoteControlInstance(
        instance_id=iid, project=kw.pop("project", "alpha"), label="lbl", **kw
    )


# -- start ---------------------------------------------------------------------


def test_start_forwards_all_options_and_hydrates_first(cfg, capsys):
    inst = _inst(status=InstanceStatus.RUNNING, resume_mode="pty")
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True)
    rc = main(
        [
            "start",
            "-c",
            cfg,
            "alpha",
            "--mode",
            "pty",
            "--spawn-mode",
            "worktree",
            "--permission-mode",
            "plan",
            "--name",
            "mybridge",
            "--sandbox",
            "on",
            "--trust",
        ]
    )
    assert rc == 0
    assert _FakeEngine.hydrated == 1  # read-only reattach ran before the spawn
    assert _FakeEngine.start_project == "alpha"
    assert _FakeEngine.start_kw == {
        "spawn_mode": "worktree",
        "permission_mode": "plan",
        "resume_mode": "pty",
        "custom_name": "mybridge",
        "trust": True,
    }
    captured = capsys.readouterr()
    out = captured.out
    assert "started" in out and "abc1234" in out and "mode=pty" in out and "running" in out
    # `--sandbox` is removed: it still parses but is NOT forwarded (asserted above), and the
    # operator is told why on stderr.
    assert f"warning: --sandbox: {SANDBOX_REMOVED_NOTE}" in captured.err


def test_start_defaults_pass_none_through(cfg):
    _FakeEngine.outcome = SpawnOutcome(instance=_inst(), created=True)
    assert main(["start", "-c", cfg, "alpha"]) == 0
    assert _FakeEngine.start_kw == {
        "spawn_mode": None,
        "permission_mode": None,
        "resume_mode": None,
        "custom_name": None,
        "trust": False,
    }


@pytest.mark.parametrize("value", LEGACY_SANDBOX_VALUES)
def test_start_removed_sandbox_option_parses_and_warns(cfg, capsys, value):
    # Every value an old script could pass still parses, and each one is ignored with a
    # warning, even when the start itself then fails (the warning comes first).
    _FakeEngine.raise_on_start = UnknownProject("no such project")
    assert main(["start", "-c", cfg, "alpha", "--sandbox", value]) == 2
    assert "sandbox" not in _FakeEngine.start_kw
    err = capsys.readouterr().err
    assert f"warning: --sandbox: {SANDBOX_REMOVED_NOTE}" in err
    assert "sandbox.enabled" in err


def test_start_without_sandbox_prints_no_sandbox_warning(cfg, capsys):
    _FakeEngine.outcome = SpawnOutcome(instance=_inst(), created=True)
    assert main(["start", "-c", cfg, "alpha"]) == 0
    assert "sandbox" not in capsys.readouterr().err


def test_start_json(cfg, capsys):
    inst = _inst(status=InstanceStatus.RUNNING)
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True, warnings=["w1"])
    assert main(["start", "-c", cfg, "alpha", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["instance_id"] == "abc1234567"
    assert data["created"] is True and data["warnings"] == ["w1"]


def test_start_already_running_reports_reason(cfg, capsys):
    inst = _inst(status=InstanceStatus.RUNNING)
    _FakeEngine.outcome = SpawnOutcome(
        instance=inst, created=False, reason="a standard bridge is already live"
    )
    assert main(["start", "-c", cfg, "alpha"]) == 0
    out = capsys.readouterr().out
    assert "already running" in out and "a standard bridge is already live" in out


def test_start_surfaces_warnings_on_stderr(cfg, capsys):
    inst = _inst(status=InstanceStatus.RUNNING)
    _FakeEngine.outcome = SpawnOutcome(
        instance=inst, created=True, warnings=["no worktree — risky"]
    )
    assert main(["start", "-c", cfg, "alpha"]) == 0
    assert "no worktree — risky" in capsys.readouterr().err


def test_start_ending_in_error_exits_1_with_the_reason_on_stderr(cfg, capsys):
    # TASK-515: the row exists, so spawn raised nothing, but the bridge did not start.
    inst = _inst(status=InstanceStatus.ERROR, error_detail="not logged in\n  run claude login")
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True, warnings=["w1"])
    assert main(["start", "-c", cfg, "alpha"]) == 1
    captured = capsys.readouterr()
    assert "failed to start abc12345 (alpha)" in captured.out and "started" not in captured.out
    assert "w1" in captured.err
    assert "bridge abc12345 (alpha) failed to start: not logged in run claude login" in (
        captured.err
    )
    assert "clauster logs" not in captured.err  # this row has no log to point at


def test_start_failure_names_the_log_only_when_it_has_content(cfg, capsys, tmp_path):
    log = tmp_path / "bridge.log"
    inst = _inst(status=InstanceStatus.ERROR, error_detail="x", bridge_debug_log_path=log)
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True)

    assert main(["start", "-c", cfg, "alpha"]) == 1  # the file does not exist
    assert "clauster logs" not in capsys.readouterr().err
    log.write_bytes(b"")
    assert main(["start", "-c", cfg, "alpha"]) == 1  # the file is empty
    assert "clauster logs" not in capsys.readouterr().err
    log.write_bytes(b"a line\n")
    assert main(["start", "-c", cfg, "alpha"]) == 1
    assert "read its log with: clauster logs abc12345" in capsys.readouterr().err


def test_start_failure_log_hint_reads_the_raw_log_first(cfg, capsys, tmp_path):
    # The same order as ClausterEngine.bridge_log_path, which `clauster logs` reads.
    raw, public = tmp_path / "raw.log", tmp_path / "public.log"
    raw.write_bytes(b"")
    public.write_bytes(b"a line\n")
    inst = _inst(
        status=InstanceStatus.ERROR,
        error_detail="x",
        bridge_raw_log_path=raw,
        bridge_debug_log_path=public,
    )
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True)
    assert main(["start", "-c", cfg, "alpha"]) == 1
    assert "clauster logs" not in capsys.readouterr().err
    raw.write_bytes(b"a raw line\n")
    assert main(["start", "-c", cfg, "alpha"]) == 1
    assert "clauster logs abc12345" in capsys.readouterr().err


def test_start_json_ending_in_error_keeps_its_shape_and_exits_1(cfg, capsys):
    ok = _inst(status=InstanceStatus.RUNNING)
    _FakeEngine.outcome = SpawnOutcome(instance=ok, created=True)
    assert main(["start", "-c", cfg, "alpha", "--json"]) == 0
    ok_captured = capsys.readouterr()
    assert ok_captured.err == ""
    ok_keys = set(json.loads(ok_captured.out))

    inst = _inst(status=InstanceStatus.ERROR, error_detail="not logged in")
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=True)
    assert main(["start", "-c", cfg, "alpha", "--json"]) == 1
    captured = capsys.readouterr()
    data = json.loads(captured.out)  # stdout stays one parseable JSON document
    assert set(data) == ok_keys
    assert data["status"] == "error" and data["error_detail"] == "not logged in"
    assert "failed to start: not logged in" in captured.err


def test_start_ending_in_error_without_a_detail_still_says_so(cfg, capsys):
    # A launch OSError leaves ERROR with no captured detail.
    _FakeEngine.outcome = SpawnOutcome(instance=_inst(status=InstanceStatus.ERROR), created=True)
    assert main(["start", "-c", cfg, "alpha"]) == 1
    assert "failed to start: no reason was captured" in capsys.readouterr().err


@pytest.mark.parametrize("status", [InstanceStatus.STARTING, InstanceStatus.RUNNING])
def test_start_that_has_not_failed_still_exits_0(cfg, capsys, status):
    # A slow bridge stays STARTING and the poll loop promotes it: that is not a failure.
    _FakeEngine.outcome = SpawnOutcome(instance=_inst(status=status), created=True)
    assert main(["start", "-c", cfg, "alpha"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("started ") and "failed" not in captured.err


def test_start_handing_back_an_existing_row_is_not_a_failed_start(cfg, capsys):
    # Nothing launched in this call, so the row's state is not this call's failure.
    inst = _inst(status=InstanceStatus.ERROR)
    _FakeEngine.outcome = SpawnOutcome(instance=inst, created=False, reason="already live")
    assert main(["start", "-c", cfg, "alpha"]) == 0
    assert "already running" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("exc", "code", "needle"),
    [
        (NotTrusted("directory not trusted: /p/alpha."), 2, "--trust"),
        (UnknownProject("no such project: alpha"), 2, "no such project"),
        (InvalidSpawnOption("invalid spawn_mode 'x'"), 2, "invalid spawn_mode"),
        (PermissionModeNotAllowed("bypass not allowed"), 2, "bypass not allowed"),
        (CapacityExceeded("too many bridges"), 1, "could not start"),
        (SpawnError("bridge died on launch"), 1, "could not start"),
    ],
)
def test_start_error_exit_codes(cfg, capsys, exc, code, needle):
    _FakeEngine.raise_on_start = exc
    assert main(["start", "-c", cfg, "alpha"]) == code
    assert needle in capsys.readouterr().err


# -- stop ----------------------------------------------------------------------


def test_stop_reports_stopped_instance(cfg, capsys):
    _FakeEngine.stop_result = _inst(status=InstanceStatus.STOPPED)
    assert main(["stop", "-c", cfg, "abc1234567"]) == 0
    assert _FakeEngine.hydrated == 1 and _FakeEngine.stop_identity == "abc1234567"
    assert "stopped abc1234" in capsys.readouterr().out


def test_stop_json(cfg, capsys):
    _FakeEngine.stop_result = _inst(status=InstanceStatus.STOPPED)
    assert main(["stop", "-c", cfg, "abc1234567", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["instance_id"] == "abc1234567"


def test_stop_names_the_candidates_for_an_ambiguous_prefix(cfg, capsys):
    # Without this the operator reads "no managed instance" for an id that names several
    # REAL bridges, with no hint to type more characters (#1099).
    _FakeEngine.stop_result = None
    _FakeEngine.candidates = ["f2c456fd-aaaa", "f2c456fd-bbbb"]
    try:
        assert main(["stop", "-c", cfg, "f2c456fd"]) == 2
        err = capsys.readouterr().err
        assert "ambiguous" in err
        assert "f2c456fd-aaaa" in err and "f2c456fd-bbbb" in err
        assert "no managed instance" not in err, "the misleading not-found wording remained"
    finally:
        _FakeEngine.candidates = []


def test_stop_hint_for_an_ambiguous_project_name_says_use_an_id(cfg, capsys):
    # #1150. A bare project name matching several instances is refused like an ambiguous
    # prefix, but the retry advice differs: a project name is a fixed string, so "use more
    # characters" would be wrong — the operator must pass an instance id. The resolver
    # reports the "project" kind so the wording is exact, not re-derived from the strings.
    _FakeEngine.stop_result = None
    _FakeEngine.candidates = ["f2c456fd-aaaa-…", "a1b2c3d4-…"]
    _FakeEngine.candidates_kind = "project"
    try:
        assert main(["stop", "-c", cfg, "myproj"]) == 2
        err = capsys.readouterr().err
        assert "ambiguous 'myproj'" in err
        assert "use an instance id directly" in err
        assert "use more characters" not in err, "prefix wording is wrong for a project name"
    finally:
        _FakeEngine.candidates = []
        _FakeEngine.candidates_kind = "prefix"


def test_stop_unknown_identity_exit_2(cfg, capsys):
    _FakeEngine.stop_result = None
    assert main(["stop", "-c", cfg, "nope"]) == 2
    assert "no managed instance" in capsys.readouterr().err


def test_stop_vanished_project_exit_2(cfg, capsys):
    _FakeEngine.raise_on_stop = UnknownProject("project alpha gone")
    assert main(["stop", "-c", cfg, "abc1234567"]) == 2
    assert "project alpha gone" in capsys.readouterr().err


def test_stop_signalling_oserror_exit_1_not_traceback(cfg, capsys):
    # runner.stop() can raise OSError (signalling a dead/reused pid) — the CLI must
    # surface it and exit 1, not leak a traceback past the documented failure path.
    _FakeEngine.raise_on_stop = OSError("no such process")
    assert main(["stop", "-c", cfg, "abc1234567"]) == 1
    assert "could not stop" in capsys.readouterr().err


def test_stop_of_a_hung_project_folder_exit_1_not_traceback(cfg, capsys):
    # TASK-610: the bridge lock refuses a folder that does not answer. The CLI reports it
    # like any other stop that was tried and could not finish.
    _FakeEngine.raise_on_stop = BridgeFolderUnanswered("the folder of 'alpha' did not answer")
    assert main(["stop", "-c", cfg, "abc1234567"]) == 1
    err = capsys.readouterr().err
    assert "could not stop" in err and "did not answer" in err
