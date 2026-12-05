"""Bridge-log retention/rotation policy (#348): logs.retention_* prunes old log sets."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from clauster.bridge_prune import is_cli_owned
from clauster.runner import SessionRunner

# Longest-match-first, same order as SessionRunner._LOG_SET_SUFFIXES (incl. the #534
# `.screen.json` live-screen sidecar, so these tests verify it's pruned with its set).
_SUFFIXES = (".raw.log", ".stderr.log", ".keeper.json", ".keeper.log", ".screen.json", ".log")


def _runner(runner_config) -> SessionRunner:
    config, claude_json = runner_config
    return SessionRunner(config, claude_json=claude_json)


def _make_set(
    log_dir: Path, name: str, ms: int, *, age_days: float = 0.0, size: int = 16
) -> list[Path]:
    """Create one spawn's log set (all siblings) with a backdated mtime; return its files."""
    log_dir.mkdir(parents=True, exist_ok=True)
    mtime = time.time() - age_days * 86400
    paths = []
    for suf in _SUFFIXES:
        p = log_dir / f"{name}-{ms}-1{suf}"
        # The .log carries the bulk (as in real spawns); siblings stay tiny.
        p.write_bytes(b"x" * (size if suf == ".log" else 16))
        os.utime(p, (mtime, mtime))
        paths.append(p)
    return paths


def test_retention_disabled_is_noop(runner_config):
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 0
    runner._config.logs.retention_max_files = 0
    runner._config.logs.retention_max_total_mb = 0
    old = _make_set(runner._log_dir, "alpha", 1, age_days=999)
    runner._prune_logs(set())
    assert all(p.exists() for p in old)  # nothing pruned when every dimension is off


def test_retention_by_age_deletes_old_set_keeps_recent(runner_config):
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    runner._config.logs.retention_max_files = 0
    runner._config.logs.retention_max_total_mb = 0
    old = _make_set(runner._log_dir, "alpha", 1, age_days=40)
    fresh = _make_set(runner._log_dir, "alpha", 2, age_days=1)
    runner._prune_logs(set())
    assert not any(p.exists() for p in old)  # whole set gone, all siblings
    assert all(p.exists() for p in fresh)


def test_retention_by_count_keeps_newest_n(runner_config):
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 0
    runner._config.logs.retention_max_files = 2
    runner._config.logs.retention_max_total_mb = 0
    sets = [_make_set(runner._log_dir, "alpha", i, age_days=4 - i) for i in range(4)]
    runner._prune_logs(set())
    # Newest two (i=2,3) survive; oldest two (i=0,1) pruned.
    assert not any(p.exists() for p in sets[0])
    assert not any(p.exists() for p in sets[1])
    assert all(p.exists() for p in sets[2])
    assert all(p.exists() for p in sets[3])


def test_retention_by_total_size_deletes_oldest_until_under_cap(runner_config):
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 0
    runner._config.logs.retention_max_files = 0
    runner._config.logs.retention_max_total_mb = 1
    # Three sets ~0.45MB each (~1.35MB total) > 1MB cap -> oldest pruned until under.
    half_mb = 450_000
    sets = [_make_set(runner._log_dir, "alpha", i, age_days=3 - i, size=half_mb) for i in range(3)]
    runner._prune_logs(set())
    assert not any(p.exists() for p in sets[0])  # oldest dropped
    assert all(p.exists() for p in sets[1])  # middle kept (under cap once oldest is gone)
    assert all(p.exists() for p in sets[2])  # newest kept
    total = sum(p.stat().st_size for p in runner._log_dir.iterdir())
    assert total <= 1 * 1024 * 1024


def test_retention_size_cap_smaller_than_one_set_prunes_it(runner_config):
    # A single set that alone exceeds the cap is pruned entirely (the size loop runs to
    # exhaustion rather than breaking early).
    runner = _runner(runner_config)
    runner._config.logs.retention_max_total_mb = 1
    only = _make_set(runner._log_dir, "alpha", 1, age_days=1, size=1_200_000)  # ~1.2MB > 1MB
    runner._prune_logs(set())
    assert not any(p.exists() for p in only)


