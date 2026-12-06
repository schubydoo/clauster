"""Tests for picking the hosted transport (TASK-611.4).

``hosted.transport`` selects the stream keeper (the default on Linux and macOS) or
claustrum (the default on Windows), and ``hosted.enabled`` turns the channel on (TASK-611.5).
These cover the configuration keys, :class:`~clauster.hosted_channel.HostedChannel`, the app
wiring (one keeper transport per app, the lifespan reattach, the routes), the doctor and
preflight row, and the manager's refusal to end an agent over a transport of another kind.

The tests that start a real keeper are POSIX only, like the keeper. The Windows refusal is
tested on every OS by patching :func:`clauster.stream_keeper.is_supported`.
"""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import clauster.app as app_module
import clauster.config as config_module
import clauster.routes.instances as instances_module
from clauster import deps, keeper_transport, ops, stream_keeper
from clauster.app import create_app
from clauster.config import ClausterConfig, ClaustrumConfig, HostedConfig, load_config
from clauster.hosted import HostedAgentMayBeRunning, HostedManager
from clauster.hosted_channel import CLAUSTRUM_NOT_CONNECTED, HostedChannel
from clauster.hosted_state import HostedStateStore
from clauster.hosted_transport import CLAUSTRUM_KIND, STREAM_KEEPER_KIND, HostedTransportError
from clauster.models import InstanceStatus

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="stream keeper is POSIX-only")

_KEEPER = "hosted:\n  enabled: true\n  transport: stream-keeper\n"
_UUID = "11111111-2222-4333-8444-555555555555"


# -- the configuration key ---------------------------------------------------------------


def test_the_hosted_keys_default_to_unset_and_refuse_an_unknown_transport():
    assert HostedConfig().transport is None and HostedConfig().enabled is None
    with pytest.raises(ValidationError):
        HostedConfig(transport="claustrum-ng")  # type: ignore[arg-type]


@pytest.mark.parametrize(("supported", "default"), [(True, "stream-keeper"), (False, "claustrum")])
def test_the_unset_transport_is_the_keeper_where_it_runs(
    tmp_path, monkeypatch, supported, default
):
    # TASK-611.5 AC 1: a new install uses the keeper on Linux and macOS. Windows keeps
    # claustrum, because the keeper refuses every spawn there. An explicit value always wins.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: supported)
    assert ClausterConfig(projects_root=tmp_path).hosted_transport == default
    for name in ("claustrum", "stream-keeper"):
        config = ClausterConfig(projects_root=tmp_path, hosted=HostedConfig(transport=name))
        assert config.hosted_transport == name


@pytest.mark.parametrize(
    ("hosted", "claustrum", "transport", "hosted_enabled", "uses_claustrum"),
    [
        # A new install: Direct Sessions off, the keeper selected (AC 1, AC 6).
        ("", "", "stream-keeper", False, False),
        # Selecting a transport alone does not turn the channel on (AC 6).
        ("  transport: stream-keeper\n", "", "stream-keeper", False, False),
        ("  transport: claustrum\n", "", "claustrum", False, False),
        # An old config: claustrum.enabled keeps Direct Sessions on, on the new default.
        ("", "  enabled: true\n", "stream-keeper", True, False),
        ("  transport: claustrum\n", "  enabled: true\n", "claustrum", True, True),
        # hosted.enabled decides when set, either way, and claustrum.enabled is ignored.
        ("  enabled: true\n", "", "stream-keeper", True, False),
        ("  enabled: true\n  transport: claustrum\n", "", "claustrum", True, True),
        ("  enabled: false\n", "  enabled: true\n", "stream-keeper", False, False),
        (
            "  enabled: false\n  transport: claustrum\n",
            "  enabled: true\n",
            "claustrum",
            False,
            False,
        ),
    ],
)
def test_hosted_enabled_and_the_transport_combine(
    write_config, monkeypatch, hosted, claustrum, transport, hosted_enabled, uses_claustrum
):
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    text = (f"hosted:\n{hosted}" if hosted else "") + (
        f"claustrum:\n{claustrum}" if claustrum else ""
    )
    config = load_config(write_config(text))
    assert config.hosted_transport == transport
    assert config.hosted_enabled is hosted_enabled
    assert config.uses_claustrum is uses_claustrum


