"""Fixtures for the browser E2E suite.

These tests drive a REAL headless Chromium (via the ``agent-browser`` CLI) against a REAL clauster
process — unlike the rest of the suite, which exercises logic in-process via
Starlette's TestClient. The suite is opt-in (run with ``scripts/e2e.sh``) and is
excluded from the default/CI run via ``--ignore=tests/e2e`` in pyproject, so it
never adds a browser dependency or latency to the required ``tests`` gate.

Each server fixture launches ``clauster run`` as a subprocess bound to loopback on
a free port (with an isolated ``HOME`` so the trust flow never touches the real
``~/.claude.json``), waits for ``/healthz``, and tears the process down. Loopback
needs no auth, so a plain server renders the dashboard directly; the ``auth_server``
fixture enables password auth to exercise the login flow; the function-scoped
``bridge_server`` yields a :class:`Server` (URL + ``state_dir``) for driving the
real bridge lifecycle with a clean slate per test.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import psutil
import pytest
from _driver import AgentBrowser
from _helpers import BG_ENDED_JOB, BG_LIVE_JOB, BG_SESSION

from clauster.auth import hash_password, make_hasher
from clauster.pointers import sanitize_cwd
from clauster.procutil import is_live_process


class Server(NamedTuple):
    """A running clauster process under test.

    ``url`` is the loopback base URL; ``state_dir`` is its ``state_dir`` (so
    bridge tests can read the spawned bridge's ``--debug-file`` sidecar — the
    fake ``claude`` writes the launch argv to ``<debug-file>.argv.json``, which
    lets a test assert the flags Clauster passed through from the UI).
    """

    url: str
    state_dir: Path
    # The running ``clauster run`` subprocess. Defaulted so the many ``Server(url,
    # state_dir)`` constructions stay valid; the connection-lost test uses it to kill
    # the server mid-session and watch the dashboard's retry banner appear.
    proc: subprocess.Popen | None = None


FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
FAKE_CLAUDE = FIXTURES / "fake_claude" / "claude"

# Where a failed test's screenshot lands (gitignored). The CI workflow uploads this
# dir as an artifact on failure so a headless, displayless run is still debuggable.
ARTIFACT_DIR = Path(__file__).resolve().parent / "_artifacts"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """Stash each phase's report on the item so fixtures can see pass/fail at teardown.

    pytest doesn't otherwise expose the test outcome to a fixture's finalizer; this
    records ``rep_setup`` / ``rep_call`` so the ``browser`` fixture can screenshot only
    when the test actually failed.
    """
    outcome = yield
    setattr(item, f"rep_{outcome.get_result().when}", outcome.get_result())


# Splits the suite across parallel CI jobs (.github/workflows/e2e.yml). Each job passes
# `--e2e-shard K/N` and keeps every Nth test of the final selection, so N jobs that collect
# the same tests run each one exactly once. Round-robin rather than contiguous blocks:
# test_config_mgmt_e2e.py alone is over half the suite's wall time, and interleaving spreads
# it evenly instead of handing it to one shard.
_SHARD_RE = re.compile(r"(\d+)/(\d+)")


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register ``--e2e-shard K/N``: run only the K-th of N round-robin slices (1-based)."""
    parser.addoption(
        "--e2e-shard",
        default=None,
        metavar="K/N",
        help="run only shard K of N (1-based, round-robin over the selected e2e tests)",
    )


def _parse_shard(value: str) -> tuple[int, int]:
    """Return (index, total) from ``K/N``; a malformed value is a usage error, never a no-op."""
    match = _SHARD_RE.fullmatch(value.strip())
    if match is None:
        raise pytest.UsageError(f"--e2e-shard expects K/N, got {value!r}")
    index, total = int(match.group(1)), int(match.group(2))
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--e2e-shard {value!r}: K must be between 1 and N")
    return index, total


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep only this shard's tests, after ``-m``/``-k`` have already deselected theirs."""
    value = config.getoption("--e2e-shard")
    if value is None:
        return
    index, total = _parse_shard(value)
    keep: list[pytest.Item] = []
    drop: list[pytest.Item] = []
    for pos, item in enumerate(items):
        (keep if pos % total == index - 1 else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


# Known password for the auth_server fixture (hashed fresh per run).
E2E_PASSWORD = "e2e-secret-123"


@pytest.fixture(scope="session")
def e2e_password() -> str:
    """The plaintext password that authenticates against ``auth_server``."""
    return E2E_PASSWORD


@pytest.fixture
def browser(request: pytest.FixtureRequest) -> Iterator[AgentBrowser]:
    """A fresh ``agent-browser`` session per test (closed on teardown for isolation).

    The suite runs serially (``scripts/e2e.sh`` clears the xdist addopts), so a single
    browser session at a time is safe; closing it per test resets cookies/storage so a
    login in one test never leaks into the next. On failure, snapshots the page into
    :data:`ARTIFACT_DIR` *before* closing the session so CI can upload it.
    """
    driver = AgentBrowser()
    try:
        yield driver
    finally:
        rep_call = getattr(request.node, "rep_call", None)
        rep_setup = getattr(request.node, "rep_setup", None)
        failed = (rep_call is not None and rep_call.failed) or (
            rep_setup is not None and rep_setup.failed
        )
        if failed:
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^\w.-]", "_", request.node.nodeid)
            if not driver.screenshot(str(ARTIFACT_DIR / f"{safe_name}.png")):
                print(
                    f"\n[e2e] could not capture screenshot for {request.node.nodeid}",
                    file=sys.stderr,
                )
        driver.close()


