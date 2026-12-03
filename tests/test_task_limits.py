"""Task-limit counters: cgroup reads, the crash reason, the poll wiring, and doctor."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clauster import bridge_scope, ops, task_limits
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.record_facade import RecordFacade
from clauster.runner import SessionRunner


@pytest.fixture
def roots(monkeypatch, tmp_path):
    cgroup = tmp_path / "cg"
    proc = tmp_path / "proc"
    cgroup.mkdir()
    proc.mkdir()
    monkeypatch.setattr(task_limits, "_CGROUP_ROOT", cgroup)
    monkeypatch.setattr(task_limits, "_PROC_ROOT", proc)
    return cgroup, proc


def _group(root, relative, refused):
    path = root / relative
    path.mkdir(parents=True, exist_ok=True)
    (path / "pids.events").write_text(f"max {refused}\n", encoding="ascii")
    return path


def _process(proc, pid, relative):
    (proc / str(pid)).mkdir()
    (proc / str(pid) / "cgroup").write_text(f"0::/{relative}\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("max 7\n", 7), ("max 0\n", 0), ("other 3\n", None), ("max x\n", None), ("", None)],
)
def test_refused_forks_parses_the_counter(tmp_path, text, expected):
    (tmp_path / "pids.events").write_text(text, encoding="ascii")
    assert task_limits.refused_forks(tmp_path) == expected


def test_refused_forks_missing_file(tmp_path):
    assert task_limits.refused_forks(tmp_path) is None


def test_refused_forks_undecodable_file(tmp_path):
    (tmp_path / "pids.events").write_bytes(b"max \xff\n")
    assert task_limits.refused_forks(tmp_path) is None


@pytest.mark.parametrize("relative", ["", "no/leading/slash", "/a/../../etc", "/.."])
def test_cgroup_path_refuses_a_path_outside_the_root(relative):
    assert task_limits.cgroup_path(relative) is None


def test_cgroup_of_reads_the_v2_line(roots):
    cgroup, proc = roots
    (proc / "5").mkdir()
    (proc / "5" / "cgroup").write_text("1:name=x:/old\n0::/a/b\n", encoding="utf-8")
    assert task_limits.cgroup_of(5) == cgroup / "a" / "b"


def test_cgroup_of_without_a_v2_line_or_process(roots):
    _cgroup, proc = roots
    (proc / "6").mkdir()
    (proc / "6" / "cgroup").write_text("1:name=x:/old\n", encoding="utf-8")
    assert task_limits.cgroup_of(6) is None
    assert task_limits.cgroup_of(7) is None


def test_snapshot_records_own_and_parent(roots):
    cgroup, proc = roots
    _group(cgroup, "slice", 4)
    path = _group(cgroup, "slice/scope", 1)
    _process(proc, 9, "slice/scope")
    assert task_limits.snapshot(9) == task_limits.TaskEventCount(9, path, 1, 4)


def test_snapshot_without_data(roots):
    cgroup, proc = roots
    (cgroup / "bare").mkdir()
    _process(proc, 9, "bare")
    assert task_limits.snapshot(9) is None
    assert task_limits.snapshot(10) is None


def test_crash_note_when_the_own_counter_rose(roots):
    cgroup, _proc = roots
    path = _group(cgroup, "s/own", 5)
    base = task_limits.TaskEventCount(1, path, 2, None)
    note = task_limits.crash_note(base)
    assert note is not None and "refused 3 new process or thread starts" in note
    assert "likely" in note


def test_crash_note_singular(roots):
    cgroup, _proc = roots
    path = _group(cgroup, "s/own", 3)
    note = task_limits.crash_note(task_limits.TaskEventCount(1, path, 2, None))
    assert note is not None and "thread start shortly" in note


@pytest.mark.parametrize("now", [2, 1])
def test_crash_note_silent_without_a_rise(roots, now):
    cgroup, _proc = roots
    path = _group(cgroup, "s/own", now)
    assert task_limits.crash_note(task_limits.TaskEventCount(1, path, 2, None)) is None


def test_crash_note_uses_the_parent_when_the_scope_is_gone(roots):
    cgroup, _proc = roots
    _group(cgroup, "slice", 6)
    gone = cgroup / "slice" / "gone.scope"
    note = task_limits.crash_note(task_limits.TaskEventCount(1, gone, 0, 4))
    assert note is not None and "refused 2 new" in note
    assert "possible cause" in note and "likely" not in note


def test_crash_note_no_evidence_when_scope_and_baseline_are_gone(roots):
    cgroup, _proc = roots
    _group(cgroup, "slice", 6)
    gone = cgroup / "slice" / "gone.scope"
    assert task_limits.crash_note(task_limits.TaskEventCount(1, gone, 0, None)) is None


def test_crash_note_no_evidence_when_the_parent_is_unreadable(roots):
    cgroup, _proc = roots
    gone = cgroup / "missing" / "gone.scope"
    assert task_limits.crash_note(task_limits.TaskEventCount(1, gone, 0, 4)) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX uid")
def test_bridge_slice_refused_reads_the_user_slice(roots, monkeypatch):
    cgroup, _proc = roots
    monkeypatch.setattr(bridge_scope, "_uid", lambda: 1000)
    _group(
        cgroup,
        f"user.slice/user-1000.slice/user@1000.service/{bridge_scope.BRIDGE_SLICE}",
        8,
    )
    assert task_limits.bridge_slice_refused() == 8


def _crashing(runner_config, monkeypatch, pid=4242):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.RUNNING)
    inst.bridge_pid = pid
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr("clauster.runner.procutil.reap_if_exited", lambda *a, **k: None)
    monkeypatch.setattr("clauster.poll_loop.inspector.list_working_sessions", lambda *a, **k: [])
    monkeypatch.setattr(runner._record, "_emit_lifecycle", lambda *a, **k: None)
    return runner, inst


def _live(monkeypatch, value):
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: value)


async def test_poll_records_the_reason_when_a_limit_was_hit(runner_config, monkeypatch, roots):
    cgroup, proc = roots
    runner, inst = _crashing(runner_config, monkeypatch)
    path = _group(cgroup, "svc", 10)
    _process(proc, inst.bridge_pid, "svc")
    _live(monkeypatch, True)
    await runner.poll_once()
    assert inst.task_limit_note is None
    _group(cgroup, "svc", 13)
    assert path.exists()
    _live(monkeypatch, False)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert inst.task_limit_note is not None and "refused 3" in inst.task_limit_note


async def test_poll_records_no_reason_without_a_rise(runner_config, monkeypatch, roots):
    cgroup, proc = roots
    runner, inst = _crashing(runner_config, monkeypatch)
    _group(cgroup, "svc", 10)
    _process(proc, inst.bridge_pid, "svc")
    _live(monkeypatch, True)
    await runner.poll_once()
    _live(monkeypatch, False)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert inst.task_limit_note is None


async def test_poll_ignores_a_baseline_of_another_pid(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst = _crashing(runner_config, monkeypatch)
    path = _group(cgroup, "svc", 13)
    runner._poll_loop._task_counts[inst.instance_id] = task_limits.TaskEventCount(1, path, 0, None)
    _live(monkeypatch, False)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert inst.task_limit_note is None


async def test_second_crash_without_evidence_clears_the_old_note(
    runner_config, monkeypatch, roots
):
    runner, inst = _crashing(runner_config, monkeypatch)
    inst.task_limit_note = "A task limit refused 3 from an earlier process."
    _live(monkeypatch, False)
    await runner.poll_once()
    assert inst.status is InstanceStatus.CRASHED
    assert inst.task_limit_note is None


async def test_poll_drops_a_baseline_it_can_no_longer_read(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst = _crashing(runner_config, monkeypatch)
    path = _group(cgroup, "svc", 13)
    counts = runner._poll_loop._task_counts
    counts[inst.instance_id] = task_limits.TaskEventCount(inst.bridge_pid, path, 0, None)
    _live(monkeypatch, True)
    await runner.poll_once()  # no /proc entry for this pid, so no fresh baseline
    assert inst.instance_id not in counts


async def test_poll_prunes_baselines_of_removed_rows(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, _inst = _crashing(runner_config, monkeypatch)
    path = _group(cgroup, "svc", 1)
    counts = runner._poll_loop._task_counts
    counts["gone"] = task_limits.TaskEventCount(1, path, 0, None)
    _live(monkeypatch, True)
    await runner.poll_once()
    assert "gone" not in counts


async def test_observing_poll_takes_no_baseline(runner_config, monkeypatch, roots):
    cgroup, proc = roots
    runner, inst = _crashing(runner_config, monkeypatch)
    _group(cgroup, "svc", 1)
    _process(proc, inst.bridge_pid, "svc")
    _live(monkeypatch, True)
    await runner.poll_once(side_effects=False)
    assert runner._poll_loop._task_counts == {}


def test_crash_notification_carries_the_reason():
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.CRASHED)
    _title, plain = RecordFacade._notify_message("crash", inst)
    assert "likely" not in plain
    inst.task_limit_note = "A task limit refused 1 new process. This is the likely cause."
    _title, body = RecordFacade._notify_message("crash", inst)
    assert body.endswith(inst.task_limit_note)


def _systemctl(monkeypatch, stdout="", returncode=0, present=True, error=None):
    monkeypatch.setattr(
        ops.shutil, "which", lambda name: "/usr/bin/systemctl" if present else None
    )

    def _run(*_args, **_kwargs):
        if error is not None:
            raise error
        return subprocess.CompletedProcess([], returncode, stdout, "")

    monkeypatch.setattr(ops.subprocess, "run", _run)


def _props(cgroup="/svc", current="650", limit="76640", state="loaded"):
    return f"LoadState={state}\nControlGroup={cgroup}\nTasksCurrent={current}\nTasksMax={limit}\n"


def test_service_tasks_none_without_systemctl(tmp_path, monkeypatch):
    _systemctl(monkeypatch, present=False)
    assert ops._check_service_tasks(state_dir=tmp_path) is None


def test_service_tasks_none_on_query_error(tmp_path, monkeypatch):
    _systemctl(monkeypatch, error=OSError("no"))
    assert ops._check_service_tasks(state_dir=tmp_path) is None


def test_service_tasks_none_on_failed_query(tmp_path, monkeypatch):
    _systemctl(monkeypatch, returncode=1)
    assert ops._check_service_tasks(state_dir=tmp_path) is None


def test_service_tasks_none_when_not_loaded(tmp_path, monkeypatch):
    _systemctl(monkeypatch, _props(state="not-found"))
    assert ops._check_service_tasks(state_dir=tmp_path) is None


def test_service_tasks_ok_with_no_refusals(tmp_path, monkeypatch, roots):
    cgroup, _proc = roots
    _group(cgroup, "svc", 0)
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=tmp_path)
    assert check is not None and check.status == ops.OK
    assert "650 tasks, limit 76640" in check.detail
    assert "no refused" in check.detail


def test_service_tasks_warns_on_refusals(tmp_path, monkeypatch, roots):
    cgroup, _proc = roots
    _group(cgroup, "svc", 430)
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=tmp_path)
    assert check is not None and check.status == ops.WARN
    assert "refused 430" in check.detail and "can be old" in check.detail


def test_service_tasks_without_a_counter_makes_no_claim(tmp_path, monkeypatch, roots):
    _systemctl(monkeypatch, _props(cgroup=""))
    check = ops._check_service_tasks(state_dir=tmp_path)
    assert check is not None and check.status == ops.OK
    assert "refused" not in check.detail


@pytest.mark.parametrize("limit", ["infinity", "18446744073709551615"])
def test_service_tasks_no_limit_and_unknown_count(tmp_path, monkeypatch, roots, limit):
    _systemctl(monkeypatch, _props(current="[not set]", limit=limit))
    check = ops._check_service_tasks(state_dir=tmp_path)
    assert check is not None and "unknown tasks, limit no limit" in check.detail


def test_doctor_bridge_check_warns_on_slice_refusals(tmp_path, monkeypatch):
    from clauster.config import ClausterConfig

    support = bridge_scope.ScopeSupport(True, "ok", "/e", "/s", "/run/user/1")
    monkeypatch.setattr(bridge_scope, "probe_scope_support", lambda: support)
    monkeypatch.setattr(ops.claude_cli, "resolve_binary", lambda _b: "/opt/claude")
    monkeypatch.setattr(task_limits, "bridge_slice_refused", lambda: 3)
    monkeypatch.setattr(bridge_scope, "_uid", lambda: 1000)
    config = ClausterConfig(
        projects_root=tmp_path,
        state_dir=tmp_path / "state",
        instance_defaults={"bridge_task_limit": 30000},
    )
    check = ops._check_bridge_task_limit(config)
    assert check is not None and check.status == ops.WARN and "refused 3" in check.detail


def test_doctor_output_includes_service_tasks(write_config, tmp_path, monkeypatch):
    check = ops.Check("service tasks", ops.OK, "x")
    seen: list = []

    def _service_tasks(**kw):
        seen.append(kw)
        return check

    monkeypatch.setattr(ops, "_check_service_tasks", _service_tasks)
    path = tmp_path / "clauster.yml"
    (tmp_path / "projects").mkdir()
    path.write_text(
        f"schema_version: 1\nprojects_root: {(tmp_path / 'projects').as_posix()}\n"
        f"state_dir: {(tmp_path / 'state').as_posix()}\n",
        encoding="utf-8",
    )
    checks, _ok = ops.run_doctor(path)
    assert check in checks
    # The check reads the baseline from the configured state_dir, where the service writes it.
    assert [Path(kw["state_dir"]).resolve() for kw in seen] == [(tmp_path / "state").resolve()]


async def test_adopted_process_does_not_inherit_the_old_crash_note(
    runner_config, monkeypatch, roots
):
    cgroup, proc = roots
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    project = next(iter(runner._discovered()))
    inst = RemoteControlInstance(project=project, label=project, status=InstanceStatus.RUNNING)
    inst.bridge_pid = 4242
    runner._instances[inst.instance_id] = inst
    iid = inst.instance_id
    _group(cgroup, "svc", 10)
    _process(proc, 4242, "svc")
    notes = []
    monkeypatch.setattr(
        runner._record,
        "_emit_lifecycle",
        lambda event, row: notes.append(row.task_limit_note) if event == "crash" else None,
    )
    monkeypatch.setattr("clauster.runner.procutil.reap_if_exited", lambda *a, **k: None)
    monkeypatch.setattr("clauster.poll_loop.inspector.list_working_sessions", lambda *a, **k: [])
    saved: dict = {}

    async def _refresh():
        runner._registry._persisted.clear()
        if saved:
            runner._registry._persisted[iid] = dict(saved)
        return True

    monkeypatch.setattr(runner._registry, "_refresh_persisted", _refresh)
    _live(monkeypatch, True)
    await runner.poll_once()
    _group(cgroup, "svc", 13)
    _live(monkeypatch, False)
    await runner.poll_once()
    assert inst.task_limit_note is not None

    # Another clauster process resumed the row as pid 5555, which stays alive.
    saved.update(project_name=project, bridge_pid=5555, bridge_proc_start=1.0)
    monkeypatch.setattr(
        "clauster.runner.procutil.is_live_bridge", lambda pid, *_a, **_k: pid == 5555
    )
    await runner.poll_once()
    assert runner._instances[iid] is inst and inst.bridge_pid == 5555
    assert inst.status is not InstanceStatus.CRASHED
    assert inst.task_limit_note is None


# ----- TASK-587: the baseline that Clauster stores at a clean stop --------------------------

_NOW = datetime(2026, 12, 3, 10, 15, tzinfo=UTC)
_LATER = datetime(2026, 12, 3, 12, 30, tzinfo=UTC)
# conftest stubs `own_cgroups` for every test so the suite stays off the host's real cgroups.
# Keep the real one for the tests below that exercise it with fake roots.
_REAL_OWN_CGROUPS = task_limits.own_cgroups
_needs_flock = pytest.mark.skipif(sys.platform == "win32", reason="flock is POSIX only")


def _boot(proc, boot_id="boot-a"):
    path = proc / "sys" / "kernel" / "random"
    path.mkdir(parents=True, exist_ok=True)
    (path / "boot_id").write_text(f"{boot_id}\n", encoding="ascii")


def _state(tmp_path):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return state


def _record(state, cgroups, now=_NOW):
    task_limits.record_baselines(state, cgroups, now=now)


def test_baseline_round_trip(tmp_path, roots):
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 430)
    state = _state(tmp_path)
    _record(state, [svc, cgroup / "missing"])
    assert task_limits.baseline_for(state, svc) == task_limits.Baseline(430, _NOW)
    assert task_limits.baseline_for(state, cgroup / "missing") is None


def test_no_baseline_without_a_readable_cgroup(tmp_path, roots):
    cgroup, proc = roots
    _boot(proc, boot_id="")
    svc = _group(cgroup, "svc", 4)
    state = _state(tmp_path)
    _record(state, [svc, cgroup / "missing"])
    assert not (state / task_limits.BASELINE_FILE).exists()


def test_recreated_cgroup_has_no_baseline(tmp_path, roots):
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 430)
    state = _state(tmp_path)
    _record(state, [svc])
    svc.rename(cgroup / "old")  # the old folder keeps its inode, so the new one differs
    _group(cgroup, "svc", 430)
    assert task_limits.baseline_for(state, svc) is None


def test_baseline_from_another_boot_is_ignored(tmp_path, roots):
    cgroup, proc = roots
    _boot(proc, "boot-a")
    svc = _group(cgroup, "svc", 430)
    state = _state(tmp_path)
    _record(state, [svc])
    _boot(proc, "boot-b")
    assert task_limits.baseline_for(state, svc) is None


_TAKEN = '"taken_at": "2026-12-03T10:15:00+00:00"'


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[" * 100_000,
        "[]",
        '{"KEY": 3}',
        '{"KEY": {"count": "3", "identity": "ID", ' + _TAKEN + "}}",
        '{"KEY": {"count": true, "identity": "ID", ' + _TAKEN + "}}",
        '{"KEY": {"count": -1, "identity": "ID", ' + _TAKEN + "}}",
        '{"KEY": {"count": 3, "identity": "ID", "taken_at": 5}}',
        '{"KEY": {"count": 3, "identity": "ID", "taken_at": "yesterday"}}',
        '{"KEY": {"count": 3, ' + _TAKEN + "}}",
        '{"KEY": {"count": 3, "identity": "other", ' + _TAKEN + "}}",
    ],
)
def test_unusable_baseline_is_none(tmp_path, roots, text):
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 3)
    state = _state(tmp_path)
    identity = f"boot-a:{svc.stat().st_ino}"
    text = text.replace("KEY", svc.as_posix()).replace('"ID"', json.dumps(identity))
    (state / task_limits.BASELINE_FILE).write_text(text, encoding="utf-8")
    assert task_limits.baseline_for(state, svc) is None


def _hand_written(state, svc, **fields):
    entry = {"count": 3, "taken_at": "2026-12-03T10:15:00+00:00", **fields}
    (state / task_limits.BASELINE_FILE).write_text(
        json.dumps({svc.as_posix(): entry}), encoding="utf-8"
    )


def test_valid_hand_written_baseline_is_read(tmp_path, roots):
    # The positive control for the table above: the same shape with every field right.
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 3)
    state = _state(tmp_path)
    _hand_written(state, svc, identity=f"boot-a:{svc.stat().st_ino}")
    assert task_limits.baseline_for(state, svc) == task_limits.Baseline(3, _NOW)


def test_entry_without_identity_never_matches_an_unreadable_identity(tmp_path, roots):
    cgroup, proc = roots
    _boot(proc, boot_id="")  # the current identity cannot be read
    svc = _group(cgroup, "svc", 3)
    state = _state(tmp_path)
    _hand_written(state, svc)
    assert task_limits.baseline_for(state, svc) is None


def test_failed_baseline_write_logs_and_keeps_the_old_file(tmp_path, roots, monkeypatch, caplog):
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 10)
    state = _state(tmp_path)
    _record(state, [svc])
    _group(cgroup, "svc", 20)

    def _fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(task_limits.atomicio, "atomic_write_text", _fail)
    _record(state, [svc], now=_LATER)
    assert "could not store the task-limit baseline" in caplog.text
    assert task_limits.baseline_for(state, svc) == task_limits.Baseline(10, _NOW)


def test_unexpanded_state_dir_is_expanded(roots, monkeypatch, tmp_path):
    # The config default `~/.clauster` reaches us unexpanded; the file must land in HOME
    # (the conftest throwaway), never in a literal `~` folder under the current directory.
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 5)
    monkeypatch.chdir(tmp_path)
    state = Path("~") / "st"
    _record(state, [svc])
    assert (Path.home() / "st" / task_limits.BASELINE_FILE).is_file()
    monkeypatch.setattr(task_limits.sys, "platform", "linux")
    writer = task_limits.claim_baseline(state)
    if writer is not None:  # flock exists everywhere but Windows
        writer.release()
        assert (Path.home() / "st" / "task-limit-baseline.lock").is_file()
    assert not (tmp_path / "~").exists()
    assert task_limits.baseline_for(state, svc) == task_limits.Baseline(5, _NOW)


def test_own_cgroups_off_linux_is_empty(monkeypatch):
    monkeypatch.setattr(task_limits.sys, "platform", "darwin")
    assert _REAL_OWN_CGROUPS() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX uid")
def test_own_cgroups_on_linux(roots, monkeypatch):
    cgroup, proc = roots
    monkeypatch.setattr(task_limits.sys, "platform", "linux")
    monkeypatch.setattr(bridge_scope, "_uid", lambda: 1000)
    monkeypatch.setattr(task_limits.os, "getpid", lambda: 77)
    slice_ = task_limits.bridge_slice()
    assert _REAL_OWN_CGROUPS() == [slice_]
    _process(proc, 77, "system.slice/clauster.service")
    assert _REAL_OWN_CGROUPS() == [cgroup / "system.slice" / "clauster.service", slice_]


# --- who writes, and when -------------------------------------------------------------------


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(task_limits.sys, "platform", "linux")


@pytest.fixture
def svc_cgroup(roots, monkeypatch):
    cgroup, proc = roots
    _boot(proc)
    svc = _group(cgroup, "svc", 10)
    monkeypatch.setattr(task_limits, "own_cgroups", lambda: [svc])
    return svc


def test_claim_off_linux_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(task_limits.sys, "platform", "darwin")
    assert task_limits.claim_baseline(_state(tmp_path)) is None


def test_claim_without_flock_is_none(tmp_path, monkeypatch, linux):
    monkeypatch.setattr(task_limits, "fcntl", None)
    assert task_limits.claim_baseline(_state(tmp_path)) is None


@_needs_flock
def test_claim_logs_when_the_lock_cannot_open(tmp_path, linux, caplog):
    state = tmp_path / "file"
    state.write_text("x", encoding="utf-8")  # a file where the state dir should be
    assert task_limits.claim_baseline(state) is None
    assert "could not open the task-limit baseline lock" in caplog.text


@_needs_flock
def test_only_one_writer_per_state_dir(tmp_path, linux, caplog):
    state = _state(tmp_path)
    first = task_limits.claim_baseline(state)
    assert first is not None
    assert task_limits.claim_baseline(state) is None
    assert "another Clauster process writes the task-limit baseline" in caplog.text
    first.release()
    again = task_limits.claim_baseline(state)
    assert again is not None
    again.release()


@_needs_flock
def test_claim_logs_a_lock_error_that_is_not_contention(tmp_path, linux, monkeypatch, caplog):
    class _NoLocks:
        LOCK_EX = 2
        LOCK_NB = 4

        @staticmethod
        def flock(_fd, _op):
            raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(task_limits, "fcntl", _NoLocks)
    assert task_limits.claim_baseline(_state(tmp_path)) is None
    assert "could not lock the task-limit baseline lock" in caplog.text
    assert "another Clauster process" not in caplog.text


@_needs_flock
def test_a_claim_never_writes(tmp_path, linux, svc_cgroup):
    # A start, also the automatic restart after a crash, keeps whatever baseline there is.
    state = _state(tmp_path)
    writer = task_limits.claim_baseline(state)
    assert writer is not None
    writer.release()
    assert not (state / task_limits.BASELINE_FILE).exists()


@_needs_flock
def test_a_clean_stop_advances_and_releases(tmp_path, linux, svc_cgroup):
    state = _state(tmp_path)
    _record(state, [svc_cgroup])
    writer = task_limits.claim_baseline(state)
    _group(svc_cgroup.parent, svc_cgroup.name, 15)
    task_limits.finish_baselines(writer, store=True)
    base = task_limits.baseline_for(state, svc_cgroup)
    assert base is not None and base.count == 15 and base.taken_at > _NOW
    again = task_limits.claim_baseline(state)
    assert again is not None
    again.release()


@_needs_flock
def test_a_stop_without_serving_keeps_the_baseline_and_releases(tmp_path, linux, svc_cgroup):
    state = _state(tmp_path)
    _record(state, [svc_cgroup])
    writer = task_limits.claim_baseline(state)
    _group(svc_cgroup.parent, svc_cgroup.name, 15)
    task_limits.finish_baselines(writer, store=False)
    assert task_limits.baseline_for(state, svc_cgroup) == task_limits.Baseline(10, _NOW)
    again = task_limits.claim_baseline(state)
    assert again is not None
    again.release()


@_needs_flock
def test_a_second_process_never_writes(tmp_path, linux, svc_cgroup):
    state = _state(tmp_path)
    _record(state, [svc_cgroup])
    service = task_limits.claim_baseline(state)
    second = task_limits.claim_baseline(state)
    assert second is None
    _group(svc_cgroup.parent, svc_cgroup.name, 15)
    task_limits.finish_baselines(second, store=True)  # its shutdown, after a failed bind
    assert task_limits.baseline_for(state, svc_cgroup) == task_limits.Baseline(10, _NOW)
    assert service is not None
    service.release()


def _app_config(write_config, tmp_path):
    from clauster.config import load_config

    return load_config(write_config(f"state_dir: {(tmp_path / 'st').as_posix()}\n"))


_linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the baseline is Linux only"
)


@_linux_only
def test_app_stores_the_baseline_only_at_a_clean_stop(write_config, tmp_path, svc_cgroup):
    from fastapi.testclient import TestClient

    from clauster.app import create_app

    config = _app_config(write_config, tmp_path)
    with TestClient(create_app(config)):
        assert task_limits.baseline_for(config.state_dir, svc_cgroup) is None
        _group(svc_cgroup.parent, svc_cgroup.name, 12)
    base = task_limits.baseline_for(config.state_dir, svc_cgroup)
    assert base is not None and base.count == 12


@_linux_only
@pytest.mark.parametrize(
    ("started", "should_exit", "expected"),
    [
        (False, True, 10),  # a failed bind
        (True, False, 10),  # an exception ended the serve loop
        (True, True, 12),  # a clean stop
    ],
)
def test_app_stores_only_after_a_clean_serve(
    write_config, tmp_path, svc_cgroup, started, should_exit, expected
):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from clauster.app import create_app

    config = _app_config(write_config, tmp_path)
    config.state_dir.mkdir(parents=True)
    _record(config.state_dir, [svc_cgroup])
    app = create_app(config)
    app.state.uvicorn_server = SimpleNamespace(started=started, should_exit=should_exit)
    with TestClient(app):
        _group(svc_cgroup.parent, svc_cgroup.name, 12)
    base = task_limits.baseline_for(config.state_dir, svc_cgroup)
    assert base is not None and base.count == expected


@_linux_only
def test_app_stores_nothing_when_an_earlier_shutdown_step_fails(
    write_config, tmp_path, svc_cgroup, monkeypatch
):
    from fastapi.testclient import TestClient

    from clauster.app import create_app

    config = _app_config(write_config, tmp_path)
    config.state_dir.mkdir(parents=True)
    _record(config.state_dir, [svc_cgroup])

    async def _boom(_self):
        raise RuntimeError("shutdown failed")

    monkeypatch.setattr(SessionRunner, "shutdown", _boom)
    with pytest.raises(RuntimeError, match="shutdown failed"):
        with TestClient(create_app(config)):
            _group(svc_cgroup.parent, svc_cgroup.name, 12)
    assert task_limits.baseline_for(config.state_dir, svc_cgroup) == task_limits.Baseline(10, _NOW)


def test_app_survives_a_failed_baseline_step(write_config, tmp_path, monkeypatch, caplog):
    from fastapi.testclient import TestClient

    from clauster.app import create_app

    def claim_baseline(_state_dir):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(task_limits, "claim_baseline", claim_baseline)
    with TestClient(create_app(_app_config(write_config, tmp_path))) as client:
        assert client.get("/healthz").status_code in (200, 503)
    assert "task-limit baseline step claim_baseline failed" in caplog.text


# --- doctor ---------------------------------------------------------------------------------


def _baseline(state, cgroup, count):
    _group(cgroup.parent, cgroup.name, count)
    _record(state, [cgroup])


def test_service_tasks_old_refusals_are_ok(tmp_path, monkeypatch, roots):
    cgroup, proc = roots
    _boot(proc)
    state = _state(tmp_path)
    _baseline(state, cgroup / "svc", 430)
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=state)
    assert check is not None and check.status == ops.OK
    assert "refused 0 process or thread starts after the baseline of" in check.detail
    assert "2026-12-03 10:15 UTC" in check.detail and "430 in total" in check.detail


def test_service_tasks_new_refusals_warn(tmp_path, monkeypatch, roots):
    cgroup, proc = roots
    _boot(proc)
    state = _state(tmp_path)
    _baseline(state, cgroup / "svc", 430)
    _group(cgroup, "svc", 433)
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=state)
    assert check is not None and check.status == ops.WARN
    assert "refused 3 process or thread starts after the baseline of" in check.detail
    assert "2026-12-03 10:15 UTC" in check.detail and "433 in total" in check.detail


def test_service_tasks_counter_below_the_baseline_warns(tmp_path, monkeypatch, roots):
    cgroup, proc = roots
    _boot(proc)
    state = _state(tmp_path)
    _baseline(state, cgroup / "svc", 430)
    _group(cgroup, "svc", 5)  # same folder, lower count: the baseline cannot be trusted
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=state)
    assert check is not None and check.status == ops.WARN
    assert "refused 5" in check.detail and "can be old" in check.detail


def test_service_tasks_one_below_the_baseline_warns(tmp_path, monkeypatch, roots):
    cgroup, proc = roots
    _boot(proc)
    state = _state(tmp_path)
    _baseline(state, cgroup / "svc", 430)
    _group(cgroup, "svc", 429)
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=state)
    assert check is not None and check.status == ops.WARN
    assert "refused 429" in check.detail and "-1" not in check.detail


def test_service_tasks_unreadable_baseline_warns(tmp_path, monkeypatch, roots):
    cgroup, proc = roots
    _boot(proc)
    state = _state(tmp_path)
    _baseline(state, cgroup / "svc", 430)
    (state / task_limits.BASELINE_FILE).write_text("{broken", encoding="utf-8")
    _systemctl(monkeypatch, _props())
    check = ops._check_service_tasks(state_dir=state)
    assert check is not None and check.status == ops.WARN
    assert "refused 430" in check.detail


def _bridge_config(tmp_path, monkeypatch):
    from clauster.config import ClausterConfig

    support = bridge_scope.ScopeSupport(True, "ok", "/e", "/s", "/run/user/1")
    monkeypatch.setattr(bridge_scope, "probe_scope_support", lambda: support)
    monkeypatch.setattr(ops.claude_cli, "resolve_binary", lambda _b: "/opt/claude")
    monkeypatch.setattr(bridge_scope, "_uid", lambda: 1000)
    return ClausterConfig(
        projects_root=tmp_path,
        state_dir=_state(tmp_path),
        instance_defaults={"bridge_task_limit": 30000},
    )


def test_bridge_check_old_refusals_are_ok(tmp_path, monkeypatch, roots):
    _cgroup, proc = roots
    _boot(proc)
    config = _bridge_config(tmp_path, monkeypatch)
    _baseline(config.state_dir, task_limits.bridge_slice(), 13)
    check = ops._check_bridge_task_limit(config)
    assert check is not None and check.status == ops.OK
    assert "refused 0 process or thread starts after the baseline of" in check.detail
    assert "2026-12-03 10:15 UTC" in check.detail
    assert f"13 since {bridge_scope.BRIDGE_SLICE} started" in check.detail


def test_bridge_check_new_refusals_warn(tmp_path, monkeypatch, roots):
    _cgroup, proc = roots
    _boot(proc)
    config = _bridge_config(tmp_path, monkeypatch)
    slice_ = task_limits.bridge_slice()
    _baseline(config.state_dir, slice_, 13)
    _group(slice_.parent, slice_.name, 15)
    check = ops._check_bridge_task_limit(config)
    assert check is not None and check.status == ops.WARN
    assert "refused 2 process or thread starts after the baseline of" in check.detail
    assert f"15 since {bridge_scope.BRIDGE_SLICE} started" in check.detail


def test_bridge_check_without_a_baseline_warns(tmp_path, monkeypatch, roots):
    _cgroup, proc = roots
    _boot(proc)
    config = _bridge_config(tmp_path, monkeypatch)
    slice_ = task_limits.bridge_slice()
    _group(slice_.parent, slice_.name, 13)
    check = ops._check_bridge_task_limit(config)
    assert check is not None and check.status == ops.WARN
    assert f"refused 13 process or thread starts since {bridge_scope.BRIDGE_SLICE}" in (
        check.detail
    )
