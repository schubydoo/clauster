"""TASK-589: the card, notification and webhook when the limit of a running bridge refuses."""

from __future__ import annotations

import asyncio

import pytest

from clauster import bridge_scope, poll_loop, task_limits
from clauster.config import ClausterConfig
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.record_facade import RecordFacade
from clauster.runner import SessionRunner

_SCOPE = f"{bridge_scope.BRIDGE_SLICE}/clauster-bridge-a.scope"
_PID = 4242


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


def _count(pid, cgroup, own):
    return task_limits.TaskEventCount(pid, cgroup, own, None)


def test_running_refusals_counts_only_a_bridge_scope(tmp_path):
    scope = tmp_path / bridge_scope.BRIDGE_SLICE / "b.scope"
    assert task_limits.running_refusals(_count(1, scope, 2), _count(1, scope, 5)) == 3
    assert task_limits.running_refusals(_count(1, scope, 5), _count(1, scope, 5)) == 0
    # A counter that went down is a recreated cgroup, never a negative refusal.
    assert task_limits.running_refusals(_count(1, scope, 5), _count(1, scope, 1)) == 0
    # The service cgroup is shared with Clauster and every unscoped bridge.
    svc = tmp_path / "clauster.service"
    assert task_limits.running_refusals(_count(1, svc, 2), _count(1, svc, 5)) == 0
    # Another process, or the same pid in another cgroup, says nothing about this one.
    assert task_limits.running_refusals(_count(1, scope, 2), _count(2, scope, 5)) == 0
    other = tmp_path / bridge_scope.BRIDGE_SLICE / "c.scope"
    assert task_limits.running_refusals(_count(1, other, 2), _count(1, scope, 5)) == 0


def test_running_note_counts():
    assert "refused 1 new process or thread start while" in task_limits.running_note(1)
    assert "refused 4 new process or thread starts while" in task_limits.running_note(4)


def _bridge(runner, monkeypatch, roots, relative):
    """Register a live bridge whose cgroup is ``relative``, and stub the other poll reads."""
    cgroup, proc = roots
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.RUNNING)
    inst.bridge_pid = _PID
    runner._instances[inst.instance_id] = inst
    monkeypatch.setattr("clauster.runner.procutil.reap_if_exited", lambda *a, **k: None)
    monkeypatch.setattr("clauster.runner.procutil.is_live_bridge", lambda *a, **k: True)
    monkeypatch.setattr("clauster.poll_loop.inspector.list_working_sessions", lambda *a, **k: [])
    _group(cgroup, relative, 10)
    _process(proc, _PID, relative)
    return inst


def _running(runner_config, monkeypatch, roots, relative=_SCOPE):
    """A live bridge in ``relative`` whose lifecycle events go to a list."""
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    inst = _bridge(runner, monkeypatch, roots, relative)
    events: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        runner._record,
        "_emit_lifecycle",
        lambda event, row: events.append((event, row.task_limit_alert)),
    )
    return runner, inst, events


async def test_rise_while_running_shows_on_the_card_and_alerts_once(
    runner_config, monkeypatch, roots
):
    cgroup, _proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots)
    await runner.poll_once()
    assert inst.task_limit_alert is None and events == []
    _group(cgroup, _SCOPE, 13)
    await runner.poll_once()
    assert inst.status is InstanceStatus.RUNNING
    assert inst.task_limit_alert == task_limits.running_note(3)
    assert events == [("task-limit", task_limits.running_note(3))]
    # No further rise: the card keeps the count and nothing fires again.
    await runner.poll_once()
    assert inst.task_limit_alert == task_limits.running_note(3)
    assert len(events) == 1


async def test_repeated_refusals_in_the_window_give_one_alert(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots)
    clock = [1000.0]
    monkeypatch.setattr(poll_loop, "_clock", lambda: clock[0])
    await runner.poll_once()
    for refused in (12, 15, 19):
        _group(cgroup, _SCOPE, refused)
        clock[0] += 5
        await runner.poll_once()
        assert len(events) == 1
    # The card shows every refusal of this process, not only the first burst.
    assert inst.task_limit_alert == task_limits.running_note(9)
    # Exactly one window after the first alert, a new refusal alerts again.
    clock[0] = 1005.0 + poll_loop.TASK_LIMIT_ALERT_WINDOW
    _group(cgroup, _SCOPE, 20)
    await runner.poll_once()
    assert [event for event, _note in events] == ["task-limit", "task-limit"]
    assert events[-1][1] == task_limits.running_note(10)


async def test_window_ends_exactly_after_its_length(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, _inst, events = _running(runner_config, monkeypatch, roots)
    clock = [1000.0]
    monkeypatch.setattr(poll_loop, "_clock", lambda: clock[0])
    await runner.poll_once()
    _group(cgroup, _SCOPE, 11)
    await runner.poll_once()
    clock[0] += poll_loop.TASK_LIMIT_ALERT_WINDOW - 0.5
    _group(cgroup, _SCOPE, 12)
    await runner.poll_once()
    assert len(events) == 1
    clock[0] += 0.5
    _group(cgroup, _SCOPE, 13)
    await runner.poll_once()
    assert len(events) == 2


async def test_a_bridge_that_is_not_running_does_not_alert(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots)
    await runner.poll_once()
    # A STARTING row whose process is alive: the baseline moves, but nothing alerts.
    inst.status = InstanceStatus.STARTING
    monkeypatch.setattr(runner._poll_loop, "_reconcile_status", lambda *_a: None)
    _group(cgroup, _SCOPE, 13)
    await runner.poll_once()
    assert inst.task_limit_alert is None and events == []
    assert runner._poll_loop._task_counts[inst.instance_id].own == 13


async def test_unscoped_bridge_rise_does_not_alert(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots, relative="svc")
    await runner.poll_once()
    _group(cgroup, "svc", 13)
    await runner.poll_once()
    assert inst.task_limit_alert is None and events == []


async def test_observing_poll_does_not_alert(runner_config, monkeypatch, roots):
    cgroup, _proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots)
    await runner.poll_once(side_effects=False)
    _group(cgroup, _SCOPE, 13)
    await runner.poll_once(side_effects=False)
    assert inst.task_limit_alert is None and events == []