# -- HostedChannel ---------------------------------------------------------------------


class _Daemon:
    def __init__(self, error: BaseException | None = None) -> None:
        self.client = SimpleNamespace(kind=CLAUSTRUM_KIND)
        self.error = error
        self.calls = 0

    async def ensure(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.client


def _channel(selected, *, keeper=None, keeper_error=None, daemon=None) -> HostedChannel:
    return HostedChannel(
        selected=selected, keeper=keeper, keeper_error=keeper_error, daemon=lambda: daemon
    )


async def test_the_keeper_channel_serves_only_the_keeper_kind():
    keeper = SimpleNamespace(kind=STREAM_KEEPER_KIND)
    channel = _channel(STREAM_KEEPER_KIND, keeper=keeper, daemon=_Daemon())
    assert channel.unavailable() is None and channel.keeper is keeper
    assert await channel.connect(STREAM_KEEPER_KIND) is keeper
    # A claustrum row is never served by the keeper channel, also with a daemon around.
    with pytest.raises(HostedTransportError, match="hosted.transport is stream-keeper"):
        await channel.connect(CLAUSTRUM_KIND)


async def test_a_refused_kind_is_named_without_its_stored_text():
    channel = _channel(STREAM_KEEPER_KIND, keeper=SimpleNamespace(kind=STREAM_KEEPER_KIND))
    with pytest.raises(HostedTransportError) as known:
        await channel.connect(CLAUSTRUM_KIND)
    assert "runs under the claustrum transport" in str(known.value)
    # A kind read from hosted_state.json that no transport knows is not echoed back.
    with pytest.raises(HostedTransportError) as unknown:
        await channel.connect("x-secret-kind")
    assert "an unknown transport" in str(unknown.value)
    assert "x-secret-kind" not in str(unknown.value)


async def test_a_keeper_that_could_not_be_built_refuses_with_its_reason():
    channel = _channel(STREAM_KEEPER_KIND, keeper_error="needs POSIX", daemon=_Daemon())
    assert channel.unavailable() == "needs POSIX"
    with pytest.raises(HostedTransportError, match="needs POSIX"):
        await channel.connect(STREAM_KEEPER_KIND)


async def test_the_claustrum_channel_goes_through_ensure_and_names_the_daemon():
    assert _channel(CLAUSTRUM_KIND).unavailable() == CLAUSTRUM_NOT_CONNECTED
    with pytest.raises(HostedTransportError, match=CLAUSTRUM_NOT_CONNECTED):
        await _channel(CLAUSTRUM_KIND).connect(CLAUSTRUM_KIND)
    daemon = _Daemon()
    channel = _channel(CLAUSTRUM_KIND, daemon=daemon)
    assert channel.unavailable() is None
    assert await channel.connect(CLAUSTRUM_KIND) is daemon.client
    assert daemon.calls == 1
    with pytest.raises(HostedTransportError, match="hosted.transport is claustrum"):
        await channel.connect(STREAM_KEEPER_KIND)
    assert daemon.calls == 1  # the refusal asked the daemon nothing
    # ensure() can fail on the state dir or the token file (OSError) as well.
    failing = _channel(CLAUSTRUM_KIND, daemon=_Daemon(PermissionError("token unreadable")))
    with pytest.raises(HostedTransportError, match="not connected: token unreadable"):
        await failing.connect(CLAUSTRUM_KIND)


# -- the manager: an ERROR row is ended only over a transport of its own kind -------------


class _ClaustrumStub:
    """A connected transport of the claustrum kind that records what it is asked."""

    kind = CLAUSTRUM_KIND
    lost = False
    is_open = True

    def __init__(self) -> None:
        self.kills: list[str] = []

    def stream(self, process_id):
        raise AssertionError(f"asked to stream {process_id} of another kind")

    async def reattach(self, process_id, from_seq=0):
        raise AssertionError(f"asked to reattach {process_id} of another kind")

    async def kill(self, process_id, *, signal=None):
        self.kills.append(process_id)
        return {"success": True}


async def _keeper_error_row(tmp_path) -> tuple[HostedManager, _ClaustrumStub]:
    """A keeper row restored over claustrum: an ERROR row whose agent may still run."""
    store = HostedStateStore(tmp_path / "state")
    store.save(
        {
            "keeperpid": {
                "project": "alpha",
                "label": "hosted:alpha",
                "transport": STREAM_KEEPER_KIND,
                "claude_session_uuid": _UUID,
            }
        }
    )
    manager = HostedManager(store)
    other = _ClaustrumStub()
    await manager.reattach_all(other)  # type: ignore[arg-type]
    assert manager.get_instance("keeperpid").status == InstanceStatus.ERROR
    return manager, other


@pytest.mark.parametrize("op", ["kill", "forget"])
async def test_an_error_row_asks_for_its_own_kind_and_refuses_another(tmp_path, op):
    # Item 1: before TASK-611.4 the manager took whatever connect() returned, killed the
    # keeper's process id over claustrum (which answers success for an unknown id), and
    # then dropped or stopped the row while the keeper's agent ran on.
    manager, other = await _keeper_error_row(tmp_path)
    asked: list[str] = []

    async def connect(kind):
        asked.append(kind)
        return other

    call = manager.kill_orphan if op == "kill" else manager.forget
    with pytest.raises(HostedAgentMayBeRunning, match="clauster stream keeper"):
        await call("keeperpid", connect=connect)
    assert asked == [STREAM_KEEPER_KIND]
    assert other.kills == []  # nothing went over the wrong transport
    row = manager.get_instance("keeperpid")
    assert row is not None and row.status == InstanceStatus.ERROR  # kept, for a retry


async def test_an_error_row_whose_transport_is_not_in_use_is_refused(tmp_path):
    manager, other = await _keeper_error_row(tmp_path)
    channel = _channel(CLAUSTRUM_KIND, daemon=_Daemon())
    with pytest.raises(HostedAgentMayBeRunning, match="hosted.transport is claustrum"):
        await manager.forget("keeperpid", connect=channel.connect)
    with pytest.raises(HostedAgentMayBeRunning, match="stream keeper is not in use"):
        await manager.forget("keeperpid", connect=None)
    assert manager.get_instance("keeperpid") is not None and other.kills == []


async def test_resume_of_an_error_row_of_another_kind_is_refused(tmp_path):
    # The same shape in Resume: its kill-first path signals by id over the spawn client.
    manager, other = await _keeper_error_row(tmp_path)
    with pytest.raises(HostedAgentMayBeRunning, match="select that transport again"):
        await manager.resume(
            other,  # type: ignore[arg-type]
            "keeperpid",
            cwd=str(tmp_path),
            claude_binary="/usr/bin/claude",
        )
    assert other.kills == []
    assert manager.get_instance("keeperpid").status == InstanceStatus.ERROR


# -- the routes, the doctor and preflight row, on a host where the keeper cannot run -------


def test_on_windows_the_keeper_refuses_hosted_spawns_and_never_falls_back(
    write_config, projects_root, monkeypatch
):
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: False)

    class _NoDaemon:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("no fallback to claustrum")

    monkeypatch.setattr(app_module, "ClaustrumDaemon", _NoDaemon)
    config = load_config(write_config(_KEEPER + "claustrum:\n  enabled: true\n"))
    app = create_app(config)
    assert app.state.hosted_channel.keeper is None
    with TestClient(app) as client:
        r = client.post("/api/instances", json={"project": "alpha", "channel": "hosted"})
        # The refusal comes before the trust check, so its reason is what the caller sees.
        assert r.status_code == 503, r.text
        assert r.json()["detail"].startswith("hosted channel unavailable: ")
        assert "needs POSIX" in r.json()["detail"]
        assert "const HOSTED_ENABLED = true" in client.get("/").text  # offered, with a reason
        checks = {c["name"]: c for c in client.get("/api/doctor").json()["checks"]}
    assert checks["hosted-transport"]["status"] == "fail"
    assert "Linux or macOS" in checks["hosted-transport"]["detail"]
    assert "binary:claustrum" not in checks  # claustrum is not in use with the keeper


