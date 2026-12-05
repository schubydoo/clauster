"""Rotation of a running bridge's ``--debug-file`` at ``logs.bridge_log_max_size_mb`` (TASK-599).

The two keys ``logs.bridge_log_max_size_mb`` and ``logs.keep_rotated`` were read by no code, so
a long-lived bridge's debug log grew to hundreds of MB. The poll loop now copies a log past the
size to ``<stem>.1.log`` (older copies move up, up to ``keep_rotated``) and cuts the live log
back to its startup lines. The ``claude`` CLI opens the file with ``O_APPEND`` for each write, as
the fake bridge here does, so its next line lands after the cut.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from clauster import bridge_launch, bridge_log
from clauster.models import InstanceStatus, RemoteControlInstance
from clauster.routes import websockets
from clauster.runner import SessionRunner

_MAX = 64 * 1024
_HEAD = 4 * 1024
_MB = 1024 * 1024
_START = (
    b"[bridge:init] bridgeId=11111111-2222-3333-4444-555555555555 dir=/x\n"
    b"[bridge:api] POST /v1/environments/bridge -> 200 environment_id=env_01ABC\n"
    b"[bridge:init] Created initial session session_01XYZ\n"
)
_NOTE = b"[clauster] This debug log reached its"


@pytest.fixture
def small_head(monkeypatch):
    """Shrink the kept head so a test writes kilobytes, not megabytes."""
    monkeypatch.setattr(bridge_launch, "DEBUG_LOG_KEEP_HEAD_BYTES", _HEAD)


def _rotate(path: Path, keep: int = 2) -> bool:
    return bridge_launch.rotate_debug_log(path, max_bytes=_MAX, keep_rotated=keep)


def _fill(path: Path, tag: bytes) -> None:
    """Append past the size, the way the CLI writes: a new append-only open per write."""
    with path.open("ab") as fh:
        fh.write((tag + b" " + b"." * 60 + b"\n") * (_MAX // 60 + 1))


def _copy(path: Path, n: int) -> Path:
    return bridge_launch.rotated_log_path(path, n)


# ----- the rotation itself ---------------------------------------------------


def test_a_log_under_the_size_is_left_alone(tmp_path, small_head):
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START + b"x\n" * 10)
    assert _rotate(path) is False
    assert path.read_bytes() == _START + b"x\n" * 10
    assert not _copy(path, 1).exists()


def test_rotation_copies_the_log_and_keeps_its_head(tmp_path, small_head):
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    _fill(path, b"ROUND-1")
    before = path.read_bytes()
    assert _rotate(path) is True
    assert _copy(path, 1).read_bytes() == before  # the whole log, byte for byte
    live = path.read_bytes()
    assert live.startswith(_START)
    kept, note = live.split(_NOTE, 1)
    assert len(kept) <= _HEAD and kept.endswith(b"\n")  # never a half line before the note
    assert b"a-1-1.1.log" in note and note.endswith(b"\n")
    # The bridge's next line lands after the note.
    with path.open("ab") as fh:
        fh.write(b"AFTER-ROTATION\n")
    assert path.read_bytes().endswith(note + b"AFTER-ROTATION\n")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_the_copy_is_owner_only_and_the_live_log_keeps_its_mode(tmp_path, small_head):
    # Both hold the verbatim log (the session URL), like the 0600 log spawn creates.
    path = tmp_path / "a-1-1.log"
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    _fill(path, b"x")
    assert _rotate(path) is True
    assert _copy(path, 1).stat().st_mode & 0o777 == 0o600
    assert path.stat().st_mode & 0o777 == 0o600


def test_rotations_shift_the_copies_and_keep_at_most_keep_rotated(tmp_path, small_head):
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    for n in range(1, 5):
        _fill(path, b"ROUND-%d" % n)
        assert _rotate(path, keep=2) is True
    assert b"ROUND-4" in _copy(path, 1).read_bytes()
    assert b"ROUND-3" in _copy(path, 2).read_bytes()
    assert b"ROUND-4" not in _copy(path, 2).read_bytes()
    assert not _copy(path, 3).exists()
    # The live log has one note, after the startup lines, however often it was cut.
    live = path.read_bytes()
    assert live.startswith(_START) and live.count(_NOTE) == 1


def test_keep_rotated_zero_keeps_no_copy(tmp_path, small_head):
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    _copy(path, 1).write_bytes(b"left by an earlier keep_rotated\n")
    _fill(path, b"x")
    assert _rotate(path, keep=0) is True
    assert not _copy(path, 1).exists()
    assert path.read_bytes().startswith(_START)
    assert b"was removed" in path.read_bytes()


def test_a_lowered_keep_rotated_drops_the_higher_copies(tmp_path, small_head):
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    for n in range(1, 6):
        _copy(path, n).write_bytes(b"old %d\n" % n)
    other = tmp_path / "a-1-10.5.log"  # another spawn's copy: not this log's
    other.write_bytes(b"other\n")
    _fill(path, b"x")
    assert _rotate(path, keep=2) is True
    assert _copy(path, 2).read_bytes() == b"old 1\n"
    assert not any(_copy(path, n).exists() for n in (3, 4, 5, 6))
    assert other.exists()


def test_a_failed_copy_costs_no_older_copy_and_no_cut(tmp_path, small_head, monkeypatch):
    # A full disk on every poll must not shift the good copies out one by one.
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    for n in (1, 2):
        _copy(path, n).write_bytes(b"good %d\n" % n)
    part = bridge_launch.partial_copy_path(path)
    part.write_bytes(b"left by a crash mid-copy\n")
    _fill(path, b"x")
    before = path.read_bytes()

    def no_space(_src, dst):
        dst.write(b"partial")
        raise OSError("no space left on device")

    monkeypatch.setattr(bridge_launch.shutil, "copyfileobj", no_space)
    for _ in range(3):
        with pytest.raises(OSError, match="no space"):
            _rotate(path, keep=2)
    assert _copy(path, 1).read_bytes() == b"good 1\n"
    assert _copy(path, 2).read_bytes() == b"good 2\n"
    assert not _copy(path, 0).exists()
    assert not part.exists()  # a partial copy is the only kind a rotation deletes
    assert path.read_bytes() == before


def test_a_failed_move_after_the_cut_keeps_the_copy_for_the_next_rotation(
    tmp_path, small_head, monkeypatch
):
    # After the cut, the cut output is only in copy 0. A move that fails then (a Windows
    # sharing violation on copy 1) must leave it, and the next rotation moves it in.
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    _copy(path, 1).write_bytes(b"good 1\n")
    _fill(path, b"ROUND-1")
    real_replace = bridge_launch.os.replace

    def busy(src, dst):
        if Path(dst) == _copy(path, 2):
            raise PermissionError("copy 1 is open in another process")
        real_replace(src, dst)

    monkeypatch.setattr(bridge_launch.os, "replace", busy)
    with pytest.raises(PermissionError):
        _rotate(path, keep=3)
    assert b"ROUND-1" in _copy(path, 0).read_bytes()  # complete, and kept
    assert path.stat().st_size < _copy(path, 0).stat().st_size  # the live log was cut
    monkeypatch.setattr(bridge_launch.os, "replace", real_replace)
    _fill(path, b"ROUND-2")
    assert _rotate(path, keep=3) is True
    assert b"ROUND-2" in _copy(path, 1).read_bytes()
    assert b"ROUND-1" in _copy(path, 2).read_bytes()
    assert _copy(path, 3).read_bytes() == b"good 1\n"
    assert not _copy(path, 0).exists()


def test_the_raw_log_rotates_into_raw_copies(tmp_path, small_head):
    # With on-disk redaction the bridge writes the private `.raw.log`; its copies stay in set.
    raw = tmp_path / "a-1-1.raw.log"
    raw.write_bytes(_START)
    _fill(raw, b"x")
    assert _rotate(raw) is True
    assert (tmp_path / "a-1-1.raw.1.log").exists()
    assert SessionRunner._log_set_key("a-1-1.raw.1.log") == "a-1-1"


def test_rotating_a_missing_log_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        _rotate(tmp_path / "gone-1-1.log")


def test_the_note_never_recreates_a_log_deleted_after_the_cut(tmp_path, small_head, monkeypatch):
    path = tmp_path / "a-1-1.log"
    _fill(path, b"x")
    real = bridge_launch.os.truncate

    def cut_then_deleted(p, length):
        real(p, length)
        os.unlink(p)

    monkeypatch.setattr(bridge_launch.os, "truncate", cut_then_deleted)
    with pytest.raises(FileNotFoundError):
        _rotate(path)
    assert not path.exists()


def test_the_kept_head_covers_what_the_log_socket_reads_for_its_masks(tmp_path):
    # Invariant 4: the bridge-log socket learns the ids it masks from the head of the log
    # (`_read_log_head`). A socket opened after a rotation must learn the same ids.
    assert bridge_launch.DEBUG_LOG_KEEP_HEAD_BYTES >= websockets._LOG_HEAD_BYTES
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START + b"y" * 70 + b"\n")
    with path.open("ab") as fh:
        fh.write((b"z" * 200 + b"\n") * (2 * _MB // 201))
    before = bridge_log.parse_bridge_markers(websockets._read_log_head(path))
    assert bridge_launch.rotate_debug_log(path, max_bytes=_MB, keep_rotated=1) is True
    after = bridge_log.parse_bridge_markers(websockets._read_log_head(path))
    assert before.bridge_id and before.environment_id and before.starter_session_id
    assert (after.bridge_id, after.environment_id, after.starter_session_id) == (
        before.bridge_id,
        before.environment_id,
        before.starter_session_id,
    )


# ----- spawn sets and retention -----------------------------------------------


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("app-1700-3.1.log", "app-1700-3"),
        ("app-1700-3.12.log", "app-1700-3"),
        ("app-1700-3.raw.2.log", "app-1700-3"),
        ("app-1700-3.part.log", "app-1700-3"),  # a copy in progress
        ("app-1700-3.raw.part.log", "app-1700-3"),
        ("my-app-1700-3.1.log", "my-app-1700-3"),
        ("app-1700-3.log", "app-1700-3"),
        ("app-1700-3.raw.log", "app-1700-3"),
        ("app-1700-3-cse_01ab.log", "app-1700-3-cse_01ab"),  # a session child's own log
        ("bridge-transcript-cse_01ab.jsonl", "bridge-transcript-cse_01ab.jsonl"),
    ],
)
def test_rotated_copies_join_their_spawn_set(name, key):
    assert SessionRunner._log_set_key(name) == key


def test_retention_prunes_the_rotated_copies_with_their_set(runner_config, tmp_path):
    config, claude_json = runner_config
    config.logs.retention_max_files = 1
    config.logs.retention_max_age_days = 0  # the stamps below are years old
    runner = SessionRunner(config, claude_json=claude_json)
    log_dir = runner._log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    old = [log_dir / f"p-1000-1{s}" for s in (".log", ".1.log", ".2.log", ".stderr.log")]
    new = [log_dir / f"p-2000-2{s}" for s in (".log", ".1.log")]
    for i, p in enumerate(old + new):
        p.write_bytes(b"x\n")
        stamp = 1_700_000_000 + (0 if p in old else 100) + i
        os.utime(p, (stamp, stamp))
    runner._prune_logs(set())
    assert not any(p.exists() for p in old)
    assert all(p.exists() for p in new)


# ----- the runner and the poll loop ------------------------------------------


def _instance(debug: Path | None, raw: Path | None = None) -> RemoteControlInstance:
    return RemoteControlInstance(
        project="x", label="x", bridge_debug_log_path=debug, bridge_raw_log_path=raw
    )


def test_rotate_debug_log_rotates_the_file_the_bridge_writes(runner_config, tmp_path):
    config, claude_json = runner_config
    config.logs.keep_rotated = 1
    runner = SessionRunner(config, claude_json=claude_json)
    public, raw = tmp_path / "a-1-1.log", tmp_path / "a-1-1.raw.log"
    public.write_bytes(b"redacted mirror\n")
    raw.write_bytes(_START + (b"r" * 99 + b"\n") * (11 * _MB // 100))
    runner._rotate_debug_log(_instance(public, raw))
    assert raw.stat().st_size < 300 * 1024
    assert (tmp_path / "a-1-1.raw.1.log").exists()
    assert public.read_bytes() == b"redacted mirror\n"  # the next flush rewrites it
    runner._rotate_debug_log(_instance(None))  # no log path: nothing to do


def test_rotate_debug_log_is_best_effort(runner_config, tmp_path, caplog, monkeypatch):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "a-1-1.log"
    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._rotate_debug_log(_instance(log))  # no file yet: a silent no-op
    assert not caplog.records
    log.write_bytes(b"z\n" * (6 * _MB))

    def refused(_path, _length):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(bridge_launch.os, "truncate", refused)
    with caplog.at_level("WARNING", logger="clauster.runner"):
        runner._rotate_debug_log(_instance(log))
    assert any("could not rotate the debug log" in r.message for r in caplog.records)


async def test_poll_loop_rotates_a_live_bridges_debug_log(runner_config):
    # AC: the keys bound the debug log. A configured 1 MB size and one copy, both not the
    # defaults; an observer never writes the log set.
    config, claude_json = runner_config
    config.logs.bridge_log_max_size_mb = 1
    config.logs.keep_rotated = 1
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.RUNNING
    log = inst.bridge_raw_log_path or inst.bridge_debug_log_path
    assert log is not None
    try:
        start = log.read_bytes()
        with log.open("ab") as fh:
            fh.write((b"c" * 127 + b"\n") * (3 * _MB // 128))
        await runner.poll_once(side_effects=False)
        assert log.stat().st_size > 3 * _MB
        assert not _copy(log, 1).exists()
        await runner.poll_once()
        assert log.stat().st_size < 300 * 1024
        assert log.read_bytes().startswith(start)
        assert _copy(log, 1).stat().st_size > 3 * _MB
        markers = bridge_log.parse_bridge_markers(log.read_text(encoding="utf-8"))
        assert markers.is_ready  # the startup lines stay in the live log
    finally:
        await runner.stop(inst.instance_id)


async def test_poll_loop_leaves_the_debug_log_alone_while_startup_owns_it(
    runner_config, monkeypatch
):
    # The readiness read parses the whole log while the bridge starts.
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "stall")
    monkeypatch.setattr("clauster.spawn_coordinator._READY_TIMEOUT", 0.2)
    config, claude_json = runner_config
    config.claude.startup_grace_seconds = 30
    runner = SessionRunner(config, claude_json=claude_json)
    inst = await runner.spawn("alpha")
    assert inst.status is InstanceStatus.STARTING
    log = inst.bridge_raw_log_path or inst.bridge_debug_log_path
    assert log is not None
    try:
        with log.open("ab") as fh:
            fh.write(b"d\n" * (6 * _MB))
        await runner.poll_once()
        assert inst.status is InstanceStatus.STARTING
        assert log.stat().st_size > 10 * _MB
        assert not _copy(log, 1).exists()
    finally:
        await runner.stop(inst.instance_id)


# ----- review follow-ups -----------------------------------------------------


def test_a_failed_cut_costs_no_older_copy(tmp_path, small_head, monkeypatch):
    # A cut refused on every poll must not shift the good copies out one by one.
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    for n in (1, 2):
        _copy(path, n).write_bytes(b"good %d\n" % n)
    _fill(path, b"x")
    before = path.read_bytes()

    def refused(_path, _length):
        raise PermissionError("the file is in use")

    monkeypatch.setattr(bridge_launch.os, "truncate", refused)
    for _ in range(3):
        with pytest.raises(PermissionError):
            _rotate(path, keep=2)
    assert _copy(path, 1).read_bytes() == b"good 1\n"
    assert _copy(path, 2).read_bytes() == b"good 2\n"
    assert not _copy(path, 0).exists()
    assert path.read_bytes() == before


def test_a_writer_that_does_not_append_stops_the_rotation(tmp_path, small_head):
    # A writer without append writes at its old offset after a cut, behind a run of zeros.
    # The next rotation sees the zeros after its own note and refuses to cut again.
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_START)
    _fill(path, b"x")
    old_size = path.stat().st_size
    assert _rotate(path) is True
    with path.open("r+b") as fh:  # the old offset, as a plain descriptor would write
        fh.seek(old_size)
        fh.write(b"y\n" * 10)
    assert b"\x00" in path.read_bytes()
    with pytest.raises(bridge_launch.DebugLogNotAppended):
        _rotate(path)
    assert not _copy(path, 2).exists()


def test_the_note_prefix_inside_a_bridge_line_does_not_move_the_cut(tmp_path, small_head):
    # Only a note at the start of a line is an earlier rotation's note.
    path = tmp_path / "a-1-1.log"
    echoed = b"[DEBUG] tool output: " + _NOTE + b" 1 KiB rotation size.\n"
    path.write_bytes(_START + echoed)
    _fill(path, b"x")
    assert _rotate(path) is True
    assert path.read_bytes().startswith(_START + echoed)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need a privilege on Windows")
def test_the_copy_refuses_a_symlink_planted_after_the_unlink(tmp_path, small_head, monkeypatch):
    path = tmp_path / "a-1-1.log"
    _fill(path, b"x")
    target = tmp_path / "elsewhere.txt"
    target.write_bytes(b"not a log\n")
    real_unlink = Path.unlink

    def unlink_then_plant(self, missing_ok=False):
        real_unlink(self, missing_ok=missing_ok)
        if self.name == "a-1-1.part.log" and not self.is_symlink():
            self.symlink_to(target)

    monkeypatch.setattr(Path, "unlink", unlink_then_plant)
    with pytest.raises(FileExistsError):
        _rotate(path)
    assert target.read_bytes() == b"not a log\n"


def test_a_name_without_the_spawn_stem_keeps_its_own_set():
    assert SessionRunner._log_set_key("foo.1.log") == "foo.1"
    assert SessionRunner._log_set_key("app-1700.1.log") == "app-1700.1"


@pytest.mark.parametrize("redact_now", [True, False])
def test_rotate_debug_log_picks_the_file_from_disk(runner_config, tmp_path, redact_now):
    # `logs.redact_session_url` changed while the bridge outlived a restart: the row's raw
    # path follows the new setting, but the bridge still writes the file it started with.
    config, claude_json = runner_config
    config.logs.redact_session_url = redact_now
    config.logs.keep_rotated = 1
    runner = SessionRunner(config, claude_json=claude_json)
    public = tmp_path / "a-1-1.log"
    raw = tmp_path / "a-1-1.raw.log"
    big = _START + (b"r" * 99 + b"\n") * (11 * _MB // 100)
    if redact_now:  # started without redaction: only the public log exists
        public.write_bytes(big)
        runner._rotate_debug_log(_instance(public, raw))
        assert public.stat().st_size < 300 * 1024
        assert _copy(public, 1).exists()
    else:  # started with redaction: the bridge writes the raw log
        public.write_bytes(b"stale mirror\n")
        raw.write_bytes(big)
        runner._rotate_debug_log(_instance(public, public))
        assert raw.stat().st_size < 300 * 1024
        assert _copy(raw, 1).exists()
        assert public.read_bytes() == b"stale mirror\n"


def test_a_writer_that_does_not_append_is_warned_about_once(runner_config, tmp_path, caplog):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    log = tmp_path / "a-1-1.log"
    note = _NOTE + b" 10240 KiB rotation size. Output was removed.\n"
    log.write_bytes(_START + note + b"\x00" * (11 * _MB) + b"late\n")
    with caplog.at_level("WARNING", logger="clauster.runner"):
        for _ in range(3):
            runner._rotate_debug_log(_instance(log))
    warnings = [r for r in caplog.records if "does not append" in r.message]
    assert len(warnings) == 1
    assert log.stat().st_size > 11 * _MB


def test_the_session_end_scan_reads_a_line_cut_by_a_rotation(tmp_path):
    # An archive request logged after one scan and before a rotation is in the copy only.
    from clauster.session_ends import LinkEvidence, SessionEndTracker

    sid, env = "session_01XYZXYZXYZ", "env_01ABCDEFGHJK"
    path = tmp_path / "a-1-1.log"
    path.write_bytes(
        b"[bridge:api] POST /v1/environments/bridge -> 200 environment_id=" + env.encode() + b"\n"
        b"[bridge:init] Created initial session " + sid.encode() + b"\n"
    )
    with path.open("ab") as fh:
        fh.write((b"y" * 127 + b"\n") * (2 * _MB // 128))
    tracker = SessionEndTracker()
    assert tracker.evidence(path, sid, env) is LinkEvidence.LIVE
    with path.open("ab") as fh:
        fh.write(
            b"2026-11-17T02:24:01.000Z [DEBUG] [bridge:api] POST /v1/sessions/"
            + sid.encode()
            + b"/archive\n"
        )
    assert bridge_launch.rotate_debug_log(path, max_bytes=_MB, keep_rotated=1) is True
    assert tracker.evidence(path, sid, env) is LinkEvidence.ARCHIVED


def test_a_note_right_at_the_end_of_the_kept_head_is_still_found(tmp_path, small_head):
    # The kept head is cut at its last full line, so the note can start just before the
    # read limit and end past it. The zero check must still see the byte after it.
    path = tmp_path / "a-1-1.log"
    line = b"h" * 99 + b"\n"
    path.write_bytes(line * (_HEAD // len(line)) + b"g" * (_HEAD % len(line) - 5) + b"\n")
    _fill(path, b"x")
    old_size = path.stat().st_size
    assert _rotate(path) is True
    with path.open("r+b") as fh:
        fh.seek(old_size)
        fh.write(b"y\n" * 10)
    with pytest.raises(bridge_launch.DebugLogNotAppended):
        _rotate(path)


def test_a_log_that_starts_with_a_note_is_cut_at_that_note(tmp_path, small_head):
    # A first rotation of a log with no full line in its head kept nothing before its note.
    path = tmp_path / "a-1-1.log"
    path.write_bytes(_NOTE + b" 64 KiB rotation size. Output was removed.\n")
    _fill(path, b"x")
    assert _rotate(path) is True
    live = path.read_bytes()
    assert live.startswith(_NOTE) and live.count(_NOTE) == 1


def test_the_session_end_scan_skips_a_copy_shorter_than_its_offset(tmp_path):
    # A copy shorter than what the scan already read is not this log's rotation: start over.
    from clauster.session_ends import LinkEvidence, SessionEndTracker

    sid, env = "session_01XYZXYZXYZ", "env_01ABCDEFGHJK"
    path = tmp_path / "a-1-1.log"
    start = b"[bridge:api] POST /v1/environments/bridge -> 200 environment_id=" + env.encode()
    path.write_bytes(start + b"\n" + b"y\n" * 1000)
    tracker = SessionEndTracker()
    assert tracker.evidence(path, sid, env) is LinkEvidence.LIVE
    _copy(path, 1).write_bytes(
        b"2026-11-17T02:24:01.000Z [DEBUG] [bridge:api] POST /v1/sessions/"
        + sid.encode()
        + b"/archive\n"
    )
    path.write_bytes(start + b"\n")
    assert tracker.evidence(path, sid, env) is LinkEvidence.LIVE