def _free_port() -> int:
    """Grab an OS-assigned free loopback port, then release it for the server."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(
    port: int, proc: subprocess.Popen, *, log: Path | None, timeout: float = 25.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            if log is not None:
                out = log.read_text(encoding="utf-8", errors="replace")
            else:
                out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"clauster exited early (code {proc.returncode}):\n{out}")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            conn.request("GET", "/healthz")
            if conn.getresponse().status == 200:
                return
        except OSError:
            time.sleep(0.2)
        finally:
            conn.close()
    raise RuntimeError(f"clauster never became ready on port {port} within {timeout}s")


def _start_server(
    tmp: Path,
    projects_root: Path,
    extra: str = "",
    extra_env: dict[str, str] | None = None,
) -> Iterator[Server]:
    port = _free_port()
    state_dir = tmp / "state"
    cfg = tmp / "clauster.yml"
    cfg.write_text(
        f"host: 127.0.0.1\n"
        f"port: {port}\n"
        f"projects_root: {projects_root}\n"
        f"state_dir: {state_dir}\n"
        f"claude:\n  binary: {FAKE_CLAUDE}\n"
        f"{extra}"
    )
    # Isolate HOME so the trust-on-start flow writes to a throwaway ``~/.claude.json``
    # instead of the real one (the host's ``claude`` account is the live dogfood
    # deploy — trusting a fixture project must never touch it). Clauster resolves the
    # trusted-dirs file from HOME at import, and each server is a fresh subprocess, so
    # an env override fully isolates it.
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home)}
    # ``extra_env`` lets a fixture select the fake ``claude``'s behaviour (e.g.
    # FAKE_CLAUDE_MODE=stderr_error to induce a real spawn failure, or
    # FAKE_CLAUDE_LOG_EXTRA to emit an ANSI + session-token line for the log-tail
    # redaction check). The fake reads these from its own environment.
    if extra_env:
        env.update(extra_env)
    # The server's output goes to a file, not a pipe: nothing drains a pipe once the server
    # is ready, so a module with enough requests filled the 64 KiB pipe buffer and the
    # server blocked on its next log write, hanging every later request.
    log = tmp / "server.log"
    with log.open("w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [sys.executable, "-m", "clauster", "run", "-c", str(cfg)],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            env=env,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            _wait_ready(port, proc, log=log)
            yield Server(base_url, state_dir, proc)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _build_projects_tree(root: Path) -> Path:
    """Populate ``root`` with three discoverable projects: a git repo, a CLAUDE.md
    project, and a plain one — rendered as cards in the dashboard grid."""
    (root / "alpha" / ".git").mkdir(parents=True)
    beta = root / "beta"
    beta.mkdir()
    (beta / "CLAUDE.md").write_text("# beta\n")
    (root / "gamma").mkdir()
    return root


@pytest.fixture(scope="module")
def projects_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A shared, read-only projects_root for the module-scoped (read-only) servers."""
    return _build_projects_tree(tmp_path_factory.mktemp("e2e-projects"))


@pytest.fixture
def mutable_projects_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A fresh, per-test projects_root for write-path tests (a saved CLAUDE.md, a
    created project). The module-scoped ``projects_tree`` is shared, so an on-disk
    write there would leak into later tests in the module; this gives each function a
    clean tree so write tests can't observe each other's mutations."""
    return _build_projects_tree(tmp_path_factory.mktemp("e2e-projects-mut"))


@pytest.fixture(scope="module")
def open_server(tmp_path_factory: pytest.TempPathFactory, projects_tree: Path) -> Iterator[str]:
    """A loopback clauster with no auth — the dashboard renders directly."""
    tmp = tmp_path_factory.mktemp("e2e-open")
    for server in _start_server(tmp, projects_tree):
        yield server.url


@pytest.fixture(scope="module")
def auth_server(tmp_path_factory: pytest.TempPathFactory, projects_tree: Path) -> Iterator[str]:
    """A loopback clauster with password auth enabled — exercises the login flow."""
    tmp = tmp_path_factory.mktemp("e2e-auth")
    password_hash = hash_password(make_hasher(), E2E_PASSWORD)
    extra = (
        f'auth:\n  enabled: true\n  password_required: true\n  password_hash: "{password_hash}"\n'
    )
    for server in _start_server(tmp, projects_tree, extra):
        yield server.url


@pytest.fixture(scope="module")
def reaper_server(tmp_path_factory: pytest.TempPathFactory, projects_tree: Path) -> Iterator[str]:
    """A loopback clauster with the ghost-environment reaper UI enabled.

    Sets ``reaper.ui_enabled: true`` so the dashboard panel renders and
    ``/api/environments/ghosts`` is no longer gated off (404). Read-only — the gating
    assertions never mutate state — so a shared module-scoped server is fine.
    """
    tmp = tmp_path_factory.mktemp("e2e-reaper")
    for server in _start_server(tmp, projects_tree, extra="reaper:\n  ui_enabled: true\n"):
        yield server.url


@pytest.fixture(scope="module")
def hosted_server(tmp_path_factory: pytest.TempPathFactory, projects_tree: Path) -> Iterator[str]:
    """A loopback clauster whose hosted channel runs on the stream keeper (TASK-611.4).

    ``hosted.enabled: true`` with ``hosted.transport: stream-keeper`` renders the hosted rows
    and their View panel with claustrum not installed: the ``claustrum`` section names a
    binary that does not exist, and Clauster ignores that section while the keeper is
    selected, so no daemon is
    started or needed. No session is spawned, so ``/ws/hosted/<id>`` closes every socket
    as unknown. The tests stub the ``/api/hosted`` poll in the page to drive the snapshot
    rows.
    """
    tmp = tmp_path_factory.mktemp("e2e-hosted")
    missing = (tmp / "no-claustrum").as_posix()
    transport = "hosted:\n  enabled: true\n  transport: stream-keeper\n"
    extra = f"{transport}claustrum:\n  enabled: true\n  binary: {missing}\n"
    for server in _start_server(tmp, projects_tree, extra=extra):
        yield server.url


class OrphanHosted(NamedTuple):
    """A clauster whose one restored hosted row is an orphan, and that row's live agent."""

    url: str
    agent: subprocess.Popen


