"""Tests for the PTY keeper (true-resume sidecar). POSIX only — there is no `pty` on Windows."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty keeper is POSIX-only")

# A fake bridge: prints a connect URL (the keeper scrapes it off the PTY), then
# idles until signalled — the flag-form bridge's shape, minus the real network.
_FAKE_BRIDGE = """
import signal, sys, time
sys.stdout.write("Continue at https://claude.ai/code/session_01KEEPERTESTAAAAAAAAAA\\r\\n")
sys.stdout.flush()
stop = {"v": False}
signal.signal(signal.SIGINT, lambda *_: stop.__setitem__("v", True))
signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("v", True))
for _ in range(2400):
    if stop["v"]:
        break
    time.sleep(0.05)
"""


def _read(sidecar: Path) -> dict:
    try:
        return json.loads(sidecar.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def test_keeper_publishes_pid_and_connect_url(tmp_path: Path) -> None:
    """The keeper runs the bridge under a PTY and writes a discoverable sidecar."""
    bridge = tmp_path / "fake_bridge.py"
    bridge.write_text(_FAKE_BRIDGE)
    sidecar = tmp_path / "k.json"
    keeper = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "clauster.pty_keeper",
            "--sidecar",
            str(sidecar),
            "--",
            sys.executable,
            str(bridge),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # mimic Clauster's detached launch
    )
    try:
        info: dict = {}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            info = _read(sidecar)
            if info.get("connect_url"):
                break
            time.sleep(0.1)

        assert info.get("state") == "ready"
        assert info.get("connect_url") == "https://claude.ai/code/session_01KEEPERTESTAAAAAAAAAA"
        assert info.get("session_id") == "session_01KEEPERTESTAAAAAAAAAA"
        assert isinstance(info.get("bridge_pid"), int)
        assert info["bridge_pid"] != keeper.pid  # the bridge is the keeper's child
        assert info.get("keeper_pid") == keeper.pid

        # Stopping the bridge (what Clauster does) makes the keeper self-exit.
        os.kill(info["bridge_pid"], signal.SIGINT)
        keeper.wait(timeout=10)
        assert _read(sidecar).get("state") == "exited"
    finally:
        if keeper.poll() is None:
            try:
                os.killpg(os.getpgid(keeper.pid), signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            keeper.wait(timeout=5)


def test_keeper_records_error_when_bridge_cannot_spawn(tmp_path: Path) -> None:
    """A bridge that fails to exec is recorded as state=error, not a hang."""
    sidecar = tmp_path / "k.json"
    rc = subprocess.run(
        [
            sys.executable,
            "-m",
            "clauster.pty_keeper",
            "--sidecar",
            str(sidecar),
            "--",
            str(tmp_path / "does-not-exist-binary"),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )
    assert rc.returncode != 0
    info = _read(sidecar)
    assert info.get("state") == "error"
    assert info.get("error")


def test_keeper_main_requires_bridge_argv(tmp_path: Path) -> None:
    """Invoking the keeper with no bridge argv after `--` is a usage error."""
    rc = subprocess.run(
        [sys.executable, "-m", "clauster.pty_keeper", "--sidecar", str(tmp_path / "k.json")],
        capture_output=True,
        timeout=15,
    )
    assert rc.returncode != 0
    assert b"bridge argv" in rc.stderr


# ----- in-process (so the keeper module is covered, unlike the subprocess tests) -----


@pytest.fixture
def _restore_sighup():
    """run_keeper sets SIGHUP=SIG_IGN in-process; restore the runner's handler after."""
    old = signal.getsignal(signal.SIGHUP)
    yield
    signal.signal(signal.SIGHUP, old)


def test_run_keeper_inprocess_scrapes_url(tmp_path: Path, _restore_sighup) -> None:
    """run_keeper scrapes the connect URL off the PTY and records the bridge's exit."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time;"
        "sys.stdout.write('at https://claude.ai/code/session_01INPROCAAAAAAAAA\\r\\n');"
        "sys.stdout.flush(); time.sleep(0.6)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path))
    assert rc == 0
    info = _read(sidecar)
    assert info["session_id"] == "session_01INPROCAAAAAAAAA"
    assert info["connect_url"].endswith("session_01INPROCAAAAAAAAA")
    assert info["state"] == "exited"
    assert isinstance(info["bridge_pid"], int)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["claude", "--remote-control", "a", "--worktree", "clauster-abcd1234"],
            "clauster-abcd1234",
        ),
        (["claude", "--remote-control", "a"], None),
        (["claude", "--worktree"], None),  # malformed: flag with no value is not a name
    ],
)
def test_worktree_from_argv(argv, expected) -> None:
    # #1241: the keeper records the `--worktree` name it launched the bridge with, read off
    # that argv rather than passed separately, so there is no second source to disagree.
    from clauster import pty_keeper

    assert pty_keeper._worktree_from_argv(argv) == expected


def test_run_keeper_records_the_worktree_name(tmp_path: Path, _restore_sighup) -> None:
    """The discovery sidecar carries the worktree name, so a keeper-only reattach can
    recover the session's real worktree instead of deriving one from a fresh id (#1241)."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    bridge = [sys.executable, "-c", "pass", "--worktree", "clauster-0a1b2c3d"]
    assert pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path)) == 0
    assert _read(sidecar)["worktree_name"] == "clauster-0a1b2c3d"


def test_run_keeper_keeps_its_own_unpack_dir_fresh(
    tmp_path: Path, _restore_sighup, monkeypatch
) -> None:
    """A frozen keeper is its own one-file instance (TASK-503), so it re-stamps its OWN
    unpack dir against an age-based temp cleanup while it drains, as the server does (#1663)."""
    from clauster import frozen_bundle, pty_keeper

    unpack = tmp_path / "_MEIkeeper"
    (unpack / "lib").mkdir(parents=True)
    lib = unpack / "lib" / "_lzma.so"
    lib.write_bytes(b"")
    old = time.time() - 20 * 86400  # older than the 10-day /tmp cleanup
    for path in (unpack, unpack / "lib", lib):
        os.utime(path, (old, old))
    monkeypatch.setattr(frozen_bundle, "unpack_dir", lambda: unpack)
    monkeypatch.setattr(frozen_bundle, "REFRESH_INTERVAL_SECONDS", 0.0)
    bridge = [sys.executable, "-c", "import time; time.sleep(1.2)"]
    assert pty_keeper.run_keeper(bridge, tmp_path / "k.json", cwd=str(tmp_path)) == 0
    assert lib.stat().st_mtime > old + 86400
    assert unpack.stat().st_mtime > old + 86400


def test_run_keeper_stamps_nothing_off_the_binary(
    tmp_path: Path, _restore_sighup, monkeypatch
) -> None:
    """A source install unpacks nothing, so the keeper never builds a refresh walk."""
    from clauster import frozen_bundle, pty_keeper

    refreshed: list = []
    monkeypatch.setattr(frozen_bundle, "unpack_dir", lambda: None)
    monkeypatch.setattr(frozen_bundle, "REFRESH_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        frozen_bundle.BundleGuard, "refresh", lambda self: refreshed.append(self) or 0
    )
    bridge = [sys.executable, "-c", "import time; time.sleep(0.8)"]
    assert pty_keeper.run_keeper(bridge, tmp_path / "k.json", cwd=str(tmp_path)) == 0
    assert refreshed == []


def test_run_keeper_scrapes_url_from_screen_when_raw_fragments_it(
    tmp_path: Path, _restore_sighup
) -> None:
    """#665: with the live tap on (120x40 PTY), claude prints the connect URL via
    cursor-positioning escapes that fragment the raw byte stream — the raw regex (and a plain
    ANSI-strip) miss it. The keeper recovers it from the pyte-reassembled screen and publishes
    it to the discovery sidecar so the dashboard surfaces 'Open in Claude' instead of nothing."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    # Emit the URL fragmented like the captured failure: "...cod" + a wrong char, then a
    # cursor-reposition (\x1b[22G = column 22) back over it, overwritten with "e/session_…".
    # Raw bytes read "...codX\x1b[22Ge/session_…" — regex misses, ANSI-strip leaves "codXe/…"
    # which also misses; only the emulator renders the whole "code/session_…" line.
    bridge = [
        sys.executable,
        "-c",
        "import sys,time;"
        "sys.stdout.buffer.write("
        "b'start\\r\\nhttps://claude.ai/codX\\x1b[22Ge/session_01SCREENSCRAPE665\\r\\n');"
        "sys.stdout.flush(); time.sleep(0.6)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path), screen_sidecar=screen)
    assert rc == 0
    info = _read(sidecar)
    assert info["session_id"] == "session_01SCREENSCRAPE665"
    assert info["connect_url"] == "https://claude.ai/code/session_01SCREENSCRAPE665"


def test_run_keeper_inprocess_spawn_failure(tmp_path: Path, _restore_sighup) -> None:
    """A bridge that can't be exec'd is recorded as an error, not raised."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    rc = pty_keeper.run_keeper([str(tmp_path / "nope")], sidecar, cwd=str(tmp_path))
    assert rc != 0
    assert _read(sidecar)["state"] == "error"