async def test_new_process_clears_the_alert(runner_config, monkeypatch, roots):
    cgroup, proc = roots
    runner, inst, events = _running(runner_config, monkeypatch, roots)
    await runner.poll_once()
    _group(cgroup, _SCOPE, 13)
    await runner.poll_once()
    assert inst.task_limit_alert is not None
    # A resume keeps the row and gives it a new process, here one without a counter yet.
    inst.bridge_pid = 5151
    await runner.poll_once()
    assert inst.task_limit_alert is None
    assert inst.instance_id not in runner._poll_loop._limit_alerts
    # Its first rise alerts at once: the window belonged to the old process.
    _process(proc, 5151, _SCOPE)
    await runner.poll_once()
    _group(cgroup, _SCOPE, 14)
    await runner.poll_once()
    assert inst.task_limit_alert == task_limits.running_note(1)
    assert len(events) == 2


async def test_poll_prunes_alerts_of_removed_rows(runner_config, monkeypatch, roots):
    runner, _inst, _events = _running(runner_config, monkeypatch, roots)
    runner._poll_loop._limit_alerts["gone"] = poll_loop._LimitAlert(1)
    await runner.poll_once()
    assert "gone" not in runner._poll_loop._limit_alerts


def test_task_limit_notification_carries_the_alert():
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.RUNNING)
    inst.task_limit_alert = task_limits.running_note(2)
    title, body = RecordFacade._notify_message("task-limit", inst)
    assert "task limit" in title and "alpha" in title
    assert body.endswith(inst.task_limit_alert)


def _alert_runner(runner_config, *, notifications, webhooks):
    config, claude_json = runner_config
    cfg = ClausterConfig(
        projects_root=config.projects_root,
        state_dir=config.state_dir,
        claude={"binary": config.claude.binary},
        notifications=notifications,
        webhooks=webhooks,
    )
    runner = SessionRunner(cfg, claude_json=claude_json)
    sent: list[tuple[str, str]] = []
    posted: list[dict] = []

    class _Notifier:
        # The real Notifier is active only with Apprise installed. The per-event gate is
        # in the facade, so it stays real.
        active = True

        async def anotify(self, title, body):
            sent.append((title, body))

    async def _post(_client, _url, payload):
        posted.append(payload)

    runner._record._notifier = _Notifier()
    runner._record._webhooks._post = _post
    return runner, sent, posted


_NOTIFY_ON = {"enabled": True, "urls": ["json://localhost"]}
_HOOKS_ON = {"enabled": True, "urls": ["https://hooks.example.invalid/x"]}


async def test_task_limit_alert_is_off_by_default(runner_config):
    # Like every event after `crash`, both channels need an explicit opt-in.
    runner, sent, posted = _alert_runner(
        runner_config, notifications=_NOTIFY_ON, webhooks=_HOOKS_ON
    )
    inst = RemoteControlInstance(project="alpha", label="alpha", status=InstanceStatus.RUNNING)
    runner._record._emit_lifecycle("task-limit", inst)
    await asyncio.gather(*runner._notify_tasks)
    assert sent == [] and posted == []


async def test_task_limit_alert_sends_one_notification_and_one_webhook(
    runner_config, monkeypatch, roots
):
    cgroup, _proc = roots
    runner, sent, posted = _alert_runner(
        runner_config,
        notifications={**_NOTIFY_ON, "notify_on_task_limit": True},
        webhooks={**_HOOKS_ON, "events": {"task-limit": True}},
    )
    inst = _bridge(runner, monkeypatch, roots, _SCOPE)
    await runner.poll_once()
    for refused in (13, 16):
        _group(cgroup, _SCOPE, refused)
        await runner.poll_once()
    await asyncio.gather(*runner._notify_tasks)
    assert inst.task_limit_alert == task_limits.running_note(6)
    [(title, body)] = sent
    # The text of the first alert: later refusals in the window only update the card.
    assert "task limit" in title and body.endswith(task_limits.running_note(3))
    [payload] = posted
    assert payload["event"] == "task-limit"
    assert payload["project"] == "alpha" and payload["status"] == "running"
    # No history row: `task-limit` is not a lifecycle state of the session.
    assert "task-limit" not in RecordFacade._HISTORY_KIND


def test_task_limit_toggles_default_off(tmp_path):
    config = ClausterConfig(projects_root=tmp_path)
    assert config.notifications.notify_on_task_limit is False
    assert config.notifications.event_enabled("task-limit") is False
    assert config.webhooks.event_enabled("task-limit") is False
    on = ClausterConfig(
        projects_root=tmp_path,
        notifications={"notify_on_task_limit": True},
        webhooks={"events": {"task-limit": True}},
    )
    assert on.notifications.event_enabled("task-limit") is True
    assert on.webhooks.event_enabled("task-limit") is True