def test_retention_tolerates_unlink_failure(runner_config, monkeypatch):
    # A delete that fails (e.g. a transient FS error) must be swallowed, not crash.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_files = 1
    _make_set(runner._log_dir, "alpha", 1, age_days=5)
    _make_set(runner._log_dir, "alpha", 2, age_days=1)

    def _boom(self: Path, *a, **k):
        raise OSError("nope")

    monkeypatch.setattr(Path, "unlink", _boom)
    runner._prune_logs(set())  # must not raise


def test_retention_tolerates_listdir_failure(runner_config, monkeypatch):
    # If the logs dir can't be listed, prune fails closed (returns) without crashing.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_files = 1
    runner._log_dir.mkdir(parents=True, exist_ok=True)

    def _boom(self: Path, *a, **k):
        raise OSError("denied")

    monkeypatch.setattr(Path, "iterdir", _boom)
    runner._prune_logs(set())  # must not raise


def test_keeper_log_groups_with_its_set(runner_config):
    # The keeper sidecar's `.keeper.log` is a 5th sibling — it must prune WITH its set,
    # not survive in an orphan `<stem>.keeper` bucket.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    old = _make_set(runner._log_dir, "alpha", 1, age_days=40)
    keeper_log = next(p for p in old if p.name.endswith(".keeper.log"))
    assert runner._log_set_key(keeper_log.name) == "alpha-1-1"  # same key as the set
    runner._prune_logs(set())
    assert not keeper_log.exists()  # pruned with the rest of the set


def test_protected_set_is_never_pruned(runner_config):
    # A set key in `protected` (live instances, snapshotted on the loop) survives pruning
    # even when it's old enough to be doomed by age.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    live = _make_set(runner._log_dir, "alpha", 1, age_days=99)
    protected = {runner._log_set_key(live[0].name)}
    runner._prune_logs(protected)
    assert all(p.exists() for p in live)  # protected despite being 99 days old


# ----- TASK-614: files the claude CLI writes in the logs folder ---------------------------

# The shapes the CLI (2.1.337) writes next to a bridge's `--debug-file` `<name>-<ms>-<seq>.log`:
# a session child's debug log `<stem>-<session id>.log`, its logger rotation `<file>.1`, and a
# session transcript `bridge-transcript-<session id>.jsonl`. A `.gz` copy counts as the file.
_SID = "cse_01AbCdEfGhIjKlMnOpQrStUv"
_CLI_FILES = (
    f"bridge-transcript-{_SID}.jsonl",
    f"bridge-transcript-{_SID}.jsonl.gz",
    "bridge-transcript-session_01AbCd.jsonl",
    f"alpha-1700000000000-3-{_SID}.log",
    f"alpha-1700000000000-3-{_SID}.log.1",
    f"alpha-1700000000000-3-{_SID}.log.gz",
    f"alpha-1700000000000-3-{_SID}.log.1.gz",
    "my-app-1700000000000-3-session_01AbCd.log",
    # With `logs.redact_session_url` the bridge's `--debug-file` is `<stem>.raw.log`.
    f"alpha-1700000000000-3.raw-{_SID}.log",
    f"alpha-1700000000000-3.raw-{_SID}.log.1",
)