def test_main_strips_leading_separator(tmp_path: Path, _restore_sighup) -> None:
    """main() drops the `--` separator argparse keeps in REMAINDER before exec."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    rc = pty_keeper.main(["--sidecar", str(sidecar), "--", sys.executable, "-c", "pass"])
    assert rc == 0
    assert _read(sidecar)["state"] == "exited"


def test_main_requires_bridge_argv_inprocess(tmp_path: Path) -> None:
    """No bridge argv after the options is a usage error, not a hang."""
    from clauster import pty_keeper

    with pytest.raises(SystemExit):
        pty_keeper.main(["--sidecar", str(tmp_path / "k.json")])


def test_main_loads_managed_deps_dir_before_building_the_screen(
    tmp_path: Path, monkeypatch
) -> None:
    """The keeper puts `<state_dir>/deps` on sys.path (frozen) before it builds the screen (#1486).

    The keeper is dispatched before the server's own `add_deps_dir_to_sys_path`, so without
    this a `clauster deps install pty`'d pyte never loads in the frozen binary's keeper and
    the live terminal stays blank while `doctor` reports pyte available. Frozen-simulated so
    the managed dir is actually consulted; `run_keeper` (which constructs `PtyScreen`) is
    stubbed to snapshot sys.path AT its call, proving the add happened first.
    """
    from clauster import deps, pty_keeper

    state_dir = tmp_path / "state"
    managed = state_dir / "deps"
    managed.mkdir(parents=True)
    # add_deps_dir_to_sys_path is a no-op off-frozen; simulate the standalone binary.
    monkeypatch.setattr(pty_keeper.deps, "is_frozen", lambda: True)
    seen: dict = {}
    real_add = deps.add_deps_dir_to_sys_path

    def _spy_add(sd: object) -> None:
        seen["state_dir"] = sd
        real_add(sd)

    monkeypatch.setattr(pty_keeper.deps, "add_deps_dir_to_sys_path", _spy_add)
    captured_path: list[str] = []

    def _stub_run_keeper(bridge_argv, sidecar, cwd=None, screen_sidecar=None):
        captured_path.extend(sys.path)
        return 0

    monkeypatch.setattr(pty_keeper, "run_keeper", _stub_run_keeper)
    try:
        rc = pty_keeper.main(
            ["--sidecar", str(tmp_path / "k.json"), "--state-dir", str(state_dir), "--", "claude"]
        )
        assert rc == 0
        assert seen["state_dir"] == state_dir
        # It was on sys.path by the time run_keeper (which builds PtyScreen) was reached.
        assert str(managed) in captured_path
    finally:
        while str(managed) in sys.path:
            sys.path.remove(str(managed))


def test_main_without_state_dir_never_touches_sys_path(tmp_path: Path, monkeypatch) -> None:
    """A keeper launched with no `--state-dir` (a hand-launch) skips the deps add (#1486)."""
    from clauster import pty_keeper

    called: list[object] = []
    monkeypatch.setattr(pty_keeper.deps, "add_deps_dir_to_sys_path", lambda sd: called.append(sd))
    monkeypatch.setattr(pty_keeper, "run_keeper", lambda *a, **k: 0)
    rc = pty_keeper.main(["--sidecar", str(tmp_path / "k.json"), "--", "claude"])
    assert rc == 0
    assert called == []


def test_proc_start_pair_is_derived_from_one_read_and_degrades_together(monkeypatch) -> None:
    """The sidecar's two start values come from ONE /proc read, and fail as a unit.

    Two independent samples can straddle a death plus pid recycle and describe different
    processes — a pair the reattach's 1-hour epoch conjunct would then authenticate on the
    recycled occupant (#1399).
    """
    from clauster import pty_keeper

    monkeypatch.setattr("clauster.procutil.proc_start_ticks", lambda _pid: 770579)
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda ticks: 1000.0 + ticks)
    assert pty_keeper._proc_start_pair(1234) == (770579 + 1000.0, 770579)

    # A host that cannot express boot time: `jiffies_to_epoch` answers None, and the ticks
    # still travel — they are the half that matters, and a pair with no epoch simply skips
    # the start-time check the way it always did.
    monkeypatch.setattr("clauster.procutil.jiffies_to_epoch", lambda _ticks: None)
    assert pty_keeper._proc_start_pair(1234) == (None, 770579)

    # An UNEXPECTED raise degrades to the honest unknown rather than aborting the keeper's
    # first sidecar write — the reason this wrapper exists at all.
    def _boom(_pid):
        raise RuntimeError("psutil exploded")

    monkeypatch.setattr("clauster.procutil.proc_start_pair", _boom)
    assert pty_keeper._proc_start_pair(1234) == (None, None)

    # No ticks (non-Linux, unreadable /proc) -> the pre-#1399 direct epoch sample.
    monkeypatch.undo()
    monkeypatch.setattr("clauster.procutil.proc_start_ticks", lambda _pid: None)
    monkeypatch.setattr("clauster.procutil.proc_create_time", lambda _pid: 555.0)
    assert pty_keeper._proc_start_pair(1234) == (555.0, None)


def test_write_sidecar_swallows_oserror(tmp_path: Path) -> None:
    """A sidecar write into a missing directory must never take the bridge down."""
    from clauster import pty_keeper

    pty_keeper._write_sidecar(tmp_path / "no" / "such" / "k.json", {"a": 1})  # no raise


def test_run_keeper_openpty_failure(tmp_path: Path, monkeypatch, _restore_sighup) -> None:
    """A PTY allocation failure is recorded as an error and returned, not raised."""
    import pty as _pty

    from clauster import pty_keeper

    def _boom():
        raise OSError("no ptys available")

    monkeypatch.setattr(_pty, "openpty", _boom)
    sidecar = tmp_path / "k.json"
    rc = pty_keeper.run_keeper([sys.executable, "-c", "pass"], sidecar, cwd=str(tmp_path))
    assert rc == 70
    assert _read(sidecar)["state"] == "error"


def test_run_keeper_url_timeout(tmp_path: Path, monkeypatch, _restore_sighup) -> None:
    """If the bridge never prints a URL, the keeper stops buffering and still exits cleanly."""
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_URL_TIMEOUT", 0.2)
    sidecar = tmp_path / "k.json"
    rc = pty_keeper.run_keeper(
        [sys.executable, "-c", "import time; time.sleep(0.6)"], sidecar, cwd=str(tmp_path)
    )
    assert rc == 0
    info = _read(sidecar)
    assert info["connect_url"] is None
    assert info["state"] == "exited"


def test_run_keeper_swallows_oserror_closing_master_on_exit(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """The teardown ``os.close(master)`` is best-effort: an OSError there (a double-close /
    already-reaped fd) must be swallowed so the keeper still returns the bridge's rc, never
    raising out of run_keeper. Mirrors the atomicio double-close swallow."""
    import pty as _pty

    from clauster import pty_keeper

    real_openpty = _pty.openpty
    master_box: list[int] = []

    def _capture_openpty():
        master, slave = real_openpty()
        master_box[:] = [master]
        return master, slave

    real_close = os.close

    def _close(fd):  # raise only for the captured master fd's teardown close
        if master_box and fd == master_box[0]:
            master_box.clear()  # one-shot: don't re-fire if the fd number is reused before restore
            real_close(fd)  # actually close it so the fd does not leak in this process
            raise OSError("master already closed")
        return real_close(fd)

    monkeypatch.setattr(_pty, "openpty", _capture_openpty)
    monkeypatch.setattr(pty_keeper.os, "close", _close)

    sidecar = tmp_path / "k.json"
    # short-lived bridge: exits on its own so run_keeper reaches the teardown close
    rc = pty_keeper.run_keeper(
        [sys.executable, "-c", "import time; time.sleep(0.3)"], sidecar, cwd=str(tmp_path)
    )

    assert rc == 0  # the OSError on the master teardown close was swallowed, rc still returned
    assert _read(sidecar)["state"] == "exited"


def test_run_keeper_drains_output_after_url_found(tmp_path: Path, _restore_sighup) -> None:
    """Output arriving AFTER the connect URL is still drained (the post-URL chunk arm)."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time;"
        "sys.stdout.write('at https://claude.ai/code/session_01POSTURLAAAAAAAA\\r\\n');"
        "sys.stdout.flush(); time.sleep(0.2);"
        "sys.stdout.write('more output after the url\\r\\n'); sys.stdout.flush(); time.sleep(0.2)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path))
    assert rc == 0
    info = _read(sidecar)
    assert info["session_id"] == "session_01POSTURLAAAAAAAA"  # URL scraped from the first chunk
    assert info["state"] == "exited"  # the later chunk was drained without re-scanning


def test_run_keeper_tolerates_empty_read(tmp_path: Path, monkeypatch, _restore_sighup) -> None:
    """An empty master read (EOF/POLLHUP while the bridge is briefly still alive) is a no-op."""
    import os as _os

    from clauster import pty_keeper

    real_read = _os.read
    state = {"first": True}

    def fake_read(fd: int, n: int) -> bytes:
        # Target only the master drain read (it uses a 65536 buffer); return one empty read
        # WITHOUT consuming, so the real bytes are still there for the next (real) read.
        if n == 65536 and state["first"]:
            state["first"] = False
            return b""
        return real_read(fd, n)

    monkeypatch.setattr(pty_keeper.os, "read", fake_read)
    sidecar = tmp_path / "k.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time; sys.stdout.write('hi\\r\\n'); sys.stdout.flush(); time.sleep(0.3)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path))
    assert rc == 0  # the empty read was tolerated; the bridge ran to a clean exit
    assert _read(sidecar)["state"] == "exited"


def test_run_keeper_backs_off_on_a_blocking_read(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """A transient BlockingIOError from the master read backs off and retries, not crashes."""
    import os as _os

    from clauster import pty_keeper

    real_read = _os.read
    state = {"first": True}

    def fake_read(fd: int, n: int) -> bytes:
        # One transient BlockingIOError on the master drain read (65536 buffer), then real.
        # On Linux the nonblocking master raises this between chunks, covering the
        # except+backoff branch; macOS pty timing doesn't, so without this patch that branch
        # is Linux-only. Raise WITHOUT consuming so the real bytes remain for the retry.
        if n == 65536 and state["first"]:
            state["first"] = False
            raise BlockingIOError("resource temporarily unavailable")
        return real_read(fd, n)

    monkeypatch.setattr(pty_keeper.os, "read", fake_read)
    sidecar = tmp_path / "k.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time; sys.stdout.write('hi\\r\\n'); sys.stdout.flush(); time.sleep(0.3)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path))
    assert rc == 0  # the transient error was tolerated; the bridge ran to a clean exit
    assert _read(sidecar)["state"] == "exited"


# ----- live-screen tap (#534) -----------------------------------------------


def test_run_keeper_writes_redacted_screen_sidecar(tmp_path: Path, _restore_sighup) -> None:
    """With a screen sidecar, the keeper republishes a redacted, cells-only frame (#534)."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time;"
        "sys.stdout.write('hello sk-abcdef0123456789 world\\r\\n');"
        "sys.stdout.flush(); time.sleep(0.6)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path), screen_sidecar=screen)
    assert rc == 0
    frame = _read(screen)
    assert frame["state"] == "exited"  # the final flush ran on bridge exit
    assert frame["seq"] >= 1
    joined = "".join(frame["screen"]["rows"])
    assert "hello" in joined and "world" in joined  # rendered cells, not raw bytes
    assert "sk-abcdef0123456789" not in joined and "<redacted>" in joined  # secret masked
    assert frame["screen"]["cols"] == 120 and frame["screen"]["rows_count"] == 40


def test_run_keeper_sets_pty_winsize_to_screen_geometry(tmp_path: Path, _restore_sighup) -> None:
    """With the tap on, the bridge's PTY is sized to the pyte geometry (#534): the TUI then
    redraws against the same rows the screen models, so its cursor-addressed footer can't
    leave stale duplicates. The bridge reports the size it actually sees on its PTY."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    bridge = [
        sys.executable,
        "-c",
        "import os,sys,time;"
        "ts=os.get_terminal_size(sys.stdout.fileno());"
        "sys.stdout.write('SIZE %dx%d\\r\\n' % (ts.columns, ts.lines));"
        "sys.stdout.flush(); time.sleep(0.6)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path), screen_sidecar=screen)
    assert rc == 0
    joined = "".join(_read(screen)["screen"]["rows"])
    assert "SIZE 120x40" in joined  # bridge saw the fixed 120x40 PTY (matches SCREEN_COLS/ROWS)


def test_run_keeper_tolerates_winsize_failure(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """A failed PTY winsize ioctl is best-effort: it must be swallowed, never aborting the
    spawn (#534). Raise only on TIOCSWINSZ so the child's TIOCSCTTY still works."""
    import fcntl

    from clauster import pty_keeper

    real_ioctl = fcntl.ioctl

    def _ioctl(fd, request, *a, **k):
        import termios

        if request == termios.TIOCSWINSZ:
            raise OSError("winsize nope")
        return real_ioctl(fd, request, *a, **k)

    monkeypatch.setattr("fcntl.ioctl", _ioctl)
    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    rc = pty_keeper.run_keeper(
        [sys.executable, "-c", "import time; time.sleep(0.3)"],
        sidecar,
        cwd=str(tmp_path),
        screen_sidecar=screen,
    )
    assert rc == 0  # the winsize failure was swallowed; the bridge ran normally


def test_run_keeper_screen_unavailable_without_pyte(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """Without the optional pyte extra the tap is dormant; the bridge runs normally (#534)."""
    from clauster import pty_keeper

    monkeypatch.setitem(sys.modules, "pyte", None)  # simulate pyte not installed
    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    rc = pty_keeper.run_keeper(
        [sys.executable, "-c", "import time; time.sleep(0.3)"],
        sidecar,
        cwd=str(tmp_path),
        screen_sidecar=screen,
    )
    assert rc == 0  # the bridge is unaffected by the missing optional dependency
    info = _read(screen)
    assert info["state"] == "unavailable" and "clauster[pty]" in (info.get("error") or "")
    assert _read(sidecar)["state"] == "exited"  # discovery path unaffected


def test_make_screen_records_unavailable_without_pyte(tmp_path: Path, monkeypatch) -> None:
    """_make_screen returns None and records the reason on the sidecar when pyte is absent."""
    from clauster import pty_keeper

    monkeypatch.setitem(sys.modules, "pyte", None)
    screen = tmp_path / "s.json"
    assert pty_keeper._make_screen(screen) is None
    info = _read(screen)
    assert info["state"] == "unavailable" and "clauster[pty]" in info["error"]


def test_make_screen_none_when_no_live_view_requested(tmp_path: Path) -> None:
    """_make_screen returns None (and writes nothing) when no live-view sidecar was requested.

    With the live view off the keeper keeps the default winsize — where claude prints the
    connect URL contiguously — and scrapes it from the raw bytes, so no pyte screen is built.
    """
    from clauster import pty_keeper

    assert pty_keeper._make_screen(None) is None


def test_write_screen_frame_records_render_failure(tmp_path: Path) -> None:
    """A frame-render error is recorded (not raised) and the seq still advances."""
    from clauster import pty_keeper

    class _BoomScreen:
        def frame(self):  # noqa: ANN202 — test stub
            raise RuntimeError("render boom")

    path = tmp_path / "s.json"
    seq = pty_keeper._write_screen_frame(path, _BoomScreen(), 4, "live")
    assert seq == 5  # the seq advances even on a render failure
    info = _read(path)
    assert info["state"] == "error" and "render" in info["error"] and info["screen"] is None


def test_write_screen_frame_tolerates_unserializable_frame(tmp_path: Path) -> None:
    """A frame json can't serialize (a non-OSError from _write_sidecar) must never crash."""
    from clauster import pty_keeper

    class _BadFrame:
        def frame(self):  # noqa: ANN202 — test stub
            return {"rows": [object()]}  # not JSON-serializable -> json.dumps raises TypeError

    path = tmp_path / "s.json"
    # Must not raise even though _write_sidecar's json.dumps fails on a non-OSError.
    seq = pty_keeper._write_screen_frame(path, _BadFrame(), 0, "live")
    assert seq == 1  # the seq still advances; the failed write is swallowed


def test_run_keeper_screen_throttle_skips_within_interval(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """A second update within the flush interval is debounced (the throttle skip arm)."""
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_SCREEN_FLUSH_INTERVAL", 100.0)  # force the not-elapsed arm
    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time;"
        "sys.stdout.write('first\\r\\n'); sys.stdout.flush(); time.sleep(0.15);"
        "sys.stdout.write('second\\r\\n'); sys.stdout.flush(); time.sleep(0.3)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path), screen_sidecar=screen)
    assert rc == 0
    # The mid-loop second write is throttled (skipped) within the 100s interval, but the exit
    # frame still flushes the final state — so both lines are present in the terminal frame.
    frame = _read(screen)
    assert frame["state"] == "exited"
    joined = "".join(frame["screen"]["rows"])
    assert "first" in joined and "second" in joined


def test_keeper_drain_does_not_run_two_slow_renders_back_to_back(
    tmp_path: Path, monkeypatch
) -> None:
    """The flush interval is idle time AFTER a render, so slow renders cannot run back to back.

    #1508 review: the stamp was taken before the render. A render slower than the interval left
    the next dirty tick already due, so the drain loop rendered again at once and spent its
    time rendering instead of reading the PTY. The clock here only moves inside a render.
    """
    from clauster import pty_keeper

    clock = [100.0]
    monkeypatch.setattr(pty_keeper.time, "monotonic", lambda: clock[0])
    renders = []

    def slow_render(path, screen, seq, state):  # noqa: ANN001,ANN202 -- test stub
        renders.append(clock[0])
        clock[0] += 0.5  # twice `_SCREEN_FLUSH_INTERVAL`
        return seq + 1

    monkeypatch.setattr(pty_keeper, "_write_screen_frame", slow_render)
    drain = pty_keeper._KeeperDrain(
        {}, tmp_path / "k.json", _fresh_screen(), tmp_path / "s.json", debug_log=None
    )
    drain._url_found = True  # keep the URL-timeout arm out of this test
    for _ in range(3):
        drain._dirty = True  # a fresh chunk arrived between ticks
        drain.tick()
    assert len(renders) == 1  # stamped before the render, all three ticks rendered
    clock[0] += pty_keeper._SCREEN_FLUSH_INTERVAL  # idle time passes
    drain.tick()
    assert len(renders) == 2


def test_make_screen_records_error_on_generic_failure(tmp_path: Path, monkeypatch) -> None:
    """A non-pyte setup failure is recorded as `error` (not raised, not `unavailable`)."""
    from clauster import pty_keeper

    def _boom():
        raise RuntimeError("emulator setup exploded")

    monkeypatch.setattr(pty_keeper, "PtyScreen", _boom)
    screen = tmp_path / "s.json"
    assert pty_keeper._make_screen(screen) is None
    info = _read(screen)
    assert info["state"] == "error" and "screen init" in info["error"]


def test_run_keeper_tap_failure_never_kills_bridge(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:
    """A screen-tap feed() error disables the tap silently; the bridge runs to a clean exit."""
    from clauster import pty_keeper

    class _BoomFeed:
        def feed(self, data):  # noqa: ANN001, ANN202 — test stub
            raise RuntimeError("feed boom")

        def frame(self):  # noqa: ANN202 — test stub
            return {}

    monkeypatch.setattr(pty_keeper, "_make_screen", lambda screen_sidecar: _BoomFeed())
    sidecar = tmp_path / "k.json"
    screen = tmp_path / "k.screen.json"
    bridge = [
        sys.executable,
        "-c",
        "import sys,time; sys.stdout.write('hi\\r\\n'); sys.stdout.flush(); time.sleep(0.3)",
    ]
    rc = pty_keeper.run_keeper(bridge, sidecar, cwd=str(tmp_path), screen_sidecar=screen)
    assert rc == 0  # the bridge completed despite the tap blowing up
    assert _read(sidecar)["state"] == "exited"  # discovery path unaffected
    # The disable is recorded as a terminal `error` status, not a silently-frozen `live` frame.
    disabled = _read(screen)
    assert disabled["state"] == "error" and "feed" in disabled["error"]
    assert disabled["screen"] is None


def test_keeper_drain_feed_failure_without_tap_disables_screen(tmp_path: Path) -> None:
    """A feed() error with a screen but no live-view tap disables the screen and never writes."""
    from clauster import pty_keeper

    class _BoomFeed:
        def feed(self, data):  # noqa: ANN001, ANN202 — test stub
            raise RuntimeError("feed boom")

    base: dict[str, object] = {"state": "starting"}
    drain = pty_keeper._KeeperDrain(base, tmp_path / "k.json", _BoomFeed(), None, debug_log=None)
    assert drain._tap is None  # no screen_sidecar => no tap, exercising the False branch

    drain.feed(b"not a url\r\n")

    assert drain._screen is None  # the raising screen was disabled
    assert not (tmp_path / "k.json").exists()  # no sidecar write on a non-URL chunk


# --- a sequence pyte rejects keeps the screen (#1357) -----------------------------------
#
# `pyte` raises on ordinary sequences (a modified cursor key is a `TypeError`, an
# out-of-range erase an `UnboundLocalError`). The keeper used to answer that by disabling BOTH
# screen consumers for the rest of the session. `PtyScreen.feed` now absorbs the fault and
# returns it, and the drain logs it once and keeps both consumers.
_REJECTED_SEQUENCE = b"\x1b[1;2C"


def test_keeper_drain_keeps_both_screen_consumers_after_a_rejected_sequence(
    tmp_path: Path, capsys
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    screen_sidecar = tmp_path / "k.screen.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _fresh_screen(), screen_sidecar, debug_log=None)

    drain.feed(_REJECTED_SEQUENCE)

    assert drain._screen is not None and drain._tap is not None  # nothing disabled
    assert drain._screen_feed_failed is False  # so no "screen could not be read" note later
    # Consumer 1, the live view: the next tick publishes a live frame, not an error status.
    drain.tick()
    frame = _read(screen_sidecar)
    assert frame["state"] == "live" and frame["screen"] is not None
    # Consumer 2, the connect-URL scrape. Positive control first: the raw leg cannot read this
    # URL, so only the screen can produce the id below.
    assert pty_keeper._RE_CONNECT_URL.search(_KEEPER_URL_SCREEN_ONLY) is None
    drain.feed(_KEEPER_URL_SCREEN_ONLY)
    assert base["session_id"] == "session_01FAULTAAAAAAAAAAAAAA"
    err = capsys.readouterr().err
    assert "rejected an escape sequence" in err and "TypeError" in err
    assert "failed and was disabled" not in err


def test_keeper_drain_reports_each_rejected_sequence_type_once(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """A TUI can emit the sequence on every redraw, so the log line must not repeat.

    Unlike the render-fault latch, a clean chunk in between does not re-arm it: the screen is
    healthy throughout, so a second report of the same error would say nothing new. A
    different error type is a different defect, so it gets its own line.
    """
    from clauster import pty_keeper

    drain = pty_keeper._KeeperDrain({}, tmp_path / "k.json", _fresh_screen(), None, debug_log=None)
    for chunk in (
        _REJECTED_SEQUENCE,  # TypeError: reported
        b"ordinary output\r\n",
        _REJECTED_SEQUENCE,  # TypeError again: not reported
        b"\x1b[4J",  # UnboundLocalError: reported
        b"\x1b[4K",  # UnboundLocalError again: not reported
        _REJECTED_SEQUENCE,
    ):
        drain.feed(chunk)

    assert drain._screen is not None
    err = capsys.readouterr().err
    assert err.count("rejected an escape sequence") == 2
    assert err.count("TypeError") == 1 and err.count("UnboundLocalError") == 1


def test_keeper_drain_notes_a_rejected_sequence_that_ate_the_connect_url(
    tmp_path: Path,
) -> None:
    """Fault and URL in ONE chunk: pyte drops the URL, so the deadline must say why.

    The URL is the cursor-fragmented shape, so the raw leg cannot read it either (positive
    control below). Without the latch the row promotes to `ready` with no link and no note.
    """
    from clauster import pty_keeper

    chunk = _REJECTED_SEQUENCE + _KEEPER_URL_SCREEN_ONLY
    assert pty_keeper._RE_CONNECT_URL.search(chunk) is None  # only the screen could read it

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _fresh_screen(), None, debug_log=None)
    drain.feed(chunk)
    assert "session_id" not in base  # pyte dropped the rest of the chunk, URL included
    drain._deadline = time.monotonic() - 1
    drain.tick()

    assert base["state"] == "ready"
    # The screen stayed readable, so the note says output was skipped, not that the screen
    # could not be read.
    assert base["note"] == pty_keeper._SEQUENCE_FAULT_NOTE
    assert _read(sidecar)["note"] == pty_keeper._SEQUENCE_FAULT_NOTE


def test_keeper_drain_no_note_for_a_rejected_sequence_after_the_url(tmp_path: Path) -> None:
    """Control: once the URL is found, a later fault cannot have hidden it, so no note."""
    from clauster import pty_keeper

    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(
        base, tmp_path / "k.json", _fresh_screen(), None, debug_log=None
    )
    drain.feed(_KEEPER_URL_SCREEN_ONLY)
    assert base["session_id"] == "session_01FAULTAAAAAAAAAAAAAA"
    drain.feed(_REJECTED_SEQUENCE)
    drain._deadline = time.monotonic() - 1
    drain.tick()

    assert drain._screen_sequence_fault is False
    assert base["note"] is None


def test_run_keeper_conpty_keeps_the_screen_through_a_rejected_sequence(
    tmp_path: Path, monkeypatch
) -> None:
    """End to end through the ConPTY backend, which builds a screen for every keeper.

    The fake emits the rejected sequence as its own chunk and then a URL only the screen can
    reassemble. Before the fix the first chunk disabled the screen, so the id was never found
    and the live view ended on an `error` status.
    """
    from clauster import pty_keeper

    fake = _fake_conpty(
        chunks=[_REJECTED_SEQUENCE.decode(), _KEEPER_URL_SCREEN_ONLY.decode()], exit_code=0
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    screen = tmp_path / "b.screen.json"

    assert pty_keeper._run_keeper_conpty(["claude"], sidecar, None, screen) == 0

    assert _read(sidecar)["session_id"] == "session_01FAULTAAAAAAAAAAAAAA"
    final = _read(screen)
    assert final["state"] == "exited" and final["screen"] is not None


# --- pyte render fault on the keeper's connect-URL scrape (#1376) ----------------------
#
# `pyte`'s `Screen.display` raises `IndexError` when a double-width character is left
# half-overwritten. `PtyScreen.find_session_id` goes through `display`, and `_KeeperDrain.feed`
# guarded only `screen.feed` — so the fault escaped the scrape, escaped both drain loops, and
# killed the keeper. The byte string below is the 13-byte reproducer recorded by
# `fuzz/pty_screen_feed_fuzzer.py` (the same one PR #1375 used for the credential path):
# terminal control bytes and truncated UTF-8 only.
_WIDE_CHAR_FAULT = b"\x1bH\xad\x80\xe6\x80\xa0\x1b[H\xad\x80\xae"
_KEEPER_URL = b"Continue at https://claude.ai/code/session_01FAULTAAAAAAAAAAAAAA\r\n"
# The same URL, fragmented by a cursor reposition the way claude really prints it at the TUI
# winsize (#665, same shape as test_run_keeper_scrapes_url_from_screen_when_raw_fragments_it):
# the raw-bytes regex misses it, so ONLY the pyte-reassembled screen can scrape it. That is
# what makes it usable to pin the screen retry -- `_scan_connect_url` tries the raw regex
# first, so a contiguous URL never reaches `find_session_id` at all.
_KEEPER_URL_SCREEN_ONLY = (
    b"start\r\nhttps://claude.ai/codX\x1b[22Ge/session_01FAULTAAAAAAAAAAAAAA\r\n"
)


def _fresh_screen():  # noqa: ANN202 — test helper
    """A REAL `PtyScreen` at the production geometry (SCREEN_COLS x SCREEN_ROWS)."""
    from clauster.pty_screen import PtyScreen

    return PtyScreen()


class _ScriptedFaultScreen:
    """A screen that faults exactly when fed the reproducer, for multi-fault sequences.

    A REAL screen cannot express these: the reproducer only breaks a cell on the FIRST feed,
    and a second identical chunk moves the cursor and renders cleanly (measured). So "report
    once across many faults" and "report again after a clean render in between" both need a
    screen whose fault is scriptable. The trigger is the real reproducer rather than a flag,
    so the stub still reads as the thing it stands in for.
    """

    def __init__(self) -> None:
        """Start clean; each `feed` decides whether the next scrape faults."""
        self.faulting = False

    def feed(self, data: bytes) -> None:  # noqa: D102 — test stub
        self.faulting = data == _WIDE_CHAR_FAULT

    def find_session_id(self) -> str | None:  # noqa: D102 — test stub
        if self.faulting:
            raise IndexError("string index out of range")
        return None


def test_the_keeper_render_fault_reproducer_is_a_positive_control() -> None:
    """PIN: the reproducer really makes `find_session_id` raise.

    The tests below assert the guard absorbs this. If a `pyte` upgrade fixed the defect and
    nothing pinned it, they would keep passing while asserting nothing — the vacuous-green
    failure mode. This one fails instead.
    """
    screen = _fresh_screen()
    screen.feed(_WIDE_CHAR_FAULT)
    with pytest.raises(IndexError):
        screen.find_session_id()


def test_keeper_drain_degrades_a_render_fault_to_no_match(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """The scrape fault is absorbed, recorded, and reported — never a silent skip.

    The reproducer is fed AS the chunk, which is the real shape: `feed` runs `screen.feed`
    first, so it is the chunk that breaks the cell and the scrape immediately after it that
    trips over the half-overwritten character.
    """
    from clauster import pty_keeper

    base: dict[str, object] = {"state": "starting"}
    drain = pty_keeper._KeeperDrain(
        base, tmp_path / "k.json", _fresh_screen(), None, debug_log=None
    )

    drain.feed(_WIDE_CHAR_FAULT)  # would have raised IndexError out of feed()

    assert drain._screen_scan_failed is True
    assert drain._screen is not None  # NOT disabled: a render fault is transient, unlike feed()
    assert base["state"] == "starting"  # no URL, so no promotion
    err = capsys.readouterr().err
    assert "could not be rendered" in err and "IndexError" in err


def test_keeper_drain_reports_a_render_fault_once(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """At drain cadence a persistent fault must not fill the keeper log with duplicates."""
    from clauster import pty_keeper

    drain = pty_keeper._KeeperDrain(
        {}, tmp_path / "k.json", _ScriptedFaultScreen(), None, debug_log=None
    )
    for _ in range(5):
        drain.feed(_WIDE_CHAR_FAULT)

    assert drain._screen_scan_failed is True
    assert capsys.readouterr().err.count("could not be rendered") == 1


def test_keeper_drain_still_finds_the_url_after_a_render_fault(tmp_path: Path) -> None:
    """The degraded value is "no match on THIS chunk", not "give up" — the next one retries.

    The URL is the cursor-fragmented shape on purpose. `_scan_connect_url` tries the raw-bytes
    regex FIRST, so a contiguous URL would be found without `find_session_id` ever being
    called and this would pin only "the guard did not wedge the drain" — true, but weaker than
    the claim. Fragmented, the screen is the only leg that can produce the id, so a green test
    means the repaired screen really did recover.
    """
    from clauster import pty_keeper

    # Positive control: prove the raw leg cannot answer, so the assertions below can only be
    # satisfied through the screen.
    assert pty_keeper._RE_CONNECT_URL.search(_WIDE_CHAR_FAULT + _KEEPER_URL_SCREEN_ONLY) is None

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting"}
    drain = pty_keeper._KeeperDrain(base, sidecar, _fresh_screen(), None, debug_log=None)

    drain.feed(_WIDE_CHAR_FAULT)
    assert drain._screen_scan_failed is True
    drain.feed(_KEEPER_URL_SCREEN_ONLY)

    assert base["session_id"] == "session_01FAULTAAAAAAAAAAAAAA"
    assert base["state"] == "ready"
    assert _read(sidecar)["connect_url"].endswith("session_01FAULTAAAAAAAAAAAAAA")
    assert drain._screen_scan_failed is False  # a clean render clears the report latch


def test_keeper_drain_reports_a_second_fault_after_a_clean_render(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """The report latch is per RUN of faults, not per keeper.

    Never cleared, a transient fault in the first second of a long-lived keeper would
    permanently silence a genuinely different one later — the log would describe a fault that
    recovered and say nothing about the one that did not.
    """
    from clauster import pty_keeper

    drain = pty_keeper._KeeperDrain(
        {}, tmp_path / "k.json", _ScriptedFaultScreen(), None, debug_log=None
    )

    drain.feed(_WIDE_CHAR_FAULT)  # fault 1
    drain.feed(b"ordinary output\r\n")  # clean render -> latch clears
    assert drain._screen_scan_failed is False
    drain.feed(_WIDE_CHAR_FAULT)  # fault 2, a new one

    assert capsys.readouterr().err.count("could not be rendered") == 2


def test_keeper_survives_a_bridge_that_triggers_the_render_fault(
    tmp_path: Path, capsys, monkeypatch, _restore_sighup
) -> None:  # noqa: ANN001
    """End to end: the keeper must reach its terminal `exited` sidecar, not die mid-drain.

    Losing the deep link is the cheap half. Before the guard the keeper process died, so
    `finish()` never ran and the discovery sidecar was stranded at `starting`/`ready` while
    the bridge was orphaned — a lifecycle error collapsing into a misleading state
    (invariant 1). The screen only exists when the live view is requested, so
    `screen_sidecar` is what makes this path reachable at all.
    """
    from clauster import pty_keeper

    bridge = tmp_path / "faulting_bridge.py"
    # The wait is load-bearing: written back to back the two payloads land in ONE 65536-byte
    # read, so `screen.feed` sees the URL bytes too and repairs the cell before the scrape
    # runs -- the fault never happens and the test passes with or without the guard. Verified
    # by bypassing the guard: with coalesced payloads this test still passed, with separate
    # reads the keeper died mid-drain. The scrape must run on a chunk that ENDS in the
    # half-overwritten cell. A fixed sleep was not enough: on a loaded CI runner (the alpine
    # musl job) the keeper's first read came after both writes and the positive control
    # below failed. So the bridge holds the URL until the keeper has fed the first chunk.
    fed = tmp_path / "fed"
    real_feed = pty_keeper._KeeperDrain.feed

    def _feed_and_signal(self, chunk: bytes) -> None:
        real_feed(self, chunk)
        fed.touch()

    monkeypatch.setattr(pty_keeper._KeeperDrain, "feed", _feed_and_signal)
    bridge.write_text(
        "import os, sys, time\n"
        f"sys.stdout.buffer.write({_WIDE_CHAR_FAULT!r})\n"
        "sys.stdout.buffer.flush()\n"
        "deadline = time.monotonic() + 10\n"
        f"while not os.path.exists({str(fed)!r}):\n"
        "    if time.monotonic() > deadline:\n"
        "        sys.exit(3)  # the sync broke: fail `rc == 0` instead of a silent slow pass\n"
        "    time.sleep(0.01)\n"
        f"sys.stdout.buffer.write({_KEEPER_URL!r})\n"
        "sys.stdout.buffer.flush()\n"
    )
    sidecar = tmp_path / "k.json"
    rc = pty_keeper.run_keeper(
        [sys.executable, str(bridge)],
        sidecar,
        cwd=str(tmp_path),
        screen_sidecar=tmp_path / "screen.json",
    )

    assert rc == 0
    assert _read(sidecar)["state"] == "exited"
    # Positive control. Without it a coalesced read would make this test pass while testing
    # nothing -- the vacuous-green mode, and the only one of these tests that could not pin
    # its own precondition through `drain._screen_scan_failed`. This also exercises the exact
    # stderr -> `<sidecar>.log` channel the guard reports through.
    assert "could not be rendered" in capsys.readouterr().err


# -- Windows ConPTY backend (#892) -----------------------------------------------------
# Driven on POSIX against a scriptable fake pywinpty PtyProcess injected through the
# _load_pty_process seam, so the ConPTY drain/scrape/exit path is covered on the Linux
# gate. The real ConPTY (pywinpty) is exercised on the Windows VM.


class _FakeWinptyError(Exception):
    """Stand-in for pywinpty's own ``WinptyError``, which is NOT an ``OSError`` subclass."""


def _fake_conpty(
    *,
    chunks=(),
    exit_code=0,
    spawn_error=None,
    read_eof=False,
    close_raises=None,
    alive_reads=None,
    eof_at=(),
    oserror_at=(),
    winpty_error_at=(),
    isalive_raises_at=(),
    wait_error=None,
    terminate_error=None,
):
    """Build a fake pywinpty ``PtyProcess`` class scripted to emit ``chunks`` then exit.

    ``alive_reads`` models real pywinpty liveness — the OS process handle, independent of
    buffered bytes: ``isalive()`` returns False after that many ``read`` calls even while
    chunks remain, so the exit-with-buffered-tail race is representable. Left None, the
    process reports alive exactly while chunks remain (the simple case).

    ``winpty_error_at`` / ``isalive_raises_at`` / ``wait_error`` script the three native
    faults of #1389, each of which used to escape the drain loop and skip ``drain.finish``.
    The first two are keyed by 1-based *call* index (reads and ``isalive`` calls counted
    separately) so an individual arm of the loop can be targeted. ``wait()`` here returns at
    once; the REAL one is an unbounded ``isalive()`` poll, which is why the fail-closed paths
    assert it was never called rather than asserting what it returned.

    ``terminate_error`` covers the case the keeper's ``contextlib.suppress`` exists for: the
    handle is already unusable, so the kill it attempts on the way out raises too.
    """
    calls: list[dict] = []

    class _FakeConPty:
        def __init__(self) -> None:
            self._chunks = list(chunks)
            self.pid = 4321
            self._reads = 0
            self._alive_calls = 0

        @classmethod
        def spawn(cls, argv, cwd=None, env=None, dimensions=(24, 80)):
            calls.append({"argv": argv, "cwd": cwd, "env": env, "dimensions": dimensions})
            if spawn_error is not None:
                raise spawn_error
            return cls()

        def isalive(self) -> bool:
            self._alive_calls += 1
            if self._alive_calls in isalive_raises_at:
                raise _FakeWinptyError("process handle is gone")
            if alive_reads is not None:
                return self._reads < alive_reads
            return bool(self._chunks)

        def read(self, size: int = 1024) -> str:
            self._reads += 1
            if self._reads in oserror_at:
                raise OSError("conpty channel broke")  # a genuine read-channel error, not idle
            if self._reads in winpty_error_at:
                raise _FakeWinptyError("conpty channel broke")  # pywinpty's own, non-OSError
            if self._reads in eof_at:
                raise EOFError  # models an idle non-blocking read surfaced as EOFError
            if self._chunks:
                return self._chunks.pop(0)
            if read_eof:
                raise EOFError
            return ""  # non-blocking: no data available

        def terminate(self, force: bool = False) -> None:
            calls.append({"terminated": True})
            if force:
                calls.append({"forced": True})
            if terminate_error is not None:
                raise terminate_error

        def wait(self):
            # Recorded, because the real one is an unbounded `isalive()` poll: "the keeper did
            # NOT reach here" is a load-bearing assertion on the fail-closed paths (#1389).
            calls.append({"waited": True})
            if wait_error is not None:
                raise wait_error
            return exit_code

        def close(self) -> None:
            calls.append({"closed": True})
            if close_raises is not None:
                raise close_raises

    _FakeConPty.calls = calls
    return _FakeConPty


def test_load_pty_process_raises_off_windows() -> None:
    from clauster import pty_keeper

    with pytest.raises(RuntimeError, match="Windows-only"):
        pty_keeper._load_pty_process()


def test_load_pty_process_returns_winpty_class_on_windows(monkeypatch) -> None:
    from clauster import pty_keeper

    class _FakePtyProcess:
        pass

    fake_winpty = types.ModuleType("winpty")
    fake_winpty.PtyProcess = _FakePtyProcess
    monkeypatch.setitem(sys.modules, "winpty", fake_winpty)
    monkeypatch.setattr(pty_keeper.sys, "platform", "win32")

    assert pty_keeper._load_pty_process() is _FakePtyProcess


def test_run_keeper_conpty_scrapes_url_and_records_exit(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    fake = _fake_conpty(
        chunks=["Continue at https://claude.ai/code/session_01CONPTYAAAAAAAAAAAAAA\r\n"],
        exit_code=0,
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(
        ["claude", "--remote-control"], sidecar, str(tmp_path), None
    )
    assert rc == 0
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert data["session_id"] == "session_01CONPTYAAAAAAAAAAAAAA"
    assert data["connect_url"].endswith("session_01CONPTYAAAAAAAAAAAAAA")
    assert data["bridge_pid"] == 4321
    assert fake.calls[0]["argv"] == ["claude", "--remote-control"]
    assert fake.calls[0]["dimensions"] == (pty_keeper.SCREEN_ROWS, pty_keeper.SCREEN_COLS)


def test_run_keeper_conpty_spawn_failure(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    fake = _fake_conpty(spawn_error=OSError("no conpty"))
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 71
    data = _read(sidecar)
    assert data["state"] == "error"
    assert "conpty spawn failed" in data["error"]


def test_run_keeper_conpty_url_timeout_promotes_ready(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_URL_TIMEOUT", 0.0)  # deadline immediately past
    fake = _fake_conpty(chunks=["no url in this output\r\n"], exit_code=0)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 0
    data = _read(sidecar)
    assert data["state"] == "exited"  # ran to completion
    assert data["connect_url"] is None  # never scraped a URL, promoted via the deadline


def test_run_keeper_conpty_writes_screen_sidecar(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    fake = _fake_conpty(
        chunks=[
            "Continue at https://claude.ai/code/session_01SCREENAAAAAAAAAAAAAA\r\n",
            "more output\r\n",
        ],
        exit_code=0,
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    monkeypatch.setattr(pty_keeper, "_SCREEN_FLUSH_INTERVAL", 0.0)  # flush a frame every tick
    sidecar = tmp_path / "b.keeper.json"
    screen = tmp_path / "b.screen.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, screen)
    assert rc == 0
    frame = _read(screen)
    assert frame["state"] in ("live", "exited")
    assert "screen" in frame


def test_run_keeper_conpty_pyte_unavailable_falls_back_to_raw(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    def _no_pyte():
        raise pty_keeper.PyteUnavailableError("install clauster[pty]")

    monkeypatch.setattr(pty_keeper, "PtyScreen", _no_pyte)
    fake = _fake_conpty(
        chunks=["https://claude.ai/code/session_01NOPYTEAAAAAAAAAAAAAA\r\n"], exit_code=0
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    screen = tmp_path / "b.screen.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, screen)
    assert rc == 0
    assert _read(screen)["state"] == "unavailable"  # dormant view explained to a viewer
    assert (
        _read(sidecar)["session_id"] == "session_01NOPYTEAAAAAAAAAAAAAA"
    )  # raw scrape still works


def test_run_keeper_conpty_screen_init_error(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    def _boom():
        raise RuntimeError("pyte exploded")

    monkeypatch.setattr(pty_keeper, "PtyScreen", _boom)
    fake = _fake_conpty(chunks=["https://claude.ai/code/session_01INITERRAAAAAAAAAAA\r\n"])
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    screen = tmp_path / "b.screen.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, screen)
    assert rc == 0
    err = _read(screen)
    assert err["state"] == "error" and "screen init" in err["error"]


def test_run_keeper_conpty_close_error_swallowed(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    fake = _fake_conpty(chunks=["hi\r\n"], exit_code=0, close_raises=OSError("bad handle"))
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 0  # a close() failure during teardown never crashes the keeper
    assert _read(sidecar)["state"] == "exited"


def test_run_keeper_conpty_handles_read_eof(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    fake = _fake_conpty(chunks=["hi\r\n"], exit_code=3, read_eof=True)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 3
    assert _read(sidecar)["state"] == "exited"


def test_run_keeper_conpty_idle_eoferror_keeps_session(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    # A pywinpty build that surfaces an idle non-blocking read as EOFError must NOT tear down a
    # still-alive bridge (Greptile #903) — the connect URL can still arrive on a later read.
    fake = _fake_conpty(
        chunks=["Continue at https://claude.ai/code/session_01IDLEEOFAAAAAAAAAA\r\n"],
        exit_code=0,
        alive_reads=2,
        eof_at={1},
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 0
    assert _read(sidecar)["session_id"] == "session_01IDLEEOFAAAAAAAAAA"


def test_run_keeper_conpty_read_error_fails_closed(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    # A non-EOF read error (a broken ConPTY channel) while the bridge is still alive must fail
    # closed (Greptile #903): record the error + terminate the undrivable bridge, NOT keep polling
    # and promote a broken stream to "ready".
    fake = _fake_conpty(chunks=["boot\r\n"], exit_code=0, oserror_at={2}, alive_reads=5)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    data = _read(sidecar)
    assert "conpty read failed" in (data["error"] or "")
    assert data["state"] == "exited"  # broken stream → exited-with-error, never a false "ready"
    assert {"terminated": True} in fake.calls  # the undrivable bridge was terminated


# -- #1389: the terminal `exited` sidecar must be published on EVERY exit ---------------
# Each of these drives one native pywinpty fault and asserts `drain.finish` still ran.
# Before the fix each raised straight out of `_run_keeper_conpty`, so the sidecar stayed at
# `starting`/`ready` while the bridge was orphaned. Two behaviours are pinned throughout:
# a fail-closed path leaves rc at 73 ("no bridge exit status"), and it must NOT call the
# unbounded `wait()`. Windows-only code, driven here through the `_load_pty_process` seam.


def test_run_keeper_conpty_non_oserror_read_failure_fails_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from clauster import pty_keeper

    # pywinpty's own error type is not an OSError subclass, so the old `except OSError` arm
    # missed exactly the fault it was written for: a broken ConPTY channel. It must take the
    # same fail-closed path the OSError case does, not escape the loop.
    fake = _fake_conpty(chunks=["boot\r\n"], winpty_error_at={2})
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 73
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert "conpty read failed" in (data["error"] or "")
    assert {"terminated": True} in fake.calls  # the undrivable bridge was terminated
    assert {"waited": True} not in fake.calls  # ... and NOT reaped through the unbounded wait
    # Never a silent skip: the sidecar `error` is read only during the readiness window, so
    # the reason must also reach stderr -> `<sidecar>.log`, where the traceback used to land.
    assert "conpty read failed" in capsys.readouterr().err


def test_run_keeper_conpty_isalive_failure_on_empty_read_fails_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from clauster import pty_keeper

    # The empty-read arm: `isalive()` is the exit-vs-idle decision and a raise there means the
    # handle can no longer be queried. Assume dead, terminate, publish `exited` with why — and
    # skip the reap, because pywinpty's `wait()` polls the same `isalive()` with no timeout.
    # A keeper hung there would hold a `ready` sidecar past the runner's stale sweep, which is
    # gated on the keeper being dead: worse than the crash this replaced.
    fake = _fake_conpty(chunks=["boot\r\n"], isalive_raises_at={1})
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 73
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert "conpty liveness check failed" in (data["error"] or "")
    assert {"terminated": True} in fake.calls
    assert {"waited": True} not in fake.calls
    assert "conpty liveness check failed" in capsys.readouterr().err


def test_run_keeper_conpty_isalive_failure_on_eof_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    from clauster import pty_keeper

    # The same guard reached the OTHER way. A read that raises EOFError is folded into "no
    # data", so the one `_conpty_alive` below decides for both — this pins that the EOF route
    # really does land on the guarded check, rather than keeping a second unguarded one.
    fake = _fake_conpty(chunks=["boot\r\n"], read_eof=True, isalive_raises_at={1})
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 73
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert "conpty liveness check failed" in (data["error"] or "")
    assert {"terminated": True} in fake.calls
    assert {"waited": True} not in fake.calls


def test_run_keeper_conpty_wait_failure_still_publishes_exited(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from clauster import pty_keeper

    # A clean loop exit still reaps, and `wait()` sits between the loop and `drain.finish` — so
    # a raise there loses the terminal sidecar just as one from the loop would.
    fake = _fake_conpty(chunks=["hi\r\n"], wait_error=_FakeWinptyError("handle closed"))
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 73
    data = _read(sidecar)
    assert data["state"] == "exited" and data["bridge_exit"] == 73
    assert "conpty wait failed" in (data["error"] or "")
    assert {"closed": True} in fake.calls  # teardown still ran
    assert "conpty wait failed" in capsys.readouterr().err
    # THE ANCHOR for the three `{"waited": True} not in fake.calls` assertions above. Without
    # it, typo'ing the marker in the fake makes all of them vacuously true and the suite stays
    # green while the no-reap decision goes untested. This is the one path that DOES reap.
    assert {"waited": True} in fake.calls


def test_run_keeper_conpty_terminate_failure_does_not_stop_the_teardown(
    tmp_path: Path, monkeypatch
) -> None:
    from clauster import pty_keeper

    # What the `contextlib.suppress` around `terminate()` is for: the handle is already
    # unusable, which is WHY we are on this path, so the kill can fail the same way. It must
    # not stop the terminal sidecar or the close.
    fake = _fake_conpty(
        chunks=["boot\r\n"],
        isalive_raises_at={1},
        terminate_error=_FakeWinptyError("cannot signal a dead handle"),
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    assert pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None) == 73
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert "conpty liveness check failed" in (data["error"] or "")
    assert {"closed": True} in fake.calls


def test_run_keeper_conpty_unanticipated_fault_publishes_exited_and_reraises(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from clauster import pty_keeper

    # The structural half. A pywinpty build handing back `bytes` makes `data.encode` raise —
    # a fault NO individual guard covers, and the reason `drain.finish` lives in a `finally`
    # rather than being justified call-by-call. The sidecar must still go terminal, and the
    # exception must still propagate so the traceback reaches `<sidecar>.log`.
    fake = _fake_conpty(chunks=[b"boot\r\n"])
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    with pytest.raises(AttributeError):
        pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    data = _read(sidecar)
    assert data["state"] == "exited" and data["bridge_exit"] == 73
    assert "conpty keeper aborted" in (data["error"] or "")
    assert "conpty keeper aborted" in capsys.readouterr().err
    # The keeper is about to die; a bridge left running would outlive the only process that
    # can observe or drive it, and its ConPTY handle is closed out from under it below.
    assert {"terminated": True} in fake.calls
    assert {"closed": True} in fake.calls


def test_run_keeper_conpty_interrupt_is_named_not_a_clean_exit(
    tmp_path: Path, monkeypatch
) -> None:
    from clauster import pty_keeper

    # A BaseException — SIGINT arriving as KeyboardInterrupt — skips `except Exception`. Left
    # to the `finally` alone it would publish `exited` / 73 / `error: null`: the one terminal
    # shape that reads as a clean exit with no reason at all. It must be named and torn down
    # like any other abort, and must still propagate.
    fake = _fake_conpty(chunks=["boot\r\n"])

    def _interrupt(self, size: int = 1024) -> str:
        raise KeyboardInterrupt

    fake.read = _interrupt
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    with pytest.raises(KeyboardInterrupt):
        pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    data = _read(sidecar)
    assert data["state"] == "exited" and data["bridge_exit"] == 73
    assert "conpty keeper aborted" in (data["error"] or "")  # never a null-reason exit
    assert {"terminated": True} in fake.calls and {"closed": True} in fake.calls


def test_run_keeper_conpty_drains_exit_tail(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    # The bridge handle reports dead (alive_reads=0) while its final chunks — including the
    # connect URL — are still buffered; the loop must read that tail, not stop at isalive().
    fake = _fake_conpty(
        chunks=["boot\r\n", "Continue at https://claude.ai/code/session_01TAILAAAAAAAAAAAAAA\r\n"],
        exit_code=0,
        alive_reads=0,
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 0
    assert _read(sidecar)["session_id"] == "session_01TAILAAAAAAAAAAAAAA"  # buffered tail drained


def test_run_keeper_conpty_idles_then_exits(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    # An empty read while the bridge is still alive → the loop sleeps and re-polls, not exit.
    fake = _fake_conpty(
        chunks=["", "Continue at https://claude.ai/code/session_01IDLEAAAAAAAAAAAAAA\r\n"],
        exit_code=0,
        alive_reads=2,
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 0
    assert _read(sidecar)["session_id"] == "session_01IDLEAAAAAAAAAAAAAA"


def test_run_keeper_conpty_pywinpty_import_failure(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    def _boom():
        raise ImportError("no winpty")

    monkeypatch.setattr(pty_keeper, "_load_pty_process", _boom)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)
    assert rc == 72
    data = _read(sidecar)
    assert data["state"] == "error" and "pywinpty unavailable" in data["error"]


def test_run_keeper_dispatches_to_conpty_on_win32(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper.sys, "platform", "win32")
    fake = _fake_conpty(
        chunks=["https://claude.ai/code/session_01DISPATCHAAAAAAAAAAA\r\n"], exit_code=0
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    rc = pty_keeper.run_keeper(["claude"], sidecar, cwd=str(tmp_path))
    assert rc == 0
    assert _read(sidecar)["session_id"] == "session_01DISPATCHAAAAAAAAAAA"


# -- #1390: a PERSISTENT render fault becomes an operator-visible note ------------------
# The guard above degrades a render fault to "no match on this chunk", which is right for a
# transient one. A fault still live when the capture window closes is different: the row
# promotes to `ready` with `connect_url: null`, and before this the operator's only trace
# was a `<sidecar>.log` they had no reason to open.


def test_keeper_drain_notes_a_persistent_render_fault_on_the_url_timeout(tmp_path: Path) -> None:
    """A fault still live at the deadline is published as the sidecar's advisory `note`."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _ScriptedFaultScreen(), None, debug_log=None)
    drain._deadline = time.monotonic() - 1  # the capture window has closed

    drain.feed(_WIDE_CHAR_FAULT)
    assert drain._screen_scan_failed is True  # precondition, not the claim
    drain.tick()

    assert base["note"] == pty_keeper._SCREEN_FAULT_NOTE
    written = _read(sidecar)
    assert written["note"] == pty_keeper._SCREEN_FAULT_NOTE  # published, not just in memory
    assert written["state"] == "ready"  # the bridge is fine; only the deep link is gone
    assert written.get("connect_url") is None
    assert written.get("error") is None  # an advisory is NOT a keeper failure


def test_keeper_drain_writes_no_note_when_the_url_simply_never_came(tmp_path: Path) -> None:
    """The note names a RENDER fault, so a plain no-URL timeout must not claim one.

    Positive control for the test above: same deadline, same promotion, same shape — only
    the fault is absent. Without this, a `note` written unconditionally on the timeout would
    pass that test while mislabelling every `--continue` resume that legitimately never
    reprints its URL.
    """
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _fresh_screen(), None, debug_log=None)
    drain._deadline = time.monotonic() - 1

    drain.feed(b"ordinary output with no url\r\n")
    assert drain._screen_scan_failed is False  # precondition
    drain.tick()

    assert base["note"] is None
    assert _read(sidecar)["state"] == "ready"  # promoted all the same
    assert _read(sidecar)["note"] is None


def test_keeper_drain_writes_no_note_when_the_fault_recovered(tmp_path: Path) -> None:
    """A fault that cleared before the deadline is a log line, not a card advisory.

    This is why the note keys on the latch rather than on "a fault ever happened": one bad
    chunk early in a session that then rendered fine — and simply never saw a URL — must
    leave the card unmarked.
    """
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _ScriptedFaultScreen(), None, debug_log=None)

    drain.feed(_WIDE_CHAR_FAULT)
    assert drain._screen_scan_failed is True
    drain.feed(b"ordinary output\r\n")  # a clean render clears the latch
    assert drain._screen_scan_failed is False
    drain._deadline = time.monotonic() - 1
    drain.tick()

    assert base["note"] is None
    assert _read(sidecar)["note"] is None


def test_keeper_drain_notes_nothing_once_the_url_was_found(tmp_path: Path) -> None:
    """A captured URL retires the deadline, so a later fault cannot mark a working link."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, _ScriptedFaultScreen(), None, debug_log=None)

    drain.feed(b"Continue at https://claude.ai/code/session_01NOTEAAAAAAAAAAAAAAAA\r\n")
    assert drain._url_found is True  # precondition: the deadline no longer applies
    drain.feed(_WIDE_CHAR_FAULT)  # a fault AFTER the link landed
    drain._deadline = time.monotonic() - 1
    drain.tick()

    assert base["note"] is None
    assert _read(sidecar)["connect_url"].endswith("session_01NOTEAAAAAAAAAAAAAAAA")


def test_keeper_drain_notes_a_screen_that_was_disabled_by_a_feed_failure(
    tmp_path: Path, capsys
) -> None:  # noqa: ANN001
    """The other half of the fault space: the emulator died, not just one frame.

    A `screen.feed` failure sets `_screen = None`, after which the scrape can no longer
    raise — so the very next chunk CLEARS the render-fault latch while URL capture stays
    just as dead. Keyed on that latch alone the note would never fire here, for the exact
    same operator-visible state. With no live-screen tap the failure also had no reader at
    all before this: no stderr line, no sidecar field.
    """
    from clauster import pty_keeper

    class _BoomFeed:
        def feed(self, data):  # noqa: ANN001, ANN202 — test stub
            raise RuntimeError("feed boom")

        def find_session_id(self):  # noqa: ANN202 — test stub; never reached once disabled
            return None

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "note": None}
    drain = pty_keeper._KeeperDrain(
        base, sidecar, _BoomFeed(), None, debug_log=None
    )  # no tap: sidecar is None

    drain.feed(b"anything\r\n")
    assert drain._screen is None  # precondition: the emulator was disabled
    drain.feed(b"more output\r\n")  # a later chunk that CANNOT re-raise the render fault
    assert drain._screen_scan_failed is False  # ... so the render latch reads clean
    drain._deadline = time.monotonic() - 1
    drain.tick()

    assert base["note"] == pty_keeper._SCREEN_FAULT_NOTE
    assert _read(sidecar)["note"] == pty_keeper._SCREEN_FAULT_NOTE
    err = capsys.readouterr().err
    assert err.count("terminal emulator failed") == 1  # reported once, tap or no tap


def test_keeper_sidecar_always_carries_a_note_key(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    """The ConPTY backend's very first sidecar write already has the field, valued null.

    One shape whether or not a note is ever raised, so a reader never has to tell "no note"
    from "an older keeper that could not write one".
    """
    from clauster import pty_keeper

    fake = _fake_conpty(chunks=["no url in this output\r\n"], exit_code=0)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)

    assert "note" in _read(sidecar)
    assert _read(sidecar)["note"] is None


# -- TASK-469: a connect URL split across two PTY reads --------------------------------
# The scrape runs on the bytes read so far, and a read can end inside the session id. The
# keeper used to publish the part it had seen: a wrong deep link, and a wrong value taught to
# the exact-value redactor. At every split point it must publish the whole id or nothing.

_SPLIT_ID = "session_01SPLITPOINTAAAAAAAAAAA"
_SPLIT_URL = f"https://claude.ai/code/{_SPLIT_ID}"
# The raw leg: a contiguous URL line, ended by an erase-line escape as the TUI writes it.
_SPLIT_RAW = f"Continue at {_SPLIT_URL}\x1b[K\r\n".encode()
# The screen leg: fragmented like #665, so the raw regex cannot match and only the pyte
# screen can read the URL.
_SPLIT_SCREEN = f"start\r\nhttps://claude.ai/codX\x1b[22Ge/{_SPLIT_ID}\r\n".encode()


def _split_feed(tmp_path: Path, data: bytes, split: int, screen) -> tuple:  # noqa: ANN001
    """Feed ``data`` to a fresh drain in two reads cut at ``split``; return what it published."""
    from clauster import pty_keeper

    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    sidecar = tmp_path / "k.json"
    drain = pty_keeper._KeeperDrain(base, sidecar, screen, None, debug_log=None)
    drain.feed(data[:split])
    first = base.get("session_id")
    drain.feed(data[split:])
    return first, base.get("session_id"), _read(sidecar).get("connect_url")


@pytest.mark.parametrize("split", range(1, len(_SPLIT_RAW)))
def test_keeper_raw_scrape_publishes_the_whole_id_at_every_split(tmp_path: Path, split) -> None:  # noqa: ANN001
    first, final, url = _split_feed(tmp_path, _SPLIT_RAW, split, None)
    assert first in (None, _SPLIT_ID)  # never a truncated id after the first read
    assert final == _SPLIT_ID
    assert url == _SPLIT_URL


@pytest.mark.parametrize("split", range(1, len(_SPLIT_SCREEN)))
def test_keeper_screen_scrape_publishes_the_whole_id_at_every_split(tmp_path: Path, split) -> None:  # noqa: ANN001
    first, final, url = _split_feed(tmp_path, _SPLIT_SCREEN, split, _fresh_screen())
    assert first in (None, _SPLIT_ID)
    assert final == _SPLIT_ID
    assert url == _SPLIT_URL


def test_keeper_raw_scrape_waits_for_the_byte_after_the_id() -> None:
    """An id at the very end of what was read is not a match yet: the next read may extend it."""
    from clauster import pty_keeper

    assert pty_keeper._scan_connect_url(b"at " + _SPLIT_URL.encode(), None) is None
    assert pty_keeper._scan_connect_url(b"at " + _SPLIT_URL.encode() + b" ", None) == _SPLIT_ID


def test_keeper_leaves_an_escape_inside_the_id_to_the_screen() -> None:
    """A colour change inside the id ends the raw match early; the screen shows all of it."""
    from clauster import pty_keeper

    data = b"at https://claude.ai/code/session_01COL\x1b[1mOURED\x1b[0m\r\n"
    assert pty_keeper._scan_connect_url(data, None) is None  # raw alone cannot tell: none
    screen = _fresh_screen()
    screen.feed(data)
    assert pty_keeper._scan_connect_url(data, screen) == "session_01COLOURED"


@pytest.mark.parametrize(
    "tail",
    [b"\x1b[K\r\n", b"\x1b[0m\x1b[K\r\n", b"\x1b[39m \xc2\xb7 more", b"\x1b]8;;\x07\r\n"],
)
def test_keeper_reads_a_raw_id_that_escapes_then_a_non_id_byte_end(tail: bytes) -> None:
    """The raw leg still answers when the screen cannot (an empty screen stands in for it)."""
    from clauster import pty_keeper

    data = b"at " + _SPLIT_URL.encode() + tail
    assert pty_keeper._scan_connect_url(data, _fresh_screen()) == _SPLIT_ID
    assert pty_keeper._scan_connect_url(data, None) == _SPLIT_ID


def test_keeper_raw_scrape_waits_while_only_escapes_follow_the_id() -> None:
    from clauster import pty_keeper

    data = b"at " + _SPLIT_URL.encode() + b"\x1b[K"
    assert pty_keeper._scan_connect_url(data, None) is None
    assert pty_keeper._scan_connect_url(data + b"\r\n", None) == _SPLIT_ID


@pytest.mark.parametrize(
    "tail",
    [b"\x1b", b"\x1b[", b"\x1b[?", b"\x1b[?2", b"\x1b[;", b"\x1b[1", b"\x1b(", b"\x1b]8;;"]
    + [b"\x1b]8;;\x1b", b"\x1b[0m\x1b"],
)
def test_keeper_raw_scrape_waits_on_an_escape_a_read_cut_short(tail: bytes) -> None:
    """A read that ends inside an escape after the id cannot say whether the id goes on."""
    from clauster import pty_keeper

    data = b"at https://claude.ai/code/session_01COL" + tail
    assert pty_keeper._scan_connect_url(data, None) is None
    screen = _fresh_screen()
    screen.feed(data)
    assert pty_keeper._scan_connect_url(data, screen) is None


def test_keeper_raw_scrape_reads_no_further_than_the_escape_limit() -> None:
    from clauster import pty_keeper

    # The byte at the limit is inside the OSC, and it is not an id byte: it must not count.
    osc = b"\x1b]" + b"/" * pty_keeper._ESCAPE_RUN_LIMIT + b"\x07"
    assert pty_keeper._scan_connect_url(b"at " + _SPLIT_URL.encode() + osc + b"\r\n", None) is None


def test_keeper_raw_scrape_reads_a_later_clean_copy() -> None:
    from clauster import pty_keeper

    data = (
        b"https://claude.ai/code/session_01COL\x1b[1mOURED\r\nat " + _SPLIT_URL.encode() + b"\r\n"
    )
    assert pty_keeper._scan_connect_url(data, None) == _SPLIT_ID


# -- TASK-533: a pty bridge whose claude is not logged in ------------------------------
# A standard bridge exits with "You must be logged in to use Remote Control". The flag form
# draws its first-run screens instead and waits for a keypress, so the URL timeout used to
# promote it to `ready` and the card read "Running" forever. These bytes are what claude
# 2.1.319 drew first with a throwaway HOME and no login: one cursor move per word.

_THEME_PICKER = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h\x1b[38;5;174m"
    b"Welcome\x1b[9Gto\x1b[12GClaude\x1b[19GCode\x1b[24G\x1b[38;5;246mv2.1.319\x1b[39m"
    b"\r\r\n\r\r\n\x1b[>0q\x1b[?u\x1b]7501;?\x07\x1b[c\x1b[2GLet's\x1b[8Gget\x1b[12G"
    b"started.\r\r\n\r\r\n\x1b[2G\x1b[1mChoose\x1b[9Gthe\x1b[13Gtext\x1b[18Gstyle\x1b[24G"
    b"that\x1b[29Glooks\x1b[35Gbest\x1b[40Gwith\x1b[45Gyour\x1b[50Gterminal\r\r\n"
)
# The login menu, as 2.1.319 drew it after the theme picker, here as the first screen.
_LOGIN_METHOD_MENU = (
    b"\x1b[38;5;174mWelcome\x1b[9Gto\x1b[12GClaude\x1b[19GCode\r\r\n"
    b"\r\x1b[1C\x1b[1BSelect login method:\x1b[K\r\x1b[1C\x1b[2B\x1b[38;5;153m\xe2\x9d\xaf"
    b"\x1b[4G\x1b[38;5;246m1. \x1b[38;5;153mClaude account with subscription \xc2\xb7 "
)
# A logged-in `--continue` resume that re-draws an old conversation quoting the theme
# picker, wrapped by the TUI. The banner, not the first-run welcome, comes first.
_RESUMED_CONVERSATION_QUOTING_IT = (
    b"\x1b[38;5;174m\xe2\x95\xad\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80 Claude Code v2.1.319 "
    b"\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x95\xae\r\n"
    b'> claude printed "Let\'s get started." and "Choose the text style that looks best with\r\n'
    b'  your terminal", then "Select login method:" and "Claude account with subscription"\r\n'
)


@pytest.mark.parametrize("output", [_THEME_PICKER, _LOGIN_METHOD_MENU])
def test_shows_login_screen_reads_the_real_first_run_screens(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._shows_login_screen(output) is True


@pytest.mark.parametrize(
    "output",
    [
        b"Welcome to Claude Code Let's get started.",  # one line of a screen is not the screen
        b"Welcome to Claude Code Select login method:",
        _THEME_PICKER[_THEME_PICKER.index(b"\x1b[2GLet's") :],  # not where claude starts
        _RESUMED_CONVERSATION_QUOTING_IT,
        b"Welcome to Claude Code " + b"." * 3000 + _THEME_PICKER,  # too far in
        b"Continue at https://claude.ai/code/session_01ABC\r\n",
        b"",
    ],
)
def test_shows_login_screen_needs_the_whole_screen_where_claude_starts(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._shows_login_screen(output) is False


def test_keeper_drain_fails_closed_at_the_login_screen(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """The sidecar goes to `error` naming the login problem, and the timeout never promotes it."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=None)
    cut = _THEME_PICKER.index(b"style")  # inside the second phrase
    drain.feed(_THEME_PICKER[:cut])
    assert drain.stop_required is False
    drain.feed(_THEME_PICKER[cut:])

    assert drain.stop_required is True
    assert _read(sidecar)["state"] == "error"
    assert _read(sidecar)["error"] == pty_keeper._LOGIN_SCREEN_ERROR
    assert "not logged in" in pty_keeper._LOGIN_SCREEN_ERROR

    # Later output is not scanned again: one report, and a URL cannot undo the error.
    drain.feed(_THEME_PICKER)
    drain.feed(_SPLIT_RAW)
    assert capsys.readouterr().err.count("first-run login screen") == 1  # to <sidecar>.log
    assert _read(sidecar)["state"] == "error"
    assert _read(sidecar).get("connect_url") is None

    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert _read(sidecar)["state"] == "error"  # NOT promoted to ready at the URL timeout
    assert _read(sidecar)["note"] is None


def test_keeper_drain_waits_before_the_login_stop_is_due(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    """The bridge is stopped only after the delay that lets the runner read the live error."""
    from clauster import pty_keeper

    drain = pty_keeper._KeeperDrain(
        {"state": "starting"}, tmp_path / "k.json", None, None, debug_log=None
    )
    assert drain.stop_due() is False  # nothing seen yet
    drain.feed(_THEME_PICKER)
    assert drain.stop_due() is False  # seen, but the delay has not passed
    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    assert drain.stop_due() is True


def test_keeper_drain_ignores_login_text_past_the_first_output(tmp_path: Path) -> None:
    """Text that arrives after the window is a conversation, not the first-run screen."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=None)
    drain.feed(b"x" * pty_keeper._FIRST_SCREEN_WINDOW)
    drain.feed(_THEME_PICKER)
    assert drain.stop_required is False
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert _read(sidecar)["state"] == "ready"


def test_keeper_drain_ignores_login_text_once_the_url_was_found(tmp_path: Path) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=None)
    drain.feed(_SPLIT_RAW)
    drain.feed(_THEME_PICKER)
    assert drain.stop_required is False
    assert _read(sidecar)["state"] == "ready"
    assert _read(sidecar)["error"] is None


def _login_screen_bridge(tmp_path: Path, *, ignore_sigterm: bool) -> list[str]:
    """A fake flag-form bridge that draws the theme picker and waits for a keypress."""
    script = tmp_path / "login_bridge.py"
    script.write_text(
        "import signal, sys, time\n"
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_sigterm else "")
        + f"sys.stdout.buffer.write({_THEME_PICKER!r})\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    return [sys.executable, str(script)]


def test_run_keeper_stops_a_bridge_held_at_the_login_screen(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:  # noqa: ANN001
    """The keeper stops the bridge (it cannot get past the screen) and keeps the reason."""
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 1.0)
    sidecar = tmp_path / "k.json"
    started = time.monotonic()
    rc = pty_keeper.run_keeper(
        _login_screen_bridge(tmp_path, ignore_sigterm=False), sidecar, cwd=str(tmp_path)
    )
    elapsed = time.monotonic() - started
    assert elapsed >= 1.0  # not before the delay that lets the runner read the live error
    # A hang guard, not a speed bound: the stub sleeps 60 s, so this fails only for a keeper
    # that waits the stub out. The signal in `rc` below proves the stop itself.
    assert elapsed < 30
    assert rc == -signal.SIGTERM
    info = _read(sidecar)
    assert info["state"] == "exited"
    assert info["error"] == pty_keeper._LOGIN_SCREEN_ERROR  # survives the terminal write
    assert info["connect_url"] is None


def test_run_keeper_kills_a_login_screen_bridge_that_ignores_sigterm(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    monkeypatch.setattr(pty_keeper, "_HELD_STOP_GRACE", 0.3)
    sidecar = tmp_path / "k.json"
    rc = pty_keeper.run_keeper(
        _login_screen_bridge(tmp_path, ignore_sigterm=True), sidecar, cwd=str(tmp_path)
    )
    assert rc == -signal.SIGKILL
    assert _read(sidecar)["error"] == pty_keeper._LOGIN_SCREEN_ERROR


def test_run_keeper_conpty_stops_a_bridge_held_at_the_login_screen(
    tmp_path: Path, monkeypatch
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    fake = _fake_conpty(chunks=[_THEME_PICKER.decode(), "redraw\r\n"], exit_code=1)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    pty_keeper._run_keeper_conpty(["claude", "--remote-control"], sidecar, None, None)

    assert fake.calls.count({"terminated": True}) == 1  # once, not once per later chunk
    assert {"forced": True} in fake.calls  # past pywinpty's first signal if it must
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert data["error"] == pty_keeper._LOGIN_SCREEN_ERROR


def test_run_keeper_conpty_reports_a_login_stop_that_failed(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    fake = _fake_conpty(
        chunks=[_THEME_PICKER.decode(), "redraw\r\n"],
        terminate_error=_FakeWinptyError("access denied"),
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    pty_keeper._run_keeper_conpty(["claude", "--remote-control"], sidecar, None, None)

    assert (
        "could not stop the bridge held at the first-run login screen" in capsys.readouterr().err
    )
    assert _read(sidecar)["error"] == pty_keeper._LOGIN_SCREEN_ERROR


# -- TASK-554: a pty bridge held at claude's Settings Error screen ---------------------
# When a settings file holds a value claude refuses, the flag form draws its Settings Error
# screen first and waits for a keypress, as at the login screen. These bytes are what claude
# 2.1.330 drew with a throwaway HOME: at the default 80x24 winsize with one refused value,
# and at the 120x40 TUI size with four refused values in two files. Only the file paths
# (now neutral ones) and the rule (shortened from the full terminal width) are changed.

_SETTINGS_ERROR_80 = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h\r\r\n"
    b"\x1b[38;5;220m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n"
    b"\x1b[3G\x1b[38;5;220m\x1b[1mSettings\x1b[12GError\x1b[22m\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[3G/srv/clauster/.claude/settings.json\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\xe2\x94\x94\x1b[5G\x1b[39mpermissions.defaultMode:\x1b[30G"
    b"\x1b[38;5;246mInvalid\x1b[38Gvalue.\x1b[45GExpected\x1b[54Gone\x1b[58Gof:\x1b[62G"
    b'"acceptEdits",\x1b[39m'
    b"\r\r\n"
    b'\x1b[5G\x1b[38;5;246m"auto",\x1b[13G"bypassPermissions",\x1b[34G"default",\x1b[45'
    b'G"dontAsk",\x1b[56G"plan"\x1b[39m'
    b"\r\r\n"
    b"\r\r\n"
    b'\x1b[3G\x1b[38;5;246mValid\x1b[9Gmodes:\x1b[16G"acceptEdits"\x1b[30G(ask\x1b[35Gb'
    b'efore\x1b[42Gfile\x1b[47Gchanges),\x1b[57G"plan"\x1b[64G(analysis\x1b[39m'
    b"\r\r\n"
    b'\x1b[3G\x1b[38;5;246monly),\x1b[10G"bypassPermissions"\x1b[30G(auto-accept\x1b[43'
    b'Gall),\x1b[49Gor\x1b[52G"default"\x1b[62G(standard\x1b[39m'
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mbehavior)\x1b[39m\r\r\n"
    b"\x1b[3G\x1b[38;5;246mLearn\x1b[9Gmore:\x1b[15G\x1b]8;id=10we9ge;https://code.clau"
    b"de.com/docs/en/iam#permission-modes\x07https://code.claude.com/docs/en/iam#permis"
    b"sion-modes\x1b[39m\x1b]8;;\x07"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mFiles\x1b[9Gwith\x1b[14Gerrors\x1b[21Gare\x1b[25Gskipped"
    b"\x1b[33Gentirely,\x1b[43Gnot\x1b[47Gjust\x1b[52Gthe\x1b[56Ginvalid\x1b[64Gsetting"
    b"s.\x1b[39m"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;153m\xe2\x9d\xaf\x1b[5G\x1b[38;5;246m1.\x1b[8G\x1b[38;5;153mFix"
    b"\x1b[12Gwith\x1b[17GClaude\x1b[39m"
    b"\r\r\n"
    b"\x1b[5G\x1b[38;5;246m2.\x1b[8G\x1b[39mExit\x1b[13Gand\x1b[17Gfix\x1b[21Gmanually"
    b"\r\r\n"
    b"\x1b[5G\x1b[38;5;246m3.\x1b[8G\x1b[39mContinue\x1b[17Gwithout\x1b[25Gthese\x1b[31"
    b"Gsettings"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\x1b[3mEnter\x1b[9Gto\x1b[12Gconfirm\x1b[20G\xc2\xb7\x1b[22GEsc"
    b"\x1b[26Gto\x1b[29Gcancel\x1b[23m\x1b[39m"
    b"\r\r\n"
    b"\x1b[2C\x1b[5A\x1b[>0q\x1b[?u\x1b]7501;?\x07\x1b[c"
)
_SETTINGS_ERROR_TWO_FILES_120 = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h\r\r\n"
    b"\x1b[38;5;220m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m\r\r\n"
    b"\x1b[3G\x1b[38;5;220m\x1b[1mSettings\x1b[12GError\x1b[22m\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[3G/srv/clauster/.claude/settings.json\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\xe2\x94\x9c\x1b[5G\x1b[39mcleanupPeriodDays:\x1b[24G\x1b[38;5"
    b";246mExpected\x1b[33Gnumber,\x1b[41Gbut\x1b[45Greceived\x1b[54Gstring\x1b[39m"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\xe2\x94\x9c\x1b[5G\x1b[39mpermissions.allow:\x1b[24G\x1b[38;5"
    b";246mExpected\x1b[33Garray,\x1b[40Gbut\x1b[44Greceived\x1b[53Gnumber\x1b[39m"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\xe2\x94\x94\x1b[5G\x1b[39mpermissions.defaultMode:\x1b[30G"
    b"\x1b[38;5;246mInvalid\x1b[38Gvalue.\x1b[45GExpected\x1b[54Gone\x1b[58Gof:\x1b[62G"
    b'"acceptEdits",\x1b[77G"auto",\x1b[85G"bypassPermissions",\x1b[106G"default",\x1b[39m'
    b"\r\r\n"
    b'\x1b[5G\x1b[38;5;246m"dontAsk",\x1b[16G"plan"\x1b[39m\r\r\n'
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mPermission\x1b[14Grules\x1b[20Gmust\x1b[25Gbe\x1b[28Gin\x1b["
    b'31Gan\x1b[34Garray.\x1b[41GFormat:\x1b[49G["Tool(specifier)"].\x1b[70GExamples:'
    b'\x1b[80G["Bash(npm\x1b[91Grun\x1b[95Gbuild)",\x1b[39m'
    b"\r\r\n"
    b'\x1b[3G\x1b[38;5;246m"Edit(docs/**)",\x1b[20G"Read(~/.zshrc)"].\x1b[39GUse\x1b[43'
    b"G*\x1b[45Gfor\x1b[49Gwildcards.\x1b[39m"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mLearn\x1b[9Gmore:\x1b[15G\x1b]8;id=ue1b5a;https://code.claud"
    b"e.com/docs/en/iam#configuring-permissions\x07https://code.claude.com/docs/en/iam#"
    b"configuring-permissions\x1b[39m\x1b]8;;\x07"
    b"\r\r\n"
    b"\r\r\n"
    b'\x1b[3G\x1b[38;5;246mValid\x1b[9Gmodes:\x1b[16G"acceptEdits"\x1b[30G(ask\x1b[35Gb'
    b'efore\x1b[42Gfile\x1b[47Gchanges),\x1b[57G"plan"\x1b[64G(analysis\x1b[74Gonly),'
    b'\x1b[81G"bypassPermissions"\x1b[101G(auto-accept\x1b[114Gall),\x1b[39m'
    b"\r\r\n"
    b'\x1b[3G\x1b[38;5;246mor\x1b[6G"default"\x1b[16G(standard\x1b[26Gbehavior)\x1b[39m'
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mLearn\x1b[9Gmore:\x1b[15G\x1b]8;id=10we9ge;https://code.clau"
    b"de.com/docs/en/iam#permission-modes\x07https://code.claude.com/docs/en/iam#permis"
    b"sion-modes\x1b[39m\x1b]8;;\x07"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G/srv/projects/alpha/.claude/settings.local.json\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\xe2\x94\x94\x1b[5G\x1b[39mmodel:\x1b[12G\x1b[38;5;246mExpected"
    b"\x1b[21Gstring,\x1b[29Gbut\x1b[33Greceived\x1b[42Gnumber\x1b[39m"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246mFiles\x1b[9Gwith\x1b[14Gerrors\x1b[21Gare\x1b[25Gskipped"
    b"\x1b[33Gentirely,\x1b[43Gnot\x1b[47Gjust\x1b[52Gthe\x1b[56Ginvalid\x1b[64Gsetting"
    b"s.\x1b[39m"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;153m\xe2\x9d\xaf\x1b[5G\x1b[38;5;246m1.\x1b[8G\x1b[38;5;153mFix"
    b"\x1b[12Gwith\x1b[17GClaude\x1b[39m"
    b"\r\r\n"
    b"\x1b[5G\x1b[38;5;246m2.\x1b[8G\x1b[39mExit\x1b[13Gand\x1b[17Gfix\x1b[21Gmanually"
    b"\r\r\n"
    b"\x1b[5G\x1b[38;5;246m3.\x1b[8G\x1b[39mContinue\x1b[17Gwithout\x1b[25Gthese\x1b[31"
    b"Gsettings"
    b"\r\r\n"
    b"\r\r\n"
    b"\x1b[3G\x1b[38;5;246m\x1b[3mEnter\x1b[9Gto\x1b[12Gconfirm\x1b[20G\xc2\xb7\x1b[22GEsc"
    b"\x1b[26Gto\x1b[29Gcancel\x1b[23m\x1b[39m"
    b"\r\r\n"
    b"\x1b[2C\x1b[5A\x1b[>0q\x1b[?u\x1b]7501;?\x07\x1b[c"
)
# What 2.1.330 drew first with a valid settings file: its banner (path made neutral). A
# healthy session starts with it, so the screen's text after it is not the screen.
_HEALTHY_BANNER = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h"
    b"\x1b]0;\xe2\x9c\xb3 Claude Code\x07\x1b[38;5;174m \xe2\x96\x90\x1b[48;5;16m"
    b"\xe2\x96\x9b\xe2\x96\x88\xe2\x96\x88\xe2\x96\x88\xe2\x96\x9b\xe2\x96\x88\x1b[12G\x1b[39m"
    b"\x1b[49m\x1b[1mClaude\x1b[19GCode\x1b[24G\x1b[22m\x1b[38;5;246mv2.1.330\x1b[39m\r\r\n"
    b"\x1b[38;5;174m \xe2\x96\x9d\xe2\x96\x9d\x1b[7G\xe2\x96\x9d\xe2\x96\x9d\x1b[12G"
    b"\x1b[38;5;246m/srv/projects/alpha\x1b[39m\r\r\n\r\r\n"
)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            _SETTINGS_ERROR_80,
            [
                "/srv/clauster/.claude/settings.json",
                '└ permissions.defaultMode: Invalid value. Expected one of: "acceptEdits",',
                "Learn more: https://code.claude.com/docs/en/iam#permission-modes",
            ],
        ),
        (
            _SETTINGS_ERROR_TWO_FILES_120,
            [
                "/srv/clauster/.claude/settings.json",
                "├ cleanupPeriodDays: Expected number, but received string",
                "├ permissions.allow: Expected array, but received number",
                "/srv/projects/alpha/.claude/settings.local.json",
                "└ model: Expected string, but received number",
            ],
        ),
    ],
)
def test_settings_error_detail_reads_the_real_screen(output: bytes, expected: list[str]) -> None:
    from clauster import pty_keeper

    detail = pty_keeper._settings_error_detail(output)
    assert detail is not None
    for text in expected:
        assert text in detail
    # The title, the end line and the menu are Clauster's to word, not part of the detail.
    for text in ("Settings Error", "Files with errors", "Exit and fix manually", "Enter to"):
        assert text not in detail
    assert pty_keeper._shows_login_screen(output) is False  # the two screens never overlap


_MENU_AT = _SETTINGS_ERROR_80.index(b"\x1b[3G\x1b[38;5;153m\xe2\x9d\xaf")
_RULE_80 = b"\x1b[38;5;220m\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\x1b[39m"


def test_settings_error_detail_reads_a_rule_split_by_an_escape() -> None:
    """An escape inside the rule becomes a space when the escapes are taken out."""
    from clauster import pty_keeper

    split = b"\x1b[38;5;220m\xe2\x94\x80\x1b[1m\xe2\x94\x80\xe2\x94\x80\x1b[39m"
    assert pty_keeper._settings_error_detail(_SETTINGS_ERROR_80.replace(_RULE_80, split))


def test_settings_error_detail_reads_a_long_list_past_8_kib(tmp_path: Path) -> None:
    """Many refused values push the menu far into the output, and the screen still counts."""
    from clauster import pty_keeper

    value = (
        b"\x1b[3G\x1b[38;5;246m\xe2\x94\x9c\x1b[5G\x1b[39mpermissions.allow:\x1b[24G"
        b"\x1b[38;5;246mExpected\x1b[33Garray,\x1b[40Gbut\x1b[44Greceived\x1b[53Gnumber\x1b[39m"
        b"\r\r\n"
    )
    at = _SETTINGS_ERROR_80.index(b"\x1b[3G\x1b[38;5;246m\xe2\x94\x94")
    output = _SETTINGS_ERROR_80[:at] + value * 120 + _SETTINGS_ERROR_80[at:]
    assert len(output) > 8192
    drain = pty_keeper._KeeperDrain(
        {"state": "starting"}, tmp_path / "k.json", None, None, debug_log=None
    )
    for start in range(0, len(output), 4096):  # as the PTY reads it, in pieces
        drain.feed(output[start : start + 4096])
    assert drain.held_screen == "Settings Error screen"


@pytest.mark.parametrize(
    "output",
    [
        b"Settings Error",  # the title alone is not the screen
        _SETTINGS_ERROR_80.replace(_RULE_80, b""),  # no rule before the title
        b"   " + _SETTINGS_ERROR_80.replace(_RULE_80, b""),  # an indented quote of it
        _SETTINGS_ERROR_80[:_MENU_AT],  # no menu yet
        _SETTINGS_ERROR_80.replace(b"manually", b"later"),  # one menu choice is missing
        _SETTINGS_ERROR_80.replace(b"without", b"with"),  # the other menu choice is missing
        _SETTINGS_ERROR_80.replace(b"skipped", b"kept"),  # no end line
        _SETTINGS_ERROR_80[_SETTINGS_ERROR_80.index(b"\x1b[3G/srv") :],  # not where it starts
        b"Welcome to Claude Code " + _SETTINGS_ERROR_80,  # another screen comes first
        _HEALTHY_BANNER,
        _HEALTHY_BANNER + _SETTINGS_ERROR_80,  # a session that re-draws the screen later
        _THEME_PICKER,
        b"Continue at https://claude.ai/code/session_01ABC\r\n",
        b"",
    ],
)
def test_settings_error_detail_needs_the_whole_screen_where_claude_starts(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._settings_error_detail(output) is None


def test_settings_error_detail_is_redacted_and_bounded(monkeypatch) -> None:  # noqa: ANN001
    """The keeper writes the detail to the sidecar on disk, so it is redacted there."""
    from clauster import pty_keeper

    secret = b"sk-ant-api03-" + b"A" * 24
    output = _SETTINGS_ERROR_80.replace(b"settings.json", b"settings.json " + secret)
    detail = pty_keeper._settings_error_detail(output)
    assert detail is not None
    assert secret.decode() not in detail
    assert "/srv/clauster/.claude/settings.json" in detail

    monkeypatch.setattr(pty_keeper, "_SETTINGS_DETAIL_LIMIT", 40)
    detail = pty_keeper._settings_error_detail(_SETTINGS_ERROR_80)
    assert detail is not None
    assert detail.endswith(" …")
    assert len(detail) <= 42


def test_settings_screen_error_names_the_screen_and_what_to_do() -> None:
    from clauster import pty_keeper

    error = pty_keeper._settings_screen_error("/srv/a/settings.json └ model: Expected string")
    assert "Settings Error screen" in error
    assert "Fix or remove that value" in error
    assert error.endswith("claude reported: /srv/a/settings.json └ model: Expected string")
    assert "claude reported" not in pty_keeper._settings_screen_error("")


def test_keeper_drain_fails_closed_at_the_settings_error_screen(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """The sidecar goes to `error` naming the screen and the value, never `ready`."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=None)
    drain.feed(_SETTINGS_ERROR_80[:_MENU_AT])  # a read that ends before the menu
    assert drain.stop_required is False
    drain.feed(_SETTINGS_ERROR_80[_MENU_AT:])

    assert drain.stop_required is True
    assert drain.held_screen == "Settings Error screen"
    error = _read(sidecar)["error"]
    assert _read(sidecar)["state"] == "error"
    assert error == pty_keeper._settings_screen_error(
        pty_keeper._settings_error_detail(_SETTINGS_ERROR_80) or ""
    )
    assert "permissions.defaultMode: Invalid value." in error

    drain.feed(_SETTINGS_ERROR_80)  # a redraw is not a second report
    drain.feed(_SPLIT_RAW)  # a URL cannot undo the error
    assert capsys.readouterr().err.count("Settings Error screen") == 1  # to <sidecar>.log
    assert _read(sidecar).get("connect_url") is None

    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert _read(sidecar)["state"] == "error"  # NOT promoted to ready at the URL timeout
    assert _read(sidecar)["note"] is None


def test_keeper_drain_ignores_settings_error_text_past_the_first_output(tmp_path: Path) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=None)
    drain.feed(b"x" * pty_keeper._FIRST_SCREEN_WINDOW)
    drain.feed(_SETTINGS_ERROR_80)
    assert drain.stop_required is False
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert _read(sidecar)["state"] == "ready"


def test_run_keeper_stops_a_bridge_held_at_the_settings_error_screen(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    script = tmp_path / "settings_bridge.py"
    script.write_text(
        "import sys, time\n"
        f"sys.stdout.buffer.write({_SETTINGS_ERROR_80!r})\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    sidecar = tmp_path / "k.json"
    started = time.monotonic()
    rc = pty_keeper.run_keeper([sys.executable, str(script)], sidecar, cwd=str(tmp_path))
    assert time.monotonic() - started < 30  # stopped, not waited out
    assert rc == -signal.SIGTERM
    info = _read(sidecar)
    assert info["state"] == "exited"
    assert "Settings Error screen" in info["error"]  # survives the terminal write
    assert info["connect_url"] is None


def test_run_keeper_conpty_stops_a_bridge_held_at_the_settings_error_screen(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    fake = _fake_conpty(
        chunks=[_SETTINGS_ERROR_80.decode(), "redraw\r\n"],
        terminate_error=_FakeWinptyError("access denied"),
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    pty_keeper._run_keeper_conpty(["claude", "--remote-control"], sidecar, None, None)

    assert "could not stop the bridge held at the Settings Error screen" in capsys.readouterr().err
    assert "Settings Error screen" in _read(sidecar)["error"]


# -- TASK-567: a pty bridge whose claude finished its setup but is not logged in --------
# claude then skips the first-run screens and draws its normal session screen, with
# "Not logged in · run /login" in the status line under the prompt box, and it ignores the
# Remote Control flag, so no link ever comes. These bytes are what claude 2.1.335 drew
# with a throwaway HOME whose `.claude.json` marks onboarding done and no login: at the
# default 80x24 winsize and at the 120x40 TUI size. Only the project path (now a neutral
# one) is changed.

_RULE = b"\xe2\x94\x80"
_NOT_LOGGED_IN_80 = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h\x1b]0;Claude "
    b"Code\x07\x1b[38;5;174m \xe2\x96\x90\x1b[48;5;16m\xe2\x96\x9b\xe2\x96\x88\xe2\x96"
    b"\x88\xe2\x96\x88\xe2\x96\x9b\xe2\x96\x88\x1b[12G\x1b[39m\x1b[49m\x1b[1mClaude\x1b"
    b"[19GCode\x1b[24G\x1b[22m\x1b[38;5;246mv2.1.335\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x9d\xe2\x96\x9c\x1b[48;5;16m\xe2\x96\x88\xe2\x96\x88\xe2"
    b"\x96\x88\xe2\x96\x88\xe2\x96\x88\x1b[49m\xe2\x96\x88\xe2\x96\x80\x1b[12G\x1b[38;5"
    b";246mOpus\x1b[17G5.5\x1b[21G\xc2\xb7\x1b[23GAPI\x1b[27GUsage\x1b[33GBilling\x1b[3"
    b"9m\r\r\n"
    b"\x1b[38;5;174m \xe2\x96\x9d\xe2\x96\x9d\x1b[7G\xe2\x96\x9d\xe2\x96\x9d\x1b[12G"
    b"\x1b[38;5;246m/srv/projects/alpha\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[39m\x1b[1mAuto\x1b[8Gmode\x1b[13Gis\x1b[16G"
    b"now\x1b[20GClaude\x1b[27GCode's\x1b[34Gdefault\x1b[42Gpermission\x1b[53Gmode.\x1b"
    b"[22m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[38;5;246mAuto\x1b[8Gmode\x1b[13Glets\x1b[18"
    b"GClaude\x1b[25Ghandle\x1b[32Gpermission\x1b[43Gprompts\x1b[51Gautomatically.\x1b["
    b"66GClaude\x1b[73Gchecks\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[38;5;246meach\x1b[8Gtool\x1b[13Gcall\x1b[18"
    b"Gfor\x1b[22Grisky\x1b[28Gactions\x1b[36Gand\x1b[40Gprompt\x1b[47Ginjection\x1b[57"
    b"Gbefore\x1b[64Gexecuting,\x1b[75Gruns\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[38;5;246mthe\x1b[7Gones\x1b[12Git\x1b[15Gas"
    b"sesses\x1b[24Gas\x1b[27Glower-risk,\x1b[39Gand\x1b[43Gblocks\x1b[50Gthe\x1b[54Gre"
    b"st.\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b]8;id=awvmy8;https://code.claude.com/docs/en"
    b"/permission-modes\x07\x1b[38;5;246mhttps://code.claude.com/docs/en/permission-mod"
    b"es\x1b[39m\x1b]8;;\x07\r\r\n"
    b"\x1b[3G\x1b[38;5;246m1\x1b[5Gmore\x1b[10Gnotice\x1b[17Ghidden\x1b[24G(ctrl+o\x1b["
    b"32Gto\x1b[35Gexpand)\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[38;5;244m" + _RULE * 80 + b"\x1b[39m\r\r\n"
    b"\xe2\x9d\xaf\xc2\xa0\x1b[7m \x1b[27m\r\r\n"
    b"\x1b[38;5;244m" + _RULE * 80 + b"\x1b[39m\r\r\n"
    b"\x1b[3G\x1b[38;5;220m\xe2\x8f\xb5\xe2\x8f\xb5\x1b[6Gauto\x1b[11Gmode\x1b[16Gon"
    b"\x1b[53G\x1b[38;5;211mNot\x1b[57Glogged\x1b[64Gin\x1b[67G\xc2\xb7\x1b[69Grun\x1b["
    b"73G/login\x1b[39m\r\r\n"
    b"\x1b[61G\x1b[38;5;246m\xe2\x97\x90\x1b[63Gmedium\x1b[70G\xc2\xb7\x1b[72G/effort"
    b"\x1b[39m\r\r\n"
    b"\x1b[2C\x1b[4A\x1b]0;\xe2\x9c\xb3 Claude Code\x07\x1b[2D\x1b[4B\r\x1b[17C\x1b[2A"
    b"\x1b[38;5;246m (shift+tab to cycle) \xc2\xb7 \xe2\x86\x90 for agents\x1b[39m\x1b["
    b"K\r\x1b[52C\x1b[1B\x1b[38;5;211mNot logged in \xc2\xb7 run /login\x1b[39m\r\r\n"
    b"\x1b[61G\x1b[38;5;246m\xe2\x97\x90\x1b[63Gmedium\x1b[70G\xc2\xb7\x1b[72G/effort"
    b"\x1b[39m\r\r\n"
    b"\x1b[2C\x1b[5A\x1b[>0q\x1b[?u\x1b]7501;?\x07\x1b[c\x1b[2D\x1b[5B\x1b[2K\x1b[G\x1b"
    b"[1A\x1b[K\x1b[2C\x1b[4A\x1b[2D\x1b[4B\x1b[2K\x1b[G\x1b[1A\r\x1b[38C\x1b[1A       "
    b"       \x1b[38;5;211mNot logged in \xc2\xb7 run /login\r\x1b[1B\x1b[39m\x1b[K\x1b"
    b"[2C\x1b[3A"
)
_NOT_LOGGED_IN_120 = (
    b"\x1b7\x1b[r\x1b8\x1b[?25h\x1b[?25l\x1b[?2004h\x1b[?2031h\x1b[?1004h\x1b]0;Claude "
    b"Code\x07\x1b[38;5;174m \xe2\x96\x90\x1b[48;5;16m\xe2\x96\x9b\xe2\x96\x88\xe2\x96"
    b"\x88\xe2\x96\x88\xe2\x96\x9b\xe2\x96\x88\x1b[12G\x1b[39m\x1b[49m\x1b[1mClaude\x1b"
    b"[19GCode\x1b[24G\x1b[22m\x1b[38;5;246mv2.1.335\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x9d\xe2\x96\x9c\x1b[48;5;16m\xe2\x96\x88\xe2\x96\x88\xe2"
    b"\x96\x88\xe2\x96\x88\xe2\x96\x88\x1b[49m\xe2\x96\x88\xe2\x96\x80\x1b[12G\x1b[38;5"
    b";246mOpus\x1b[17G5.5\x1b[21G\xc2\xb7\x1b[23GAPI\x1b[27GUsage\x1b[33GBilling\x1b[3"
    b"9m\r\r\n"
    b"\x1b[38;5;174m \xe2\x96\x9d\xe2\x96\x9d\x1b[7G\xe2\x96\x9d\xe2\x96\x9d\x1b[12G"
    b"\x1b[38;5;246m/srv/projects/alpha\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[39m\x1b[1mAuto\x1b[8Gmode\x1b[13Gis\x1b[16G"
    b"now\x1b[20GClaude\x1b[27GCode's\x1b[34Gdefault\x1b[42Gpermission\x1b[53Gmode.\x1b"
    b"[22m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[38;5;246mAuto\x1b[8Gmode\x1b[13Glets\x1b[18"
    b"GClaude\x1b[25Ghandle\x1b[32Gpermission\x1b[43Gprompts\x1b[51Gautomatically.\x1b["
    b"66GClaude\x1b[73Gchecks\x1b[80Geach\x1b[85Gtool\x1b[90Gcall\x1b[95Gfor\x1b[99Gris"
    b"ky\x1b[105Gactions\x1b[113Gand\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b[38;5;246mprompt\x1b[10Ginjection\x1b[20Gbef"
    b"ore\x1b[27Gexecuting,\x1b[38Gruns\x1b[43Gthe\x1b[47Gones\x1b[52Git\x1b[55Gassesse"
    b"s\x1b[64Gas\x1b[67Glower-risk,\x1b[79Gand\x1b[83Gblocks\x1b[90Gthe\x1b[94Grest."
    b"\x1b[39m\r\r\n"
    b"\x1b[38;5;174m\xe2\x96\x8e\x1b[3G\x1b]8;id=awvmy8;https://code.claude.com/docs/en"
    b"/permission-modes\x07\x1b[38;5;246mhttps://code.claude.com/docs/en/permission-mod"
    b"es\x1b[39m\x1b]8;;\x07\r\r\n"
    b"\x1b[3G\x1b[38;5;246m1\x1b[5Gmore\x1b[10Gnotice\x1b[17Ghidden\x1b[24G(ctrl+o\x1b["
    b"32Gto\x1b[35Gexpand)\x1b[39m\r\r\n"
    b"\r\r\n"
    b"\x1b[38;5;244m" + _RULE * 120 + b"\x1b[39m\r\r\n"
    b"\xe2\x9d\xaf\xc2\xa0\x1b[7m \x1b[27m\r\r\n"
    b"\x1b[38;5;244m" + _RULE * 120 + b"\x1b[39m\r\r\n"
    b"\x1b[3G\x1b[38;5;220m\xe2\x8f\xb5\xe2\x8f\xb5\x1b[6Gauto\x1b[11Gmode\x1b[16Gon"
    b"\x1b[93G\x1b[38;5;211mNot\x1b[97Glogged\x1b[104Gin\x1b[107G\xc2\xb7\x1b[109Grun"
    b"\x1b[113G/login\x1b[39m\r\r\n"
    b"\x1b[101G\x1b[38;5;246m\xe2\x97\x90\x1b[103Gmedium\x1b[110G\xc2\xb7\x1b[112G/effo"
    b"rt\x1b[39m\r\r\n"
    b"\x1b[2C\x1b[4A\x1b]0;\xe2\x9c\xb3 Claude Code\x07\x1b[2D\x1b[4B\r\x1b[17C\x1b[2A"
    b"\x1b[38;5;246m (shift+tab to cycle) \xc2\xb7 \xe2\x86\x90 for agents\x1b[39m\r\r"
    b"\n"
    b"\r\n\x1b[2C\x1b[4A\x1b[>0q\x1b[?u\x1b]7501;?\x07\x1b[c\x1b[2D\x1b[4B\x1b[2K\x1b[G"
    b"\x1b[1A\x1b[K\x1b[2C\x1b[3A\x1b[2D\x1b[3B\r\x1b[38C\x1b[1A               \r\r\n"
    b"\x1b[2C\x1b[3A"
)
_NOTICE_AT = _NOT_LOGGED_IN_80.index(b"\x1b[38;5;211mNot")


def _logged_in(output: bytes) -> bytes:
    """Return ``output`` as a logged-in session draws it: with no notice in the status line.

    In claude's own code the status line renders the notice only while its credential check
    reads "missing" or "invalid", so a logged-in session draws the same screen without it.
    """
    return re.sub(rb"\x1b\[38;5;211mNot.*?/login", b"", output, flags=re.DOTALL)


@pytest.mark.parametrize("output", [_NOT_LOGGED_IN_80, _NOT_LOGGED_IN_120])
def test_shows_not_logged_in_reads_the_real_status_line(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._shows_not_logged_in(output) is True
    # The three checks never overlap.
    assert pty_keeper._shows_login_screen(output) is False
    assert pty_keeper._settings_error_detail(output) is None


_BOX_AT = _NOT_LOGGED_IN_80.index(b"\x1b[38;5;244m")  # the prompt box's upper rule
# The prompt box and its status line, as an operator might paste them into a message.
_PASTED_BOX = _NOT_LOGGED_IN_80[_BOX_AT : _NOT_LOGGED_IN_80.index(b"/login") + 6] + b"\r\n"


@pytest.mark.parametrize(
    "output",
    [
        # Only the last prompt box decides: a quote earlier in the output does not stop it.
        _HEALTHY_BANNER
        + b"\xe2\x9d\xaf claude printed Not logged in \xc2\xb7 run /login under its prompt\r\n"
        + _NOT_LOGGED_IN_80[_BOX_AT:],
        _HEALTHY_BANNER + _logged_in(_PASTED_BOX) + _NOT_LOGGED_IN_80[_BOX_AT:],
    ],
)
def test_shows_not_logged_in_reads_the_last_prompt_box(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._shows_not_logged_in(output) is True


@pytest.mark.parametrize(
    "output",
    [
        _logged_in(_NOT_LOGGED_IN_80),
        _logged_in(_NOT_LOGGED_IN_120),
        _HEALTHY_BANNER,
        # A logged-in `--continue` resume whose old conversation quotes the notice: it sits
        # in the conversation above the prompt box, not in the status line under it.
        _HEALTHY_BANNER
        + b"\xe2\x9d\xaf claude printed Not logged in \xc2\xb7 run /login under its prompt\r\n"
        + _logged_in(_NOT_LOGGED_IN_80)[_BOX_AT:],
        # The same resume, but the old conversation holds a pasted copy of the whole screen.
        # The live prompt box comes after it and has no notice.
        _HEALTHY_BANNER + _PASTED_BOX + _logged_in(_NOT_LOGGED_IN_80)[_BOX_AT:],
        # Two rules with a line between them that is not an input line.
        _RULE * 80 + b"\r\n> quoted\r\n" + _RULE * 80 + b"\r\nNot logged in \xc2\xb7 run /login",
        # An input line too long to be one line.
        _RULE * 80
        + b"\r\n\xe2\x9d\xaf "
        + b"x" * 401
        + b"\r\n"
        + _RULE * 80
        + b"\r\nNot logged in \xc2\xb7 run /login",
        # The last box has an input line too long to be one line, and a pasted box with
        # the notice comes before it: the earlier box is not read instead.
        _PASTED_BOX
        + _RULE * 80
        + b"\r\n\xe2\x9d\xaf "
        + b"x" * 401
        + b"\r\n"
        + _RULE * 80
        + b"\r\n",
        # One rule only.
        _RULE * 80 + b"\r\n\xe2\x9d\xaf\r\nNot logged in \xc2\xb7 run /login\r\n",
        # The status line too long to be one line, so the notice is not on it.
        _NOT_LOGGED_IN_80[:_NOTICE_AT] + b"x" * 401 + _NOT_LOGGED_IN_80[_NOTICE_AT:],
        b"Not logged in \xc2\xb7 run /login",
        b"Continue at https://claude.ai/code/session_01ABC\r\n",
        b"",
    ],
)
def test_shows_not_logged_in_never_matches_without_the_status_line(output: bytes) -> None:
    from clauster import pty_keeper

    assert pty_keeper._shows_not_logged_in(output) is False


def test_shows_not_logged_in_reads_a_rule_split_by_an_escape() -> None:
    """An escape inside a rule becomes a space when the escapes are taken out."""
    from clauster import pty_keeper

    split = _RULE * 40 + b"\x1b[1m" + _RULE * 40
    assert pty_keeper._shows_not_logged_in(_NOT_LOGGED_IN_80.replace(_RULE * 80, split))


def test_shows_not_logged_in_reads_the_status_line_only_up_to_the_next_rule() -> None:
    """A notice after a later lone rule is not on the live prompt box's status line."""
    from clauster import pty_keeper

    lone_rule_then_notice = _RULE * 80 + b"\r\nNot logged in \xc2\xb7 run /login\r\n"
    assert not pty_keeper._shows_not_logged_in(
        _logged_in(_NOT_LOGGED_IN_80) + lone_rule_then_notice
    )


@pytest.mark.parametrize(("gap", "expected"), [(0, True), (400, True), (401, False)])
def test_shows_not_logged_in_status_line_length_limit(gap: int, expected: bool) -> None:
    """Up to `_PROMPT_LINE_LIMIT` bytes may come before the notice on the status line."""
    from clauster import pty_keeper

    assert pty_keeper._PROMPT_LINE_LIMIT == 400
    box = _RULE * 80 + b"\r\n\xe2\x9d\xaf \r\n" + _RULE * 80
    output = box + b"x" * gap + b"Not logged in \xc2\xb7 run /login"
    assert pty_keeper._shows_not_logged_in(output) is expected


# The debug log of the same captured run, with the line claude writes when it drops the
# Remote Control flag for want of a login (claude 2.1.335). The lines around it are real too.
_RC_REFUSED_LOG = (
    b"2026-12-03T18:04:08.299Z [DEBUG] [STARTUP] showSetupScreens() completed in 33ms\n"
    b"2026-12-03T18:04:08.300Z [WARN] Remote Control requires a claude.ai subscription. Run "
    b"`claude auth login` to sign in with your claude.ai account. --rc flag ignored.\n"
    b"2026-12-03T18:04:08.301Z [DEBUG] [LSP MANAGER] initializeLspServerManager() called\n"
)


def _refusing_log(tmp_path: Path, content: bytes = _RC_REFUSED_LOG) -> Path:
    """Write a bridge debug log holding ``content`` and return its path."""
    log = tmp_path / "bridge.debug.log"
    log.write_bytes(content)
    return log


@pytest.mark.parametrize(
    "content",
    [
        _RC_REFUSED_LOG,
        _RC_REFUSED_LOG.replace(b"--rc flag ignored.", b"--rc and --project ignored."),
        _RC_REFUSED_LOG.replace(b"\n", b"\r\n"),
    ],
)
def test_debug_log_refuses_remote_control_reads_claudes_line(
    tmp_path: Path, content: bytes
) -> None:
    from clauster import pty_keeper

    assert pty_keeper._debug_log_refuses_remote_control(_refusing_log(tmp_path, content))


@pytest.mark.parametrize(
    "content",
    [
        b"",
        _RC_REFUSED_LOG.splitlines(keepends=True)[0],
        # The text quoted inside another line, not a line of its own.
        b"2026-12-03T18:04:09.000Z [DEBUG] tool output: "
        + _RC_REFUSED_LOG.splitlines()[1].split(b" ", 1)[1]
        + b"\n",
        # Not at the WARN level.
        _RC_REFUSED_LOG.replace(b"[WARN]", b"[DEBUG]"),
        # A different refusal reason.
        _RC_REFUSED_LOG.replace(b"requires a claude.ai subscription", b"is not available"),
    ],
)
def test_debug_log_refuses_remote_control_needs_claudes_own_line(
    tmp_path: Path, content: bytes
) -> None:
    from clauster import pty_keeper

    assert pty_keeper._debug_log_refuses_remote_control(_refusing_log(tmp_path, content)) is False


def test_debug_log_refuses_remote_control_reports_a_log_it_cannot_read(
    tmp_path: Path, capsys
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    assert pty_keeper._debug_log_refuses_remote_control(None) is False
    assert capsys.readouterr().err == ""
    assert pty_keeper._debug_log_refuses_remote_control(tmp_path / "missing.log") is False
    assert "could not read the bridge debug log" in capsys.readouterr().err


def test_debug_log_refuses_remote_control_reads_only_the_head(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_DEBUG_LOG_READ_LIMIT", 64)
    log = _refusing_log(tmp_path, b"x" * 64 + b"\n" + _RC_REFUSED_LOG)
    assert pty_keeper._debug_log_refuses_remote_control(log) is False


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["claude", "--remote-control", "--debug-file", "/srv/b.log"], Path("/srv/b.log")),
        (["claude", "--remote-control"], None),
        (["claude", "--remote-control", "--debug-file"], None),  # no value: not a path
    ],
)
def test_debug_log_from_argv(argv: list[str], expected: Path | None) -> None:
    from clauster import pty_keeper

    assert pty_keeper._debug_log_from_argv(argv) == expected


def test_keeper_drain_fails_closed_at_the_not_logged_in_status_line(
    tmp_path: Path, capsys
) -> None:  # noqa: ANN001
    """At the URL timeout the sidecar goes to `error` saying claude is not logged in."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=_refusing_log(tmp_path))
    drain.feed(_NOT_LOGGED_IN_80)
    drain.tick()
    # Not before the URL timeout: a session whose login is refreshed prints its link first.
    assert drain.stop_required is False
    assert base["state"] == "starting"

    # A screen fault latched at the deadline does not turn the error into the fault note.
    drain._screen_scan_failed = True
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert drain.stop_required is True
    assert drain.held_screen == '"Not logged in" status line'
    assert _read(sidecar)["state"] == "error"  # NOT promoted to ready
    assert _read(sidecar)["error"] == pty_keeper._NOT_LOGGED_IN_ERROR
    assert _read(sidecar)["note"] is None
    assert "claude is not logged in" in pty_keeper._NOT_LOGGED_IN_ERROR

    drain.tick()  # one report
    drain.feed(_SPLIT_RAW)  # a URL cannot undo the error
    assert capsys.readouterr().err.count('"Not logged in" status line') == 1
    assert _read(sidecar)["state"] == "error"
    assert _read(sidecar).get("connect_url") is None

    drain.finish(-15)  # the terminal sidecar keeps the error and gets no fault note
    assert _read(sidecar)["error"] == pty_keeper._NOT_LOGGED_IN_ERROR
    assert _read(sidecar)["note"] is None


def test_keeper_drain_takes_a_link_that_comes_before_the_timeout(tmp_path: Path) -> None:
    """A link printed after the notice wins: Remote Control works, so the session is up."""
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=_refusing_log(tmp_path))
    drain.feed(_NOT_LOGGED_IN_80)
    drain.feed(_SPLIT_RAW)
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert drain.stop_required is False
    assert _read(sidecar)["state"] == "ready"
    assert _read(sidecar)["error"] is None


_PADDING = b"\r\n".join([b"old conversation line"] * 2000) + b"\r\n"  # past 32 KiB


@pytest.mark.parametrize(
    ("output", "log"),
    [
        # The same screen without the notice is a session that is still coming up, even
        # with the log line.
        (_logged_in(_NOT_LOGGED_IN_80), _RC_REFUSED_LOG),
        # The notice alone: claude may draw it for a moment and erase it, and the byte
        # stream still holds it. Without claude's log line the bridge is promoted as before.
        (_NOT_LOGGED_IN_80, b""),
        (_NOT_LOGGED_IN_80, None),
        # A logged-in `--continue` resume whose long old conversation holds a pasted copy of
        # the screen: only the live prompt box, after the first 32 KiB, decides.
        (
            _HEALTHY_BANNER + _PASTED_BOX + _PADDING + _logged_in(_NOT_LOGGED_IN_80)[_BOX_AT:],
            _RC_REFUSED_LOG,
        ),
    ],
)
def test_keeper_drain_promotes_without_both_signals(
    tmp_path: Path, output: bytes, log: bytes | None
) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    debug_log = None if log is None else _refusing_log(tmp_path, log)
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=debug_log)
    drain.feed(output)
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert drain.stop_required is False
    assert _read(sidecar)["state"] == "ready"
    assert _read(sidecar)["error"] is None


def test_keeper_drain_reads_the_live_prompt_box_past_the_first_screen_window(
    tmp_path: Path,
) -> None:
    """The check reads all output so far, not only the first-screen window."""
    from clauster import pty_keeper

    output = _HEALTHY_BANNER + _PADDING + _NOT_LOGGED_IN_80[_BOX_AT:]
    assert _NOT_LOGGED_IN_80[_BOX_AT:] not in output[: pty_keeper._FIRST_SCREEN_WINDOW]
    sidecar = tmp_path / "k.json"
    base: dict[str, object] = {"state": "starting", "error": None, "note": None}
    drain = pty_keeper._KeeperDrain(base, sidecar, None, None, debug_log=_refusing_log(tmp_path))
    drain.feed(output)
    drain._deadline = time.monotonic() - 1
    drain.tick()
    assert drain.stop_required is True
    assert _read(sidecar)["error"] == pty_keeper._NOT_LOGGED_IN_ERROR


def test_run_keeper_stops_a_bridge_that_is_not_logged_in(
    tmp_path: Path, monkeypatch, _restore_sighup
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    # Long enough for a fresh interpreter to print on a loaded runner: the check reads
    # the output once, at this deadline.
    monkeypatch.setattr(pty_keeper, "_URL_TIMEOUT", 5.0)
    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    script = tmp_path / "not_logged_in_bridge.py"
    script.write_text(
        "import sys, time\n"
        f"sys.stdout.buffer.write({_NOT_LOGGED_IN_80!r})\n"
        "sys.stdout.flush()\n"
        "time.sleep(40)\n"
    )
    sidecar = tmp_path / "k.json"
    started = time.monotonic()
    argv = [sys.executable, str(script), "--debug-file", str(_refusing_log(tmp_path))]
    rc = pty_keeper.run_keeper(argv, sidecar, cwd=str(tmp_path))
    assert time.monotonic() - started < 30  # stopped, not waited out
    assert rc == -signal.SIGTERM
    info = _read(sidecar)
    assert info["state"] == "exited"
    assert info["error"] == pty_keeper._NOT_LOGGED_IN_ERROR  # survives the terminal write
    assert info["connect_url"] is None


def test_run_keeper_conpty_stops_a_bridge_that_is_not_logged_in(
    tmp_path: Path, monkeypatch
) -> None:  # noqa: ANN001
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_URL_TIMEOUT", -1.0)  # the deadline is already past
    monkeypatch.setattr(pty_keeper, "_HELD_STOP_DELAY", 0.0)
    fake = _fake_conpty(chunks=[_NOT_LOGGED_IN_120.decode(), "redraw\r\n"], exit_code=1)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    sidecar = tmp_path / "b.keeper.json"
    argv = ["claude", "--remote-control", "--debug-file", str(_refusing_log(tmp_path))]
    pty_keeper._run_keeper_conpty(argv, sidecar, None, None)

    assert fake.calls.count({"terminated": True}) == 1
    data = _read(sidecar)
    assert data["state"] == "exited"
    assert data["error"] == pty_keeper._NOT_LOGGED_IN_ERROR


def test_run_keeper_on_windows_never_restamps_an_unpack_dir(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    """The unpack-dir re-stamp is POSIX-only (PR 1853 review).

    A frozen Windows keeper still runs from the server's own unpack dir, so a re-stamp there
    would touch a directory it does not own. ``run_keeper`` returns into the ConPTY backend
    before the guard is built, and this pins that.
    """
    from clauster import frozen_bundle, pty_keeper

    built: list = []
    monkeypatch.setattr(pty_keeper.sys, "platform", "win32")
    monkeypatch.setattr(frozen_bundle, "unpack_dir", lambda: tmp_path)
    monkeypatch.setattr(frozen_bundle, "REFRESH_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        frozen_bundle.BundleGuard, "__init__", lambda self, root: built.append(root)
    )
    fake = _fake_conpty(chunks=["no url\r\n", "more\r\n"], exit_code=0)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)
    assert pty_keeper.run_keeper(["claude"], tmp_path / "b.keeper.json", cwd=str(tmp_path)) == 0
    assert built == []


# -- Windows stop relay (TASK-237) ---------------------------------------------------------
# The runner cannot signal a bridge on the keeper's ConPTY, so it writes a stop request
# beside the sidecar and the keeper types Ctrl-C twice into the console. The real ConPTY
# (claude exiting on the two presses) is exercised on the Windows VM.


def _ctrl_c_conpty(
    *, request: Path | None, request_at_read: int = 3, write_error=None, max_reads: int = 60
):
    """Build a fake ConPTY bridge that exits only after two Ctrl-C keystrokes.

    ``request`` is written at read ``request_at_read``, standing in for the runner. A cap
    on reads ends a bridge that never got its keys, so a broken relay fails the test
    instead of hanging it.
    """

    class _Bridge:
        writes: list[str] = []
        pid = 4321

        def __init__(self) -> None:
            self._reads = 0

        @classmethod
        def spawn(cls, argv, cwd=None, env=None, dimensions=(24, 80)):
            return cls()

        def read(self, size: int = 1024) -> str:
            self._reads += 1
            if request is not None and self._reads == request_at_read:
                request.write_text("stop\n", encoding="utf-8")
            return ""

        def write(self, data: str) -> int:
            if write_error is not None:
                raise write_error
            type(self).writes.append(data)
            return len(data)

        def isalive(self) -> bool:
            return type(self).writes.count("\x03") < 2 and self._reads < max_reads

        def wait(self) -> int:
            return 1

        def terminate(self, force: bool = False) -> None:
            pass

        def close(self) -> None:
            pass

    return _Bridge


def test_stop_request_path_sits_beside_the_sidecar(tmp_path: Path) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "app-1700000000000-1.keeper.json"
    assert pty_keeper.stop_request_path(sidecar) == tmp_path / "app-1700000000000-1.keeper.stop"


def test_run_keeper_conpty_types_ctrl_c_twice_on_a_stop_request(
    tmp_path: Path, monkeypatch
) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "b.keeper.json"
    request = pty_keeper.stop_request_path(sidecar)
    fake = _ctrl_c_conpty(request=request)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)

    rc = pty_keeper._run_keeper_conpty(["claude", "--remote-control"], sidecar, None, None)

    assert fake.writes == ["\x03", "\x03"]
    assert rc == 1  # the bridge's own exit, not the read cap
    assert not request.exists()  # consumed, so a later look cannot stop it again
    assert _read(sidecar)["state"] == "exited"


def test_run_keeper_conpty_spaces_the_two_presses(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "b.keeper.json"
    fake = _ctrl_c_conpty(request=pty_keeper.stop_request_path(sidecar))
    stamps: list[float] = []
    original_write = fake.write

    def _write(self, data: str) -> int:
        stamps.append(time.monotonic())
        return original_write(self, data)

    monkeypatch.setattr(fake, "write", _write)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)

    pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)

    assert len(stamps) == 2
    assert stamps[1] - stamps[0] >= pty_keeper._STOP_KEY_GAP


def test_run_keeper_conpty_clears_an_old_stop_request(tmp_path: Path, monkeypatch) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "b.keeper.json"
    request = pty_keeper.stop_request_path(sidecar)
    request.write_text("stop\n", encoding="utf-8")  # left before this keeper started
    fake = _ctrl_c_conpty(request=None, max_reads=10)
    monkeypatch.setattr(pty_keeper, "_STOP_REQUEST_POLL", 0.0)
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)

    pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)

    assert fake.writes == []  # the bridge ran until its own exit; no key was typed
    assert not request.exists()


def test_run_keeper_conpty_reports_a_failed_stop_key(tmp_path: Path, monkeypatch, capsys) -> None:
    from clauster import pty_keeper

    sidecar = tmp_path / "b.keeper.json"
    fake = _ctrl_c_conpty(
        request=pty_keeper.stop_request_path(sidecar), write_error=_FakeWinptyError("closed")
    )
    monkeypatch.setattr(pty_keeper, "_load_pty_process", lambda: fake)

    pty_keeper._run_keeper_conpty(["claude"], sidecar, None, None)

    err = capsys.readouterr().err
    assert err.count("could not type the stop key into the bridge console: closed") == 1
    assert _read(sidecar)["state"] == "exited"  # the keeper still finished its sidecar


def test_stop_relay_reports_a_request_it_cannot_clear(tmp_path: Path, monkeypatch, capsys) -> None:
    from clauster import pty_keeper

    request = tmp_path / "b.keeper.stop"

    def _refuse(self, missing_ok: bool = False) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "unlink", _refuse)
    relay = pty_keeper._StopRelay(request)
    assert "could not clear an old stop request: denied" in capsys.readouterr().err

    request.write_text("stop\n", encoding="utf-8")
    writes: list[str] = []
    relay.tick(types.SimpleNamespace(write=writes.append))
    assert writes == ["\x03"]  # a request it cannot remove is still acted on
    assert "could not remove the stop request: denied" in capsys.readouterr().err


def test_stop_relay_types_a_new_pair_for_a_later_request(tmp_path: Path, monkeypatch) -> None:
    # The first Ctrl-C can only cancel a running turn, so a pair need not end claude; the
    # runner's next stop must still reach the console instead of a relay that went quiet.
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_STOP_REQUEST_POLL", 0.0)
    monkeypatch.setattr(pty_keeper, "_STOP_KEY_GAP", 0.0)
    request = tmp_path / "b.keeper.stop"
    relay = pty_keeper._StopRelay(request)
    writes: list[str] = []
    proc = types.SimpleNamespace(write=writes.append)

    for _ in range(2):
        request.write_text("stop\n", encoding="utf-8")
        for _ in range(5):
            relay.tick(proc)
        assert not request.exists()

    assert writes == ["\x03"] * 4  # one pair per request, never a third press per request


def test_stop_relay_reports_a_failed_look_and_keeps_running(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A stat error (a file pending delete on Windows) must not escape into the drain loop,
    # whose abort arm would end the very bridge the relay is meant to stop gently.
    from clauster import pty_keeper

    monkeypatch.setattr(pty_keeper, "_STOP_REQUEST_POLL", 0.0)
    request = tmp_path / "b.keeper.stop"
    relay = pty_keeper._StopRelay(request)

    def _deny(self, *a, **k) -> bool:
        raise PermissionError("pending delete")

    monkeypatch.setattr(Path, "exists", _deny)
    writes: list[str] = []
    relay.tick(types.SimpleNamespace(write=writes.append))

    assert writes == []
    assert "could not look for a stop request: pending delete" in capsys.readouterr().err


def test_stop_relay_counts_the_gap_from_the_first_key_not_the_tick_start(tmp_path, monkeypatch):
    from clauster import pty_keeper

    clock = [100.0]
    monkeypatch.setattr(pty_keeper.time, "monotonic", lambda: clock[0])
    request = tmp_path / "b.stop"
    relay = pty_keeper._StopRelay(request)
    request.write_bytes(b"stop\n")
    real_unlink = Path.unlink

    def _slow_unlink(self, *args, **kwargs):
        clock[0] += 0.3  # a slow disk: removing the request takes 0.3 s
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _slow_unlink)
    stamps: list[float] = []
    proc = types.SimpleNamespace(write=lambda data: stamps.append(clock[0]) or len(data))

    relay.tick(proc)  # first key, typed after the slow unlink
    for _ in range(20):
        clock[0] += 0.05
        relay.tick(proc)
    assert len(stamps) == 2
    assert stamps[1] - stamps[0] >= pty_keeper._STOP_KEY_GAP