def test_doctor_and_preflight_report_the_keeper_and_skip_claustrum(
    write_config, projects_root, monkeypatch
):
    # AC 2: with the keeper selected, a missing claustrum is not a warning.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    monkeypatch.setattr(ops, "resolve_configured_binary", lambda key, config: None)
    config = load_config(write_config(_KEEPER))
    with TestClient(create_app(config)) as client:
        checks = {c["name"]: c for c in client.get("/api/doctor").json()["checks"]}
    assert checks["hosted-transport"]["status"] == "ok"
    assert "without claustrum" in checks["hosted-transport"]["detail"]
    assert "binary:claustrum" not in checks
    assert "claustrum-deprecated" not in checks  # nothing names claustrum here


def test_a_new_windows_install_keeps_claustrum_with_direct_sessions_off(
    write_config, projects_root, monkeypatch
):
    # TASK-611.5: where no keeper runs, the unset transport is claustrum, not a keeper that
    # refuses every spawn. Direct Sessions stay off, so no row and no deprecation notice.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: False)
    path = write_config("")
    config = load_config(path)
    assert config.hosted_transport == CLAUSTRUM_KIND and not config.hosted_enabled
    assert config.claustrum_deprecation is None
    names = {c.name for c in ops.run_doctor(str(path), check_port=False)[0]}
    assert "hosted-transport" not in names and "claustrum-deprecated" not in names
    # With Direct Sessions on, the row names the Windows default and the notice is due.
    config = load_config(write_config("hosted:\n  enabled: true\n"))
    row = ops._check_hosted_transport(config)
    assert row is not None and row.status == ops.OK and "Windows default" in row.detail
    notice = config.claustrum_deprecation
    assert notice is not None and "the stream keeper does not run on this system" in notice
    assert "stream-keeper" not in notice  # no advice that cannot work on this host
    # TASK-628: claustrum.enabled still works on Windows, so the notice only renames it.
    notice = load_config(write_config("claustrum:\n  enabled: true\n")).claustrum_deprecation
    assert notice is not None and notice.endswith(
        "Replace claustrum.enabled with hosted.enabled (same value)."
    )
    # With Direct Sessions off and a stray key, the notice says to delete it.
    notice = load_config(write_config("claustrum:\n  binary: C:/c.exe\n")).claustrum_deprecation
    assert notice is not None and notice.endswith(
        "Direct Sessions are off. To clear this warning, delete claustrum.binary."
    )
    # An explicit transport with Direct Sessions off says so: nothing runs on claustrum.
    notice = load_config(write_config("hosted:\n  transport: claustrum\n")).claustrum_deprecation
    assert notice is not None and notice.endswith(
        "Direct Sessions are off, but hosted.transport selects claustrum."
    )