@pytest.fixture
def orphan_hosted_server(
    tmp_path_factory: pytest.TempPathFactory, projects_tree: Path
) -> Iterator[OrphanHosted]:
    """A loopback clauster that restores one hosted row as an orphan (TASK-556).

    The stored row names a live stand-in agent: a sleeping process whose argv carries
    the ``claude`` and ``stream-json`` tokens the hosted cmdline gate reads, and whose
    start identity is recorded exactly. The fake claustrum daemon answers
    ``found: false`` for every reattach, so startup classifies the row as an orphan.
    The test then ends the agent and watches the row change. POSIX only: the fake
    daemon is the extensionless script, and the start ticks are read from ``/proc``.
    """
    from clauster import procutil
    from clauster.hosted_state import HostedStateStore

    tmp = tmp_path_factory.mktemp("e2e-orphan")
    agent = subprocess.Popen(  # noqa: S603 - fixed argv, this interpreter
        [sys.executable, "-c", "import time; time.sleep(600)", "claude", "stream-json"]
    )
    # A short socket dir: the AF_UNIX path limit is about 108 characters.
    sock_dir = Path(tempfile.mkdtemp(prefix="cle-"))
    try:
        epoch, ticks = procutil.proc_start_pair(agent.pid)
        state_dir = tmp / "state"
        state_dir.mkdir()
        # The legacy JSON store: the first start imports it into the database.
        HostedStateStore(state_dir).save(
            {
                "01JE2EORPHAN0000000000000": {
                    "project": "alpha",
                    "label": "hosted:alpha",
                    "agent_pid": agent.pid,
                    "agent_proc_start": epoch,
                    "agent_start_ticks": ticks,
                    "agent_boot_id": procutil.proc_boot_id(),
                    "claude_session_uuid": "55600000-0000-4000-8000-000000000556",
                }
            }
        )
        fake = FIXTURES / "fake_claustrum_bin.py"
        extra = (
            "hosted:\n  transport: claustrum\n"  # the fake daemon is a claustrum one
            f"claustrum:\n  enabled: true\n  binary: {fake.as_posix()}\n"
            f"  socket_path: {(sock_dir / 'd.sock').as_posix()}\n"
        )
        for server in _start_server(tmp, projects_tree, extra=extra):
            yield OrphanHosted(server.url, agent)
    finally:
        agent.kill()
        agent.wait(timeout=5)
        # The fake daemon detaches and outlives the server: end it by the pid it recorded.
        for pid_file in sock_dir.glob("*.pid"):
            with contextlib.suppress(ValueError, OSError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGTERM)
        shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.fixture
def bypass_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster that opens the bypassPermissions ceiling for ``gamma``.

    Sets ``projects.gamma.allow_bypass_permissions: true`` so the footgun permission
    option renders for ``gamma`` only. Function-scoped (like ``bridge_server``): the
    typed-confirm flow trusts ``gamma``, writing the isolated trust store, so a fresh
    server + projects tree per test keeps that mutation from leaking into the next.
    """
    tmp = tmp_path_factory.mktemp("e2e-bypass")
    extra = "projects:\n  gamma:\n    allow_bypass_permissions: true\n"
    yield from _start_server(tmp, mutable_projects_tree, extra)


@pytest.fixture
def inherit_default_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """Like ``bypass_server``, with ``instance_defaults.permission_mode: inherit`` (TASK-480).

    ``inherit`` is a ceiling-gated mode, so only ``gamma`` (the ceiling is on) offers it.
    Function-scoped for the same reason as ``bypass_server``: the typed-confirm flow
    trusts ``gamma``.
    """
    tmp = tmp_path_factory.mktemp("e2e-inherit")
    extra = (
        "instance_defaults:\n  permission_mode: inherit\n"
        "projects:\n  gamma:\n    allow_bypass_permissions: true\n"
    )
    yield from _start_server(tmp, mutable_projects_tree, extra)


@pytest.fixture(scope="module")
def bypass_default_server(
    tmp_path_factory: pytest.TempPathFactory, projects_tree: Path
) -> Iterator[str]:
    """``instance_defaults.permission_mode: bypassPermissions``, ceiling on for ``gamma``.

    Read-only (no test trusts or spawns), so a shared module-scoped server is fine.
    """
    tmp = tmp_path_factory.mktemp("e2e-bypass-default")
    extra = (
        "instance_defaults:\n  permission_mode: bypassPermissions\n"
        "projects:\n  gamma:\n    allow_bypass_permissions: true\n"
    )
    for server in _start_server(tmp, projects_tree, extra):
        yield server.url


@pytest.fixture
def bridge_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster for driving the real bridge lifecycle (trust → start → stop).

    Function-scoped (unlike the module-scoped read-only servers above) so each
    bridge test gets a clean trust store, instance registry, state_dir, AND projects
    tree — a spawned/trusted bridge or an on-disk write (saved CLAUDE.md, created
    project) in one test never leaks into the next. Yields the full :class:`Server`
    so tests can read the launch argv from ``state_dir``. Teardown stops every bridge the
    test left running (:func:`_start_reaped_server`).
    """
    tmp = tmp_path_factory.mktemp("e2e-bridge")
    yield from _start_reaped_server(tmp, mutable_projects_tree, child_pid_file=None)


@pytest.fixture
def killable_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A function-scoped loopback clauster that a test may kill through ``Server.proc``.

    A test on this server must not start a bridge. Teardown cannot find the bridges of a
    killed server without a name match, so this fixture has no bridge teardown, and every
    fixture that uses :func:`_start_reaped_server` fails a test whose server exits. The
    fake ``claude`` writes an argv sidecar for each launch, so teardown fails the test if
    it finds one.
    """
    tmp = tmp_path_factory.mktemp("e2e-killable")
    for server in _start_server(tmp, mutable_projects_tree):
        yield server
        launched = sorted(server.state_dir.rglob("*.argv.json"))
        if launched:
            pytest.fail(f"a test on killable_server started a bridge: {launched}")


@pytest.fixture
def config_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster seeded with a known Tier-A value for the config-editor E2E.

    Function-scoped so the on-disk config write (and its backup) from one test never
    leaks into the next. The config file is ``state_dir.parent / 'clauster.yml'``.
    """
    tmp = tmp_path_factory.mktemp("e2e-config")
    yield from _start_server(tmp, mutable_projects_tree, extra="usage:\n  fx_rate: 1.0\n")