def _write(path: Path, size: int, age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    mtime = time.time() - age_days * 86400
    os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize("name", _CLI_FILES)
def test_retention_never_deletes_a_cli_owned_file(runner_config, name):
    # Old enough for the age limit, bigger than the size cap, and one of two sets for the
    # count limit: every dimension would doom it, and it still stays.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    runner._config.logs.retention_max_files = 1
    runner._config.logs.retention_max_total_mb = 1
    _make_set(runner._log_dir, "alpha", 1, age_days=1)
    cli = _write(runner._log_dir / name, 1_200_000, age_days=999)
    assert is_cli_owned(cli)
    runner._prune_logs(set())
    assert cli.exists()


@pytest.mark.parametrize("name", _CLI_FILES)
def test_a_cli_owned_file_takes_no_retention_slot(runner_config, name):
    # The newest file and over the size cap: counted, it would push the Clauster set out by
    # count and by size. Left out, the Clauster set is the only set and stays.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 0
    runner._config.logs.retention_max_files = 1
    runner._config.logs.retention_max_total_mb = 1
    ours = _make_set(runner._log_dir, "alpha", 1, age_days=1)
    _write(runner._log_dir / name, 1_200_000, age_days=0)
    runner._prune_logs(set())
    assert all(p.exists() for p in ours)


def test_retention_never_deletes_the_cli_latest_symlink(runner_config):
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    runner._config.logs.retention_max_files = 1
    target = _write(runner._log_dir / f"alpha-1700000000000-3-{_SID}.log", 16, age_days=999)
    link = runner._log_dir / "latest"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot make a symlink (Windows without the privilege)")
    _make_set(runner._log_dir, "alpha", 2, age_days=1)
    runner._prune_logs(set())
    assert link.is_symlink()
    assert target.exists()


def test_a_regular_file_named_latest_is_pruned_as_before(runner_config):
    # Only the CLI's symlink is skipped. A plain file of that name is no CLI file.
    runner = _runner(runner_config)
    runner._config.logs.retention_max_age_days = 30
    plain = _write(runner._log_dir / "latest", 16, age_days=999)
    assert not is_cli_owned(plain)
    runner._prune_logs(set())
    assert not plain.exists()


def test_clauster_owned_sets_are_pruned_exactly_as_before(runner_config, tmp_path):
    # The same Clauster files, alone and next to CLI files, keep the same survivors.
    def _run(log_dir: Path, *, with_cli: bool) -> set[str]:
        config, claude_json = runner_config
        runner = SessionRunner(config, claude_json=claude_json)
        runner._log_dir = runner._prune._log_dir = log_dir
        runner._config.logs.retention_max_age_days = 30
        runner._config.logs.retention_max_files = 2
        runner._config.logs.retention_max_total_mb = 1
        ages = (40, 6, 5, 4, 3)
        sizes = (16, 16, 16, 600_000, 600_000)
        for i, (age, size) in enumerate(zip(ages, sizes, strict=True)):
            _make_set(log_dir, "alpha", i, age_days=age, size=size)
            _write(log_dir / f"alpha-{i}-1.1.log", 16, age_days=age)
            _write(log_dir / f"alpha-{i}-1.raw.2.log", 16, age_days=age)
        _write(log_dir / "stray.txt", 16, age_days=50)  # an unknown file: a set of its own
        if with_cli:
            for name in _CLI_FILES:
                _write(log_dir / name, 700_000, age_days=0)
        runner._prune_logs(set())
        return {p.name for p in log_dir.iterdir() if not is_cli_owned(p)}

    alone = _run(tmp_path / "alone", with_cli=False)
    mixed = _run(tmp_path / "mixed", with_cli=True)
    assert alone == mixed
    # Age drops set 0 and the stray file, the count keeps sets 4 and 3, and the size cap
    # (2 x 600 kB > 1 MB) then drops set 3, the older one. Each set leaves whole.
    expected = {f"alpha-4-1{s}" for s in (*_SUFFIXES, ".1.log", ".raw.2.log")}
    assert alone == expected


@pytest.mark.parametrize(
    "project",
    ["alpha", "a-1-2-cse_x", "x-cse_abc", "bridge-transcript-cse_01", "latest", "session_1"],
)
@pytest.mark.parametrize(
    "suffix",
    [*_SUFFIXES, ".1.log", ".raw.3.log", ".part.log", ".raw.part.log"],
)
def test_no_clauster_file_reads_as_cli_owned(tmp_path, project, suffix):
    # Project names allow `-` and `_`, so a hostile name must not make a Clauster file look
    # like a CLI file: it would then escape retention.
    name = f"{project}-1700000000000-3{suffix}"
    assert SessionRunner._log_set_key(name) == f"{project}-1700000000000-3"
    assert not is_cli_owned(tmp_path / name)


@pytest.mark.parametrize(
    "name",
    [
        f"bridge-transcript-{_SID}.json",  # not the CLI's `.jsonl`
        f"bridge-transcript-{_SID}.jsonl.1",  # the CLI appends to a transcript, never rotates it
        f"alpha-{_SID}.log",  # no `-<ms>-<seq>` bridge stem
        "alpha-1700000000000-3-cse_01-ab.log",  # a `-` in the id
        "alpha-1700000000000-3-abc_01.log",  # not a `cse_` / `session_` id
        f"alpha-1700000000000-3-{_SID}.log.2",  # the CLI keeps one `.1` copy only
        f"alpha-1700000000000-3.stderr-{_SID}.log",  # only `.raw` is a bridge debug file
    ],
)
def test_near_misses_are_not_cli_owned(tmp_path, name):
    assert not is_cli_owned(tmp_path / name)