@pytest.mark.parametrize(
    ("text", "due", "names"),
    [
        ("", False, ()),
        ("hosted:\n  enabled: true\n", False, ()),
        (
            "claustrum:\n  enabled: true\n",
            True,
            ("replace claustrum.enabled with hosted.enabled", "except claustrum.enabled"),
        ),
        ("claustrum:\n  binary: /opt/claustrum\n", True, ("delete claustrum.binary",)),
        (
            "hosted:\n  transport: claustrum\n",
            True,
            ("Direct Sessions are off, but hosted.transport selects claustrum",),
        ),
        (
            "hosted:\n  enabled: true\nclaustrum:\n  enabled: false\n",
            True,
            ("claustrum.enabled",),
        ),
    ],
)
def test_the_claustrum_deprecation_is_due_for_a_key_or_the_transport(
    write_config, monkeypatch, text, due, names
):
    # TASK-611.5 AC 2.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    notice = load_config(write_config(text)).claustrum_deprecation
    assert (notice is not None) is due
    for name in names:
        assert notice is not None and name in notice
    if notice is not None:
        assert "Clauster 2.0 removes it" in notice and "(see Upgrading)" in notice
        selected = "transport: claustrum" in text
        running = selected and "enabled: true" in text
        assert ("end every running claustrum session first" in notice) is running
        assert ("is not reattached" in notice) is not selected
        assert "/opt/claustrum" not in notice  # keys, never values
    if "hosted:\n  enabled: true" in text and notice is not None:
        assert "replace claustrum.enabled" not in notice  # already set