@pytest.fixture
def enum_config_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A clauster seeded with enum fields set to their NON-first option.

    ``claude.launch_mode: pty`` (first choice is ``standard``) and ``usage.mode:
    "off"`` (first choice is ``cost``) so the config-editor dropdowns must reflect
    the saved value rather than falling back to option index 0 — the regression
    guard for the x-model/x-for ``<select>`` ordering bug.
    """
    tmp = tmp_path_factory.mktemp("e2e-config-enum")
    yield from _start_server(
        tmp, mutable_projects_tree, extra='  launch_mode: pty\nusage:\n  mode: "off"\n'
    )


@pytest.fixture
def config_mgmt_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster with config-write enabled for the config-management E2E (#773).

    Function-scoped so a saved CLAUDE.md / settings write from one test never leaks
    into the next. ``allow_user_scope`` is on so the User scope option renders too.
    """
    tmp = tmp_path_factory.mktemp("e2e-configmgmt")
    yield from _start_server(
        tmp,
        mutable_projects_tree,
        extra="config_write:\n  enabled: true\n  allow_user_scope: true\n",
    )


@pytest.fixture
def config_mgmt_project_only_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """Like ``config_mgmt_server`` but with ``allow_user_scope`` off (no User scope)."""
    tmp = tmp_path_factory.mktemp("e2e-configmgmt-project-only")
    yield from _start_server(tmp, mutable_projects_tree, extra="config_write:\n  enabled: true\n")


class SetupServer(NamedTuple):
    """A running first-run setup wizard under test (#978).

    ``url`` is the loopback wizard URL; ``projects_root`` is a valid folder to type into
    the form; ``write_path`` is where a successful submit writes ``clauster.yml``.
    """

    url: str
    projects_root: Path
    write_path: Path
    proc: subprocess.Popen


@pytest.fixture
def setup_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[SetupServer]:
    """A ``clauster run`` with NO config — serves the first-run setup wizard (#978).

    Runs in an isolated empty cwd (so no ``./clauster.yml`` is found) with
    ``CLAUSTER_SETUP_PORT`` pinned to a free port; the wizard writes ``<cwd>/clauster.yml``.
    """
    tmp = tmp_path_factory.mktemp("e2e-setup")
    empty = tmp / "run"
    empty.mkdir()  # empty cwd -> load_config finds nothing -> first-run wizard
    projects = tmp / "code"
    projects.mkdir()  # a valid projects_root to type into the form
    home = tmp / "home"
    home.mkdir()
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUSTER_CONFIG", "CLAUSTER_HOME")}
    env.update({"HOME": str(home), "CLAUSTER_SETUP_PORT": str(port)})
    proc = subprocess.Popen(
        [sys.executable, "-m", "clauster", "run"],
        cwd=str(empty),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        env=env,
    )
    try:
        _wait_ready(port, proc, log=None)
        yield SetupServer(f"http://127.0.0.1:{port}", projects, empty / "clauster.yml", proc)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture
def advanced_config_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster with password auth + config-write on, for the Advanced E2E (#978).

    Auth is required so the step-up re-auth is exercisable, config-write is on so the
    Tier-B surface is reachable, and ``clone.timeout_seconds`` is seeded so a Tier-B save
    has a known before-value. Function-scoped so the on-disk config write never leaks.
    """
    tmp = tmp_path_factory.mktemp("e2e-advanced")
    password_hash = hash_password(make_hasher(), E2E_PASSWORD)
    extra = (
        f'auth:\n  enabled: true\n  password_required: true\n  password_hash: "{password_hash}"\n'
        "config_write:\n  enabled: true\n"
        "clone:\n  timeout_seconds: 300\n"
    )
    yield from _start_server(tmp, mutable_projects_tree, extra)


@pytest.fixture
def advanced_untrimmed_config_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """Advanced E2E server whose `clone.allowed_schemes` holds a whitespace-padded entry (#982).

    `allowed_schemes` has no validator, so a hand-edited config can carry `" https "`. The
    Advanced list editor must NOT read such a stored value as dirty the instant it opens
    (else an untouched save would silently trim it). Seeds one padded entry to guard that.
    """
    tmp = tmp_path_factory.mktemp("e2e-advanced-untrimmed")
    password_hash = hash_password(make_hasher(), E2E_PASSWORD)
    extra = (
        f'auth:\n  enabled: true\n  password_required: true\n  password_hash: "{password_hash}"\n'
        "config_write:\n  enabled: true\n"
        'clone:\n  allowed_schemes: [" https ", "ssh"]\n'
    )
    yield from _start_server(tmp, mutable_projects_tree, extra)


@pytest.fixture
def config_mgmt_plugins_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A config-management server whose fake ``claude plugin`` seeds a plugin + a marketplace.

    Plugins/marketplaces are wholly CLI-driven, so the fake ``claude`` must emit the
    two distinct list shapes (`plugin list --json` and `plugin marketplace list
    --json`) for the surface to render rows. Action verbs (enable/disable/...) return
    exit 0 by default, so a round-trip through the wired POST → reload succeeds.

    The plugin list carries what claude 2.1.319 prints (TASK-523): ``hello@market``
    installed at Project scope in ``alpha``, ``shared@market`` at User scope, and
    ``other@market`` at Project scope in ``beta``.

    ``plugin list --available --json`` (TASK-516) offers ``newbie@market`` (its description
    holds markup, which must show as text) next to the installed ones, plus an entry of the
    CLI's built-in directory that the tab must not show. A second marketplace, ``empty``,
    offers nothing, and a third, ``loose``, is declared by no settings file. Every
    ``claude plugin`` call is logged to ``plugin-argv.jsonl`` beside the state dir
    (``Server.state_dir.parent``).
    """
    tmp = tmp_path_factory.mktemp("e2e-configmgmt-plugins")
    yield from _start_plugins_server(tmp, mutable_projects_tree)


@pytest.fixture
def config_mgmt_hostile_marketplace_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """The plugins server, plus listed marketplace names that hold shell syntax (TASK-514)."""
    tmp = tmp_path_factory.mktemp("e2e-configmgmt-plugins-hostile")
    hostile = [
        {"name": "x; touch /tmp/p", "source": "directory", "path": "/srv/a"},
        {"name": "y`id`$(id)", "source": "directory", "path": "/srv/b"},
    ]
    yield from _start_plugins_server(tmp, mutable_projects_tree, extra_marketplaces=hostile)


@pytest.fixture
def config_mgmt_plugins_alias_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """The plugins server, plus a project ``alpha-link`` that is a symlink to ``alpha``.

    Discovery lists the alias as its own project and ``resolve_project_dir`` resolves it to
    ``alpha``, where the CLI records its installs (Greptile, PR 1838).
    """
    try:
        (mutable_projects_tree / "alpha-link").symlink_to(
            mutable_projects_tree / "alpha", target_is_directory=True
        )
    except OSError:
        pytest.skip("this host cannot create symlinks")
    tmp = tmp_path_factory.mktemp("e2e-configmgmt-plugins-alias")
    yield from _start_plugins_server(tmp, mutable_projects_tree)


def _write_declared(settings: Path, marketplaces: dict) -> None:
    """Write a settings file at ``settings`` that declares ``marketplaces``."""
    settings.parent.mkdir(parents=True, exist_ok=True)
    doc = {"extraKnownMarketplaces": marketplaces}
    settings.write_bytes((json.dumps(doc, indent=2) + "\n").encode())


def _start_plugins_server(
    tmp: Path, mutable_projects_tree: Path, *, extra_marketplaces: list[dict] | None = None
) -> Iterator[Server]:
    """Start the server the plugins fixtures share (see :func:`config_mgmt_plugins_server`)."""
    alpha = (mutable_projects_tree / "alpha").resolve()  # the CLI records the real path
    plugin_list = [
        {
            "id": "hello@market",
            "version": "1.0.0",
            "scope": "project",
            "enabled": True,
            "projectPath": str(alpha),
        },
        {"id": "shared@market", "version": "2.0.0", "scope": "user", "enabled": True},
        {  # another project's install: the CLI lists it from every project's cwd
            "id": "other@market",
            "version": "3.0.0",
            "scope": "project",
            "enabled": False,
            "projectPath": str((mutable_projects_tree / "beta").resolve()),
        },
    ]
    available = {
        "installed": plugin_list,
        "available": [
            {
                "pluginId": "newbie@market",
                "name": "newbie",
                "description": "New <img src=x onerror=window.__xss516=1> plugin",
                "marketplaceName": "market",
                "version": "0.1.0",
                "source": {"source": "url", "url": "https://github.com/owner/newbie.git"},
            },
            {  # installed only in beta: the CLI offers it again from alpha
                "pluginId": "other@market",
                "name": "other",
                "marketplaceName": "market",
            },
            {
                "pluginId": "directory-only@anthropic-plugin-directory",
                "name": "directory-only",
                "marketplaceName": "anthropic-plugin-directory",
            },
        ],
    }
    marketplaces = [
        {"name": "market", "source": "github", "repo": "owner/repo"},
        {"name": "empty", "source": "directory", "path": "/srv/empty"},
        {"name": "loose", "source": "github", "repo": "owner/loose"},
        *(extra_marketplaces or []),
    ]
    # TASK-527: `market` is declared in alpha's Project settings and `empty` in the User
    # settings, so each scope can remove only its own. No settings file declares `loose`.
    _write_declared(
        mutable_projects_tree / "alpha" / ".claude" / "settings.json",
        {"market": {"source": {"source": "github", "repo": "owner/repo"}}},
    )
    _write_declared(
        tmp / "home" / ".claude" / "settings.json",
        {"empty": {"source": {"source": "directory", "path": "/srv/empty"}}},
    )
    yield from _start_server(
        tmp,
        mutable_projects_tree,
        extra="config_write:\n  enabled: true\n  allow_user_scope: true\n",
        extra_env={
            "FAKE_CLAUDE_PLUGIN_LIST_STDOUT": json.dumps(plugin_list),
            "FAKE_CLAUDE_PLUGIN_AVAILABLE_STDOUT": json.dumps(available),
            "FAKE_CLAUDE_PLUGIN_MARKETPLACE_LIST_STDOUT": json.dumps(marketplaces),
            "FAKE_CLAUDE_PLUGIN_ARGV_LOG": str(tmp / "plugin-argv.jsonl"),
        },
    )


@pytest.fixture
def trust_fail_bridge_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge_server whose trust-on-start write fails, surfacing an inline error.

    The trust-on-start flow (the first step of a bridge spawn) writes the isolated
    ``HOME/.claude.json``; here that path is pre-created as a *directory*, so the
    writer's atomic ``os.replace`` raises ``OSError`` and the trust POST returns 500.
    The dashboard then renders the failure in the persistent inline ``errorOf``
    ``.alert-danger`` block on the card — not just a transient toast. A deterministic,
    real action failure (vs a fake-``claude`` crash, which the runner surfaces as an
    error-*status* instance rather than the ``errorOf`` block).

    Function-scoped like :func:`bridge_server` so the obstruction / failed-action
    state never leaks across tests.
    """
    tmp = tmp_path_factory.mktemp("e2e-bridge-trustfail")
    # _start_server creates HOME at ``tmp/home`` with ``mkdir(exist_ok=True)``; pre-create
    # it and obstruct the trust file before the server starts.
    (tmp / "home").mkdir()
    (tmp / "home" / ".claude.json").mkdir()
    yield from _start_server(tmp, mutable_projects_tree)


@pytest.fixture
def log_extra_bridge_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge_server whose fake ``claude`` emits an ANSI + session-token log line.

    Sets ``FAKE_CLAUDE_LOG_EXTRA=1`` so the fake writes one extra ``--debug-file``
    line carrying ANSI color codes and a ``claude.ai/code/session_…`` deep link plus a
    bearer token — the live-tail redaction test asserts the streamed view strips the
    ANSI and masks the session id / token (clauster's :func:`clauster.redact.sanitize_line`).
    """
    tmp = tmp_path_factory.mktemp("e2e-bridge-logx")
    yield from _start_reaped_server(
        tmp, mutable_projects_tree, extra_env={"FAKE_CLAUDE_LOG_EXTRA": "1"}, child_pid_file=None
    )


@pytest.fixture
def startup_death_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge_server whose fake ``claude`` dies with a stderr reason after the readiness wait.

    ``FAKE_CLAUDE_MODE=stderr_error`` with ``FAKE_CLAUDE_SLOW`` past the fixed 15 s
    readiness wait: the spawn returns STARTING, then the startup watch sees the death,
    reads the stderr tail into ``error_detail`` (TASK-578), and the row ends CRASHED.
    """
    tmp = tmp_path_factory.mktemp("e2e-startup-death")
    yield from _start_reaped_server(
        tmp,
        mutable_projects_tree,
        extra_env={
            "FAKE_CLAUDE_MODE": "stderr_error",
            "FAKE_CLAUDE_SLOW": "17",
            "FAKE_CLAUDE_STDERR": "Error: e2e608 Remote Control is disabled for this account",
        },
        child_pid_file=None,
    )


@pytest.fixture
def multi_session_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge_server whose fake ``claude`` delays each pty connect URL (``pty_slow``).

    The multi-session E2E (#779) launches several interactive (pty) sessions per
    project. ``FAKE_CLAUDE_MODE=pty_slow`` holds every pty spawn in its ready-wait for
    ``FAKE_CLAUDE_SLOW`` seconds (the real ``claude`` takes seconds too), so each
    spawn POST stays in flight over a real wait. The test does not count on that window
    to see the pending-launch stub (``data-test="pty-pending-row"``): a late animation
    frame can outlast it, so the test holds its first spawn POST in the browser until it
    has seen the stub (TASK-632). ``run_bridge`` (the standard subcommand form)
    ignores this mode, so the project's standard bridge spawns normally.
    """
    tmp = tmp_path_factory.mktemp("e2e-multi-session")
    yield from _start_reaped_server(
        tmp,
        mutable_projects_tree,
        extra_env={"FAKE_CLAUDE_MODE": "pty_slow", "FAKE_CLAUDE_SLOW": "1.2"},
        child_pid_file=None,
    )


@pytest.fixture
def bridge_server_pty(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A loopback clauster defaulting to pty (true-resume) mode for the bridge lifecycle.

    Like :func:`bridge_server` but with ``claude.launch_mode: pty`` so a started
    bridge comes up under a real :mod:`clauster.pty_keeper` running the ``claude
    --remote-control`` flag form — the true-resume path (Resume re-spawns it with
    ``--continue``). pty mode is POSIX-only; the E2E host is Linux.
    """
    tmp = tmp_path_factory.mktemp("e2e-bridge-pty")
    yield from _start_reaped_server(
        tmp, mutable_projects_tree, extra="  launch_mode: pty\n", child_pid_file=None
    )


@pytest.fixture
def bg_agents_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge-capable clauster whose HOME holds two background jobs in ``alpha``.

    The jobs, the transcript of the ended job's session and the trust entry for ``alpha``
    are written into the server's throwaway HOME before it starts: the supervisor and the
    transcript paths resolve from HOME at import. Teardown stops every bridge the test
    started (:func:`_start_reaped_server`).
    """
    tmp = tmp_path_factory.mktemp("e2e-bg-agents")
    home = tmp / "home"
    alpha = (mutable_projects_tree / "alpha").resolve()
    for job_id, state in ((BG_ENDED_JOB, "done"), (BG_LIVE_JOB, "working")):
        job_dir = home / ".claude" / "jobs" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "state.json").write_text(
            json.dumps(
                {
                    "state": state,
                    "name": f"bg {job_id}",
                    "cwd": str(alpha),
                    "sessionId": BG_SESSION,
                }
            ),
            encoding="utf-8",
        )
    transcripts = home / ".claude" / "projects" / sanitize_cwd(alpha)
    transcripts.mkdir(parents=True)
    (transcripts / f"{BG_SESSION}.jsonl").write_text(
        json.dumps({"cwd": str(alpha), "message": {"role": "user", "content": "the fork"}}) + "\n",
        encoding="utf-8",
    )
    (home / ".claude.json").write_text(
        json.dumps({"projects": {str(alpha): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    yield from _start_reaped_server(tmp, mutable_projects_tree, child_pid_file=None)


@pytest.fixture
def bridge_server_pty_screen(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A :func:`bridge_server_pty` with the read-only live terminal view switched on.

    ``claude.pty_screen_enabled: true`` renders the per-row Live terminal toggle (the
    dev extra installs ``pyte``, so the view is live rather than the greyed install hint).
    """
    tmp = tmp_path_factory.mktemp("e2e-bridge-pty-screen")
    yield from _start_reaped_server(
        tmp,
        mutable_projects_tree,
        extra="  launch_mode: pty\n  pty_screen_enabled: true\n",
        child_pid_file=None,
    )


@pytest.fixture
def usage_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A clauster whose ``alpha`` project has a seeded usage transcript (cost badge).

    The per-project cost/token badge lazy-loads from ``/api/projects/<name>/usage``,
    which reads Claude's per-session transcripts under
    ``$HOME/.claude/projects/<sanitized-cwd>/``. ``_start_server`` isolates HOME to
    ``tmp/home``, so pre-seed one priced transcript for ``alpha`` there (its badge
    renders) and leave ``beta`` blank (no badge). ``usage.mode`` defaults to ``cost``,
    so no extra config is needed. Function-scoped: the seed is per-test.
    """
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    tmp = tmp_path_factory.mktemp("e2e-usage")
    alpha = (mutable_projects_tree / "alpha").resolve()
    transcript_dir = tmp / "home" / ".claude" / "projects" / sanitize_cwd(alpha)
    transcript_dir.mkdir(parents=True)
    # 200k input + 100k output on sonnet → ≈$2.10 (0.2·$3 + 0.1·$15), a clearly non-zero badge.
    (transcript_dir / "seed.jsonl").write_text(
        json.dumps(
            {
                "message": {
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 200000, "output_tokens": 100000},
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    yield from _start_server(tmp, mutable_projects_tree)


@pytest.fixture
def external_session_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A clauster that sees one EXTERNAL working session in ``alpha``.

    The fake ``claude agents --json`` returns (via ``FAKE_CLAUDE_AGENTS``) a session
    whose cwd is ``alpha`` but which Clauster never started, so
    :func:`inspector.reconcile` attributes it ``EXTERNAL`` → the dashboard shows the
    "External session active" indicator. A 1s ``agents_json_poll_interval_seconds``
    (the first ``poll_once`` runs at loop start) makes it appear within a poll.
    """
    tmp = tmp_path_factory.mktemp("e2e-external")
    alpha = (mutable_projects_tree / "alpha").resolve()
    agents = json.dumps(
        [
            {
                "pid": 999999,  # not a real clauster bridge → reconcile() marks it EXTERNAL
                "cwd": str(alpha),
                "kind": "interactive",  # a bridge-eligible kind (not background)
                "state": "running",  # non-terminal
                "startedAt": 1735689600000,  # epoch ms (the model rejects an ISO string)
                "sessionId": "e2e-external-0000",
            }
        ]
    )
    # Poll agents --json every 1s (default 300) so the cross-check lands promptly.
    yield from _start_server(
        tmp,
        mutable_projects_tree,
        extra="  agents_json_poll_interval_seconds: 1\n",
        extra_env={"FAKE_CLAUDE_AGENTS": agents},
    )


@pytest.fixture
def tracked_session_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A bridge-capable clauster whose ``agents --json`` list a test writes after startup.

    The fake re-reads ``FAKE_CLAUDE_AGENTS_FILE`` (``<state_dir>/../agents.json``) on
    every call, so a test can start a bridge, learn its ``bridge_pid``, and then list a
    session owned by that pid: reconcile attributes it TRACKED to the bridge, and the
    dashboard shows it in the bridge's live-session list (backlog TASK-269). The 1s
    poll makes it land within a poll. Function-scoped, like ``bridge_server``, with the
    same bridge teardown.
    """
    tmp = tmp_path_factory.mktemp("e2e-tracked")
    yield from _start_reaped_server(
        tmp,
        mutable_projects_tree,
        extra="  agents_json_poll_interval_seconds: 1\n",
        extra_env={"FAKE_CLAUDE_AGENTS_FILE": str(tmp / "agents.json")},
        child_pid_file=None,
    )


@pytest.fixture
def session_child_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """Like ``tracked_session_server``, with a real session child under each bridge.

    ``FAKE_CLAUDE_SESSION_CHILD_FILE`` makes the fake bridge start one child process and
    write its pid to ``<state_dir>/../session-child.pid``, the way a real standard bridge
    runs each session as its own ``claude`` child. A test lists that pid in
    ``agents.json`` to get a session that the metrics sampler can place inside the
    bridge's process tree (backlog TASK-342). Metrics refresh every second.

    Teardown stops what the test started, pass or fail (:func:`_start_reaped_server`).
    The child keeps its bridge parent, so it is in the captured tree with the bridge.
    """
    tmp = tmp_path_factory.mktemp("e2e-session-child")
    yield from _start_reaped_server(
        tmp,
        mutable_projects_tree,
        extra="  agents_json_poll_interval_seconds: 1\nmetrics:\n  poll_seconds: 1\n",
        extra_env={
            "FAKE_CLAUDE_AGENTS_FILE": str(tmp / "agents.json"),
            "FAKE_CLAUDE_SESSION_CHILD_FILE": str(tmp / "session-child.pid"),
        },
        child_pid_file=tmp / "session-child.pid",
    )


def _start_reaped_server(
    tmp: Path,
    projects_root: Path,
    extra: str = "",
    extra_env: dict[str, str] | None = None,
    *,
    child_pid_file: Path | None,
) -> Iterator[Server]:
    """Run :func:`_start_server`, then stop every bridge the test left running.

    ``SessionRunner.shutdown()`` leaves bridges running by design, so stopping the server
    alone would leave each fake bridge, and any session child, sleeping for up to ten
    minutes. Teardown runs pass or fail. It captures the server's process tree while the
    server is up, stops the server, then kills what it captured; see
    :func:`_reap_bridge_trees`, which fails the test loudly if any of them survives.
    ``child_pid_file`` is where the fake writes its session child's pid, which lets
    :func:`_capture_gap` prove the capture complete; None when the fixture has no child.
    """
    server_gen = _start_server(tmp, projects_root, extra, extra_env)
    server = next(server_gen)
    try:
        yield server
    finally:
        # Capture the server's process tree while it is up, then stop the server (its own
        # `finally`), then kill and wait for what was captured. Nested, so neither a failed
        # capture nor a failed server stop skips the reap; the completeness verdict is
        # raised only after the reap, so it cannot leak what the capture did find.
        captured: list[psutil.Process] = []
        gap: str | None = None
        try:
            captured = _server_descendants(server)
            gap = _capture_gap(server, captured, child_pid_file)
        finally:
            try:
                server_gen.close()
            finally:
                _reap_bridge_trees(captured)
        if gap:
            pytest.fail(gap)


def _server_descendants(server: Server) -> list[psutil.Process]:
    """Return every process the test server started: its bridges and their trees.

    Taken from the server process's own tree, so nothing outside it can be named: not a
    stale ``bridge_pid`` of a stopped row, and never the live dogfood service or its
    bridges that share this host. Empty when the server already exited: its children
    were reparented away, and only a name match could find them, which is never used.
    """
    assert server.proc is not None
    if server.proc.poll() is not None:
        return []
    with contextlib.suppress(psutil.Error):
        return psutil.Process(server.proc.pid).children(recursive=True)
    return []


def _capture_gap(
    server: Server, captured: list[psutil.Process], child_pid_file: Path | None
) -> str | None:
    """Return why the capture may have missed a process, or None when it is complete.

    Every live bridge and keeper that the server's own records name, and the session
    child, which is a grandchild of the server, must be in the captured tree. A live
    process outside it fails the test, which proves the capture is complete rather than
    empty by accident. A recorded pid counts as live only when its start time matches the
    record, so a recycled pid is never taken for a bridge.
    """
    assert server.proc is not None
    if server.proc.poll() is not None:
        return "the server exited during the test; its bridges could not be stopped"
    captured_pids = {p.pid for p in captured}
    missed = [pid for pid in _recorded_live_pids(server) if pid not in captured_pids]
    if missed:
        return f"recorded bridge processes {missed} are running outside the server's tree"
    if child_pid_file is None or not child_pid_file.exists():
        return None
    child = int(child_pid_file.read_text(encoding="utf-8"))
    if child not in captured_pids and psutil.pid_exists(child):
        return f"session child {child} is running outside the server's tree"
    return None


def _recorded_live_pids(server: Server) -> list[int]:
    """Return the bridge and keeper pids in ``/api/instances`` that are still the same process.

    Each row carries the pid with its start time, the pair that ``is_live_process`` checks,
    so a stopped row whose pid a new process now holds is not returned.
    """
    with urllib.request.urlopen(server.url + "/api/instances", timeout=10) as res:  # noqa: S310
        rows = json.load(res)
    live: list[int] = []
    for row in rows:
        for half in ("bridge", "keeper"):
            pid = row.get(f"{half}_pid")
            if pid and is_live_process(
                pid,
                row.get(f"{half}_proc_start"),
                start_ticks=row.get(f"{half}_start_ticks"),
                boot_id=row.get(f"{half}_boot_id"),
            ):
                live.append(pid)
    return live


def _reap_bridge_trees(procs: list[psutil.Process], timeout: float = 15.0) -> None:
    """Kill ``procs`` and wait for every one to exit; fail loudly if any survives.

    The server is already stopped, so each bridge is an orphan that the OS reaps (no
    zombie for ``wait_procs`` to wait on). That needs a reaping init, which a CI runner
    and this host have; in a container whose PID 1 does not reap, this would fail with
    a zombie, which is a false alarm, not a leak. psutil's ``kill`` refuses a pid that a
    new process now holds, so a recycled pid is never signalled.
    """
    for p in procs:
        with contextlib.suppress(psutil.Error):
            p.kill()
    _gone, alive = psutil.wait_procs(procs, timeout=timeout)
    if alive:
        pytest.fail(f"bridge teardown left processes running: {alive}")


@pytest.fixture
def adoptable_external_server(
    tmp_path_factory: pytest.TempPathFactory, mutable_projects_tree: Path
) -> Iterator[Server]:
    """A clauster seeing ONE live external *standard* bridge in ``alpha`` — adoptable (#330).

    Adoption is gated on the real checks (``runner.adopt``): a live process whose
    cmdline is the standard ``remote-control`` subcommand form AND an Anthropic
    ``bridge-pointer.json`` whose pid + procStart match it. Stage both for real,
    **after the server is up** — ``rediscover()`` auto-adopts a live pointer bridge
    at startup, so pre-staging would make the session managed before the page ever
    loads and no Adopt affordance would render:

    1. start the server with ``FAKE_CLAUDE_AGENTS_FILE`` pointing at a not-yet-written
       file (the fake re-reads it on every ``agents --json`` call → post-start mutable);
    2. spawn the fake ``claude remote-control`` as a long-running subprocess with
       cwd ``alpha`` (its cmdline passes ``is_standard_bridge_cmdline``);
    3. read its start-jiffies from ``/proc/<pid>/stat`` (the pointer's ``procStart``
       unit) and write the pointer under the isolated HOME;
    4. write the agents file so the next 1s cross-check attributes EXTERNAL.

    Teardown kills the spawned fake by its captured Popen handle (its own PID —
    never a name match).
    """
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    tmp = tmp_path_factory.mktemp("e2e-adopt")
    alpha = (mutable_projects_tree / "alpha").resolve()
    ext_dir = tmp / "external"
    ext_dir.mkdir()
    agents_file = ext_dir / "agents.json"

    server_gen = _start_server(
        tmp,
        mutable_projects_tree,
        extra="  agents_json_poll_interval_seconds: 1\n",
        extra_env={"FAKE_CLAUDE_AGENTS_FILE": str(agents_file)},
    )
    server = next(server_gen)
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(  # noqa: S603 — fixed fixture argv, no user input
            [
                sys.executable,
                str(FAKE_CLAUDE),
                "remote-control",
                "--debug-file",
                str(ext_dir / "external-bridge.log"),
            ],
            cwd=alpha,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # procStart is Linux start-jiffies: field 22 of /proc/<pid>/stat. Split off
        # "pid (comm" at the LAST ')' (comm may contain spaces/parens), leaving
        # fields 3.. — so index 19 is field 22.
        stat = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
        jiffies = stat.rsplit(")", 1)[1].split()[19]
        ptr_dir = tmp / "home" / ".claude" / "projects" / sanitize_cwd(alpha)
        ptr_dir.mkdir(parents=True, exist_ok=True)
        (ptr_dir / "bridge-pointer.json").write_text(
            json.dumps(
                {
                    "sessionId": "e2e-adopt-0000",
                    "environmentId": "env-e2e-adopt",
                    "source": "e2e",
                    "pid": proc.pid,
                    "procStart": jiffies,
                }
            ),
            encoding="utf-8",
        )
        agents_file.write_text(
            json.dumps(
                [
                    {
                        "pid": proc.pid,
                        "cwd": str(alpha),
                        "kind": "interactive",
                        "state": "running",
                        "startedAt": 1735689600000,
                        "sessionId": "e2e-adopt-0000",
                    }
                ]
            ),
            encoding="utf-8",
        )
        yield server
    finally:
        # The server teardown must run even if the fake-bridge kill/wait raises
        # (e.g. TimeoutExpired) — a leaked server holds its port and surfaces as
        # confusing collision flakiness in later tests.
        try:
            if proc is not None:
                proc.kill()
                proc.wait(timeout=10)
        finally:
            # Drive the _start_server generator's own teardown (server shutdown).
            server_gen.close()