def test_the_claustrum_deprecation_reads_in_order(write_config, monkeypatch):
    # TASK-628: the deprecation, then what runs Direct Sessions now, then the steps. The
    # first case is the maintainer's live configuration on 1.7.0, which read out of order.
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    text = "claustrum:\n  enabled: true\n  binary: /opt/claustrum\n"
    assert load_config(write_config(text)).claustrum_deprecation == (
        "claustrum is deprecated, and Clauster 2.0 removes it. Direct Sessions here use the "
        "stream keeper, not claustrum, so Clauster ignores the claustrum section, except "
        "claustrum.enabled, which still turns Direct Sessions on. To clear this warning, "
        "replace claustrum.enabled with hosted.enabled (same value) and delete "
        "claustrum.binary. A Direct Session that was running on claustrum before the upgrade "
        "is not reattached (see Upgrading)."
    )
    text = "hosted:\n  transport: claustrum\nclaustrum:\n  enabled: true\n  binary: /x\n"
    assert load_config(write_config(text)).claustrum_deprecation == (
        "claustrum is deprecated, and Clauster 2.0 removes it. Direct Sessions here run on "
        "claustrum, because hosted.transport is claustrum. To switch to the stream keeper, "
        "end every running claustrum session first (see Upgrading). Then change "
        "hosted.transport to stream-keeper, replace claustrum.enabled with hosted.enabled "
        "(same value) and delete claustrum.binary."
    )


@pytest.mark.parametrize(
    ("items", "joined"),
    [(["a"], "a"), (["a", "b"], "a and b"), (["a", "b", "c"], "a, b and c")],
)
def test_join_and_reads_as_a_list(items, joined):
    assert config_module._join_and(items) == joined


def test_startup_and_doctor_show_the_claustrum_deprecation(
    write_config, projects_root, monkeypatch, caplog
):
    # TASK-611.5 AC 2: a log line at startup and a WARN row in doctor, never a FAIL.
    class _NoDaemon:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("the claustrum daemon must not start with the keeper")

    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    monkeypatch.setattr(app_module, "ClaustrumDaemon", _NoDaemon)
    config = load_config(write_config("claustrum:\n  enabled: true\n"))
    assert config.hosted_transport == STREAM_KEEPER_KIND and config.hosted_enabled
    with caplog.at_level("WARNING", logger="clauster.app"), TestClient(create_app(config)) as c:
        checks = {x["name"]: x for x in c.get("/api/doctor").json()["checks"]}
    assert "config: claustrum is deprecated" in caplog.text
    assert checks["claustrum-deprecated"]["status"] == "warn"
    assert "claustrum.enabled" in checks["claustrum-deprecated"]["detail"]
    # The control: a configuration that names no claustrum key logs nothing.
    caplog.clear()
    with (
        caplog.at_level("WARNING", logger="clauster.app"),
        TestClient(create_app(load_config(write_config(_KEEPER)))),
    ):
        pass
    assert "claustrum is deprecated" not in caplog.text


def test_the_hosted_transport_row_names_each_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)

    def _config(transport, enabled):
        return ClausterConfig(
            projects_root=tmp_path,
            hosted=HostedConfig(transport=transport),
            claustrum=ClaustrumConfig(enabled=enabled),
        )

    assert ops._check_hosted_transport(_config("claustrum", False)) is None  # channel off
    row = ops._check_hosted_transport(_config("claustrum", True))
    assert row is not None and row.status == ops.OK and "claustrum daemon" in row.detail
    row = ops._check_hosted_transport(_config("stream-keeper", True))
    # hosted.enabled is unset, so claustrum.enabled still turns Direct Sessions on.
    assert row is not None and row.status == ops.OK
    assert "claustrum.enabled turns them on" in row.detail
    assert "Use hosted.enabled instead" in row.detail
    # With hosted.enabled set, claustrum.enabled is read nowhere: the whole section goes.
    explicit = _config("stream-keeper", True).model_copy(
        update={"hosted": HostedConfig(enabled=True, transport="stream-keeper")}
    )
    row = ops._check_hosted_transport(explicit)
    assert row is not None and row.detail.endswith("(the claustrum section is ignored)")
    no_key = _config("stream-keeper", False).model_copy(
        update={"hosted": HostedConfig(enabled=True, transport="stream-keeper")}
    )
    row = ops._check_hosted_transport(no_key)
    assert row is not None and "ignored" not in row.detail
    # The claustrum binary row is gated on claustrum being in use, not on the section.
    monkeypatch.setattr(ops, "resolve_configured_binary", lambda key, config: None)
    names = {c.name for c in ops._check_binary_deps(_config("stream-keeper", True))}
    assert "binary:claustrum" not in names
    names = {c.name for c in ops._check_binary_deps(_config("claustrum", True))}
    shipped = any(d.key == "claustrum" and deps.applies(d) for d in deps.BINARY_DEPS)
    assert ("binary:claustrum" in names) is shipped  # the control: the row does exist


@pytest.mark.parametrize(("transport", "in_use"), [("stream-keeper", False), ("claustrum", True)])
def test_health_metrics_and_bundle_env_skip_claustrum_with_the_keeper(
    write_config, projects_root, monkeypatch, transport, in_use
):
    # The claustrum section is enabled in both cases, so only the selected transport
    # decides; the claustrum case is the positive control.
    class _NoDaemon:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("no daemon is built in this test")

    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    monkeypatch.setattr(app_module, "ClaustrumDaemon", _NoDaemon)
    config = load_config(
        write_config(
            f"hosted:\n  transport: {transport}\nclaustrum:\n  enabled: true\n"
            "observability:\n  prometheus_enabled: true\n"
        )
    )
    client = TestClient(create_app(config))  # no lifespan: no daemon, no keeper reattach
    assert ("claustrum" in client.get("/healthz").json()) is in_use
    assert ("clauster_claustrum_up" in client.get("/metrics").text) is in_use
    monkeypatch.setattr(ops, "_claustrum_daemon_pids", lambda config: [4242])
    suspects = ops._bundle_env_suspects(config, [])
    assert (("claustrum daemon", 4242) in suspects) is in_use


def test_a_keeper_reattach_refusal_keeps_startup_and_closes_the_keeper_last(
    write_config, projects_root, monkeypatch, caplog
):
    monkeypatch.setattr(stream_keeper, "is_supported", lambda: True)
    app = create_app(load_config(write_config(_KEEPER)))
    keeper = app.state.hosted_channel.keeper
    assert keeper is not None
    order: list[str] = []

    async def _refuse(*_args, **_kwargs):
        raise HostedTransportError("store unreadable")

    hosted_aclose, keeper_aclose = app.state.hosted.aclose, keeper.aclose

    async def _hosted_aclose():
        order.append("hosted")
        await hosted_aclose()

    async def _keeper_aclose():
        order.append("keeper")
        await keeper_aclose()

    monkeypatch.setattr(app.state.hosted, "reattach_all", _refuse)
    monkeypatch.setattr(app.state.hosted, "aclose", _hosted_aclose)
    monkeypatch.setattr(keeper, "aclose", _keeper_aclose)
    with caplog.at_level("WARNING", logger="clauster.app"), TestClient(app) as client:
        assert client.get("/healthz").status_code == 200  # startup went on
    assert "hosted sessions not restored at startup: store unreadable" in caplog.text
    assert order == ["hosted", "keeper"]  # the keeper closes after the detach


# -- the app on a real stream keeper ---------------------------------------------------


def _end_keepers(root: Path) -> None:
    """End every keeper and agent a test left under ``root``."""
    if not root.is_dir():
        return
    for agent_dir in root.iterdir():
        side = stream_keeper.read_sidecar(agent_dir)
        keeper_transport.end_agent_group(side)
        pid = side.get("keeper_pid")
        if isinstance(pid, int) and keeper_transport.keeper_is_live(side):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _wait(predicate, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.05)


@posix_only
def test_a_keeper_session_runs_through_the_app_and_survives_a_restart(
    write_config, projects_root, tmp_path, monkeypatch
):
    # AC 3 and items 1 and 2 end to end: claustrum is neither installed nor enabled, the
    # routes and the lifespan share one keeper transport, and a restart reattaches.
    from test_keeper_transport import _FAKE_AGENT

    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_bytes(f"#!{sys.executable}\n{_FAKE_AGENT}".encode())
    claude.chmod(0o755)
    state = tmp_path / "state"
    monkeypatch.setattr(instances_module, "is_trusted", lambda *a, **k: True)
    monkeypatch.setattr(keeper_transport, "_POLL_INTERVAL", 0.01)
    cfg = write_config(f"claude:\n  binary: {claude.as_posix()}\nstate_dir: {state}\n" + _KEEPER)
    root = state / "stream-keeper"
    try:
        first = create_app(load_config(cfg))
        with TestClient(first) as client:
            r = client.post("/api/instances", json={"project": "alpha", "channel": "hosted"})
            assert r.status_code == 201, r.text
            pid = r.json()["claustrum_process_id"]
            assert r.json()["hosted_transport"] == STREAM_KEEPER_KIND
            assert (root / pid / "keeper.json").is_file()
            # Item 2: the session runs on the app's one keeper transport.
            session = first.state.hosted.session(pid)
            assert session is not None and session.client is first.state.hosted_channel.keeper
            assert first.state.claustrum_daemon is None
            sent = client.post(f"/api/instances/{pid}/message", json={"text": "hello"})
            assert sent.status_code == 202, sent.text
            _wait(
                lambda: any(
                    e.get("frame", {}).get("message", {}).get("content") == "hello"
                    for e in session._ring
                )
            )
        # Clauster stopped: the keeper and its agent run on.
        assert keeper_transport.keeper_is_live(stream_keeper.read_sidecar(root / pid))

        second = create_app(load_config(cfg))
        with TestClient(second) as client:
            rows = {h["claustrum_process_id"]: h for h in client.get("/api/hosted").json()}
            assert rows[pid]["status"] == "running"
            reattached = second.state.hosted.session(pid)
            assert reattached is not None
            assert reattached.client is second.state.hosted_channel.keeper
            stopped = client.delete(f"/api/instances/{pid}")
            assert stopped.status_code == 200, stopped.text
            assert stopped.json()["status"] != "running"
    finally:
        _end_keepers(root)
