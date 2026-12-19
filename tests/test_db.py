"""Tests for the persistence foundation (#362): engine, stores, bootstrap, import.

Covers the round-trip the issue's "Done when" calls for (create/read/update),
the one-time JSON→SQLite import, the fail-closed migration + import paths, the
SQLite PRAGMAs, and the full-replace prune semantics the JSON callers rely on.
"""

from __future__ import annotations

import json
import logging
from unittest import mock

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from clauster.db import bootstrap
from clauster.db.bootstrap import MigrationError, import_legacy_json, upgrade_to_head
from clauster.db.engine import (
    _LIVE_ENGINES,
    DB_FILENAME,
    _arm_sqlite_pragmas,
    create_db_engine,
    dispose_engine,
    dispose_live_engines,
    make_session_factory,
    resolve_url,
)
from clauster.db.persistence import Persistence

# ----- engine ------------------------------------------------------------


def test_resolve_url_defaults_to_sqlite_under_state_dir(tmp_path):
    url = resolve_url(tmp_path)
    assert url.startswith("sqlite:///")
    assert url.endswith(f"/{DB_FILENAME}")


def test_sqlite_pragmas_are_armed(tmp_path):
    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
            assert conn.execute(text("PRAGMA journal_mode")).scalar().lower() == "wal"
            assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 5000
    finally:
        engine.dispose()


def test_sqlite_wal_unavailable_warns(caplog):
    """The connect hook warns when SQLite can't honor WAL (no silent durability loss).

    An in-memory database can never use WAL — ``PRAGMA journal_mode=WAL`` returns
    ``memory`` — which is the same downgrade a network/overlay filesystem produces,
    so it exercises the warn branch without needing an exotic mount.
    """
    engine = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False})
    _arm_sqlite_pragmas(engine)
    try:
        with caplog.at_level(logging.WARNING, logger="clauster.db.engine"), engine.connect():
            pass
    finally:
        engine.dispose()
    assert any("WAL mode unavailable" in r.message for r in caplog.records)


def test_create_engine_creates_state_dir_0700(tmp_path):
    state_dir = tmp_path / "nested" / "state"
    engine = create_db_engine(state_dir)
    try:
        assert state_dir.is_dir()
    finally:
        engine.dispose()


def test_live_registry_holds_strong_ref_until_disposed(tmp_path):
    """The engine registry must survive GC of an unreferenced engine.

    A throwaway ``SessionRunner(cfg)`` / ``Persistence`` is unreferenced the instant its
    expression ends. A ``WeakSet`` would drop it before test teardown, letting CPython's
    cyclic GC (3.13+) finalize its SQLite connection mid-run with an "unclosed database"
    ResourceWarning. A strong registry pins it so ``dispose_live_engines`` can close it
    deterministically. Guards the #887 follow-up (WeakSet → strong set).
    """
    import gc

    engine = create_db_engine(tmp_path)
    engine_id = id(engine)
    assert engine in _LIVE_ENGINES
    del engine
    gc.collect()  # a WeakSet would have dropped it here; a strong set keeps it
    assert any(id(e) == engine_id for e in _LIVE_ENGINES)
    dispose_live_engines()
    assert not _LIVE_ENGINES  # teardown disposes + clears


def test_dispose_engine_deregisters_from_live_registry(tmp_path):
    """A deliberate ``dispose_engine`` drops the engine from the strong registry.

    Keeps the registry bounded in a long-lived process: every deliberate dispose removes
    its own entry, so create-then-dispose cycles never accumulate.
    """
    engine = create_db_engine(tmp_path)
    assert engine in _LIVE_ENGINES
    dispose_engine(engine)
    assert engine not in _LIVE_ENGINES


# ----- StateStore round-trip --------------------------------------------


@pytest.fixture
def persistence(tmp_path):
    p = Persistence(tmp_path)
    yield p
    p.dispose()


IID_A = "aaaaaaaa-0000-0000-0000-000000000001"
IID_B = "bbbbbbbb-0000-0000-0000-000000000002"


def test_state_round_trip_create_read_update(persistence):
    store = persistence.state_store()
    assert store.load() == {}
    store.save({IID_A: {"project_name": "alpha", "label": "A", "spawn_mode": "session"}})
    assert store.load() == {
        IID_A: {"project_name": "alpha", "label": "A", "spawn_mode": "session"}
    }
    # update in place (same key) preserves identity, changes fields
    store.save({IID_A: {"project_name": "alpha", "label": "A2", "permission_mode": "plan"}})
    assert store.load() == {
        IID_A: {"project_name": "alpha", "label": "A2", "permission_mode": "plan"}
    }


def test_state_save_is_full_replace_pruning_absent_keys(persistence):
    store = persistence.state_store()
    store.save(
        {
            IID_A: {"project_name": "a", "label": "a"},
            IID_B: {"project_name": "b", "label": "b"},
        }
    )
    store.save({IID_B: {"project_name": "b", "label": "b2"}})  # a dropped -> pruned
    assert store.load() == {IID_B: {"project_name": "b", "label": "b2"}}


def test_state_absent_fields_stay_absent(persistence):
    store = persistence.state_store()
    store.save({IID_A: {"project_name": "a", "label": "a"}})  # no modes set
    loaded = store.load()[IID_A]
    # None columns omitted, like the JSON store (project_name is always present)
    assert loaded == {"project_name": "a", "label": "a"}


def test_state_update_with_blank_project_name_keeps_existing(persistence):
    # Re-saving an existing instance_id whose record omits project_name must NOT blank
    # the row's project_name (the _sync `if project_name:` guard on the update path).
    store = persistence.state_store()
    store.save({IID_A: {"project_name": "a", "label": "one"}})
    store.save({IID_A: {"label": "two"}})  # no project_name -> keep the prior "a"
    loaded = store.load()[IID_A]
    assert loaded["project_name"] == "a"
    assert loaded["label"] == "two"


def test_state_persists_across_reopen(tmp_path):
    p1 = Persistence(tmp_path)
    p1.state_store().save({IID_A: {"project_name": "a", "label": "kept", "resume_mode": "pty"}})
    p1.dispose()
    p2 = Persistence(tmp_path)
    try:
        assert p2.state_store().load() == {
            IID_A: {"project_name": "a", "label": "kept", "resume_mode": "pty"}
        }
    finally:
        p2.dispose()


# ----- HostedStateStore round-trip --------------------------------------


def test_hosted_round_trip(persistence):
    store = persistence.hosted_state_store()
    store.save(
        {"pid-1": {"project": "alpha", "label": "H", "daemon_last_seq": 9, "agent_pid": 42}}
    )
    assert store.load() == {
        "pid-1": {"project": "alpha", "label": "H", "daemon_last_seq": 9, "agent_pid": 42}
    }


def test_hosted_agent_start_ticks_round_trips(persistence):
    # #1404: the drift-immune half of the orphan-recovery pair must survive the store, or
    # `_is_orphan` falls back to the epoch that NTP moves and files a survivor as lost.
    # A row without it round-trips unchanged — `_present` drops the NULL, exactly as the
    # JSON store dropped an absent key — so an older build's row keeps loading.
    store = persistence.hosted_state_store()
    store.save({"pid-1": {"project": "alpha", "agent_proc_start": 1000.0, "agent_start_ticks": 0}})
    assert store.load() == {
        "pid-1": {"project": "alpha", "agent_proc_start": 1000.0, "agent_start_ticks": 0}
    }
    store.save({"pid-1": {"project": "alpha", "agent_proc_start": 1000.0}})
    assert store.load() == {"pid-1": {"project": "alpha", "agent_proc_start": 1000.0}}


def test_hosted_agent_boot_id_round_trips_and_stays_absent_when_unset(persistence):
    # #1401: the boot id must survive the store beside the ticks, or a spawned agent's
    # cross-boot defense is lost on the first restart and `is_killable_hosted` falls back to
    # the coarse epoch. A row without it (a pre-#1401 row) round-trips unchanged — `_present`
    # drops the NULL, exactly as the JSON store dropped an absent key — so an older build loads.
    store = persistence.hosted_state_store()
    store.save(
        {
            "pid-1": {
                "project": "alpha",
                "agent_proc_start": 1000.0,
                "agent_start_ticks": 770579,
                "agent_boot_id": "boot-uuid-1",
            },
            "pid-legacy": {"project": "alpha", "agent_proc_start": 2000.0},
        }
    )
    loaded = store.load()
    assert loaded["pid-1"]["agent_boot_id"] == "boot-uuid-1"
    assert "agent_boot_id" not in loaded["pid-legacy"]


def test_hosted_parked_requests_round_trip_and_stay_absent_when_none(persistence):
    # TASK-537: the prompts a Direct Session waits on must survive the store whole (the
    # allow-unchanged answer sends the original input back), and a row with none, or one an
    # older build wrote, loads without the key.
    parked = [
        {
            "request_id": "perm-1",
            "subtype": "can_use_tool",
            "request": {"tool_name": "Bash", "input": {"command": "ls -la", "n": [1, 2]}},
        }
    ]
    store = persistence.hosted_state_store()
    store.save(
        {
            "pid-1": {"project": "alpha", "parked_requests": parked},
            "pid-none": {"project": "alpha", "parked_requests": None},
            "pid-legacy": {"project": "alpha"},
        }
    )
    loaded = store.load()
    assert loaded["pid-1"]["parked_requests"] == parked
    assert "parked_requests" not in loaded["pid-none"]
    assert "parked_requests" not in loaded["pid-legacy"]
    # A SQL NULL, not the JSON text "null" (none_as_null), so an IS NULL query finds it.
    with persistence._engine.connect() as conn:
        nulls = conn.execute(
            text("SELECT process_id FROM hosted_sessions WHERE parked_requests IS NULL")
        ).scalars()
        assert set(nulls) == {"pid-none", "pid-legacy"}


def test_hosted_save_prunes_absent_keys(persistence):
    store = persistence.hosted_state_store()
    store.save({"pid-1": {"project": "a"}, "pid-2": {"project": "b"}})
    store.save({"pid-2": {"project": "b2"}})
    assert store.load() == {"pid-2": {"project": "b2"}}


def test_hosted_instance_id_round_trips(persistence):
    # Regression guard for #841: the DB-backed hosted store must round-trip
    # instance_id exactly like the JSON store, so a restart can restore the
    # per-runtime id a client may have cached.
    store = persistence.hosted_state_store()
    iid = "33333333-3333-4333-8333-333333333333"
    store.save({"pid-1": {"project": "alpha", "instance_id": iid}})
    assert store.load() == {"pid-1": {"project": "alpha", "instance_id": iid}}


def test_hosted_instance_id_absent_stays_absent(persistence):
    # A record saved without instance_id (older client, or a pre-migration row)
    # loads with the column NULL -> omitted, same "absent stays absent" contract
    # as every other nullable hosted field. The caller's `.get("instance_id")`
    # then falls through to the model's default_factory, minting a fresh id.
    store = persistence.hosted_state_store()
    store.save({"pid-1": {"project": "alpha"}})
    loaded = store.load()["pid-1"]
    assert "instance_id" not in loaded


def test_state_worktree_name_round_trips_and_stays_absent_when_unset(persistence):
    # #1241: the pty worktree name is normally DERIVED from the instance_id, so it is
    # persisted only for a session a keeper-only reattach had to card under a fresh id.
    # It has to survive the restart after that session ends — that is when the Resume
    # which would otherwise build a second worktree happens. A row without it stays
    # absent, so the ordinary session keeps deriving.
    store = persistence.state_store()
    store.save(
        {
            "iid-recovered": {"project_name": "alpha", "worktree_name": "clauster-0a1b2c3d"},
            "iid-derived": {"project_name": "alpha"},
        }
    )
    loaded = store.load()
    assert loaded["iid-recovered"]["worktree_name"] == "clauster-0a1b2c3d"
    assert "worktree_name" not in loaded["iid-derived"]


def test_state_bridge_boot_id_round_trips_and_stays_absent_when_unset(persistence):
    # #1401: the boot id must survive the store beside the pair, or a spawned bridge's
    # cross-boot defense is lost on the first restart. A row without it (a pre-#1401 row, or
    # a pointer/sidecar reattach) round-trips unchanged — `_present` drops the NULL — so an
    # older build's row keeps loading on ticks alone.
    store = persistence.state_store()
    store.save(
        {
            "iid-spawned": {
                "project_name": "alpha",
                "bridge_pid": 4242,
                "bridge_proc_start": 1000.0,
                "bridge_start_ticks": 770579,
                "bridge_boot_id": "boot-uuid-1",
            },
            "iid-legacy": {"project_name": "alpha", "bridge_pid": 4243},
        }
    )
    loaded = store.load()
    assert loaded["iid-spawned"]["bridge_boot_id"] == "boot-uuid-1"
    assert "bridge_boot_id" not in loaded["iid-legacy"]


def test_state_store_leaves_an_old_sandbox_mode_column_alone(tmp_path):
    # The per-launch sandbox option is removed: the store neither reads nor writes the
    # `sandbox_mode` column 0014 added (#1101). A row an older build wrote with "on" must
    # load (without the key) and survive a save unchanged on disk, so an older Clauster that
    # still maps the column reads exactly what it wrote, and a new row stays NULL.
    p1 = Persistence(tmp_path)
    try:
        p1.state_store().save({"iid-old": {"project_name": "alpha", "label": "Alpha"}})
        with p1._engine.begin() as conn:
            conn.execute(text("UPDATE instances SET sandbox_mode = 'on'"))
    finally:
        p1.dispose()
    p2 = Persistence(tmp_path)
    try:
        store = p2.state_store()
        loaded = store.load()
        assert loaded == {"iid-old": {"project_name": "alpha", "label": "Alpha"}}
        # A record that still carries the key (a pre-removal runner's dict) is not written.
        store.save(
            {
                "iid-old": {**loaded["iid-old"], "sandbox_mode": "off"},
                "iid-new": {"project_name": "alpha", "sandbox_mode": "on"},
            }
        )
        with p2._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT instance_id, sandbox_mode FROM instances ORDER BY instance_id")
            ).all()
    finally:
        p2.dispose()
    assert rows == [("iid-new", None), ("iid-old", "on")]


# ----- fail-closed read + raising save -----------------------------------


def test_state_load_degrades_to_empty_on_db_error(persistence):
    store = persistence.state_store()
    # A read failure must degrade to {} (the JSON store's corrupt-file fail-closed
    # posture), never crash on startup.
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        assert store.load() == {}


def test_state_load_strict_raises_oserror_on_db_error(persistence):
    store = persistence.state_store()
    # The REFRESH read (#949) must raise, not degrade to {}: swapping a known-good
    # merge base for an empty one would turn the next full-replace save into a mass
    # prune. OSError mirrors save()'s translation so callers handle one type.
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        with pytest.raises(OSError, match="state load failed"):
            store.load_strict()


def test_state_load_strict_round_trips_like_load(persistence):
    store = persistence.state_store()
    store.save({IID_A: {"project_name": "a", "label": "x"}})
    assert store.load_strict() == store.load()


def test_hosted_load_degrades_to_empty_on_db_error(persistence):
    store = persistence.hosted_state_store()
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        assert store.load() == {}


def test_hosted_load_strict_raises_oserror_on_db_error(persistence):
    # TASK-611.5: the startup restore must tell a failed read from a store with no rows.
    store = persistence.hosted_state_store()
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        with pytest.raises(OSError, match="hosted-state load failed"):
            store.load_strict()


def test_hosted_load_strict_round_trips_like_load(persistence):
    store = persistence.hosted_state_store()
    store.save({"p1": {"project": "a"}})
    assert store.load_strict() == store.load() != {}


def test_state_save_raises_oserror_on_db_error(persistence):
    store = persistence.state_store()
    # A write failure surfaces as OSError so the callers' best-effort `except OSError`
    # (a stale cursor, never a failed spawn) keeps working unchanged.
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        with pytest.raises(OSError, match="state save failed"):
            store.save({IID_A: {"project_name": "a", "label": "a"}})


def test_hosted_save_raises_oserror_on_db_error(persistence):
    store = persistence.hosted_state_store()
    with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
        with pytest.raises(OSError, match="hosted-state save failed"):
            store.save({"pid-1": {"project": "a"}})


# ----- migration fail-closed --------------------------------------------


def test_upgrade_to_head_wraps_failure_in_migration_error(tmp_path):
    engine = create_db_engine(tmp_path)
    try:
        with mock.patch.object(bootstrap.command, "upgrade", side_effect=RuntimeError("boom")):
            with pytest.raises(MigrationError, match="boom"):
                upgrade_to_head(engine, tmp_path)
    finally:
        engine.dispose()


def test_alembic_ini_is_ascii_readable_under_ascii_locale():
    # #1015: the frozen binary started with no LANG/LC_ALL resolves configparser's
    # default encoding to ASCII, so a non-ASCII byte in alembic.ini (an em-dash in
    # a comment) crashed the very first migration on a fresh DB. Read the packaged
    # ini exactly as configparser does under that locale — any non-ASCII byte
    # re-raises the UnicodeDecodeError this regression guards against.
    import configparser

    parser = configparser.ConfigParser()
    with open(bootstrap._ALEMBIC_INI, encoding="ascii") as fh:
        parser.read_file(fh)
    assert parser.has_section("alembic")


@pytest.mark.real_migration  # drives Alembic itself; the template copy would bypass it
def test_persistence_propagates_migration_error(tmp_path):
    with mock.patch.object(bootstrap.command, "upgrade", side_effect=RuntimeError("boom")):
        with pytest.raises(MigrationError):
            Persistence(tmp_path)


@pytest.mark.real_migration  # drives Alembic itself; the template copy would bypass it
def test_persistence_disposes_engine_when_construction_fails(tmp_path):
    # A failed startup step must dispose the just-built engine (no pool leak) before
    # propagating — the caller never receives the object to dispose() itself.
    from clauster.db import persistence as persistence_mod

    with (
        mock.patch.object(bootstrap.command, "upgrade", side_effect=RuntimeError("boom")),
        mock.patch.object(persistence_mod, "dispose_engine") as disposed,
    ):
        with pytest.raises(MigrationError):
            Persistence(tmp_path)
    disposed.assert_called_once()


def test_migration_creates_all_foundation_tables(tmp_path):
    p = Persistence(tmp_path)
    try:
        with p.session_factory() as session:
            names = set(
                session.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).scalars()
            )
        assert {"projects", "instances", "hosted_sessions"} <= names
    finally:
        p.dispose()


# ----- pre-migration snapshot (#795) -------------------------------------


def test_snapshot_written_when_migration_pending(tmp_path):
    # Migrate only through 0002 (0003 left pending), then bring to head via
    # upgrade_to_head: since current != head, a pre-migration snapshot must land
    # in state_dir/backups/ before Alembic runs.
    from alembic import command as alembic_command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            alembic_command.upgrade(cfg, "f4424422f656")  # stop just before 0003
        backups_dir = tmp_path / "backups"
        assert not backups_dir.exists()
        upgrade_to_head(engine, tmp_path)
        snapshots = list(backups_dir.glob("pre-*.db"))
        assert len(snapshots) == 1
        assert snapshots[0].name.startswith("pre-f4424422f656-")
    finally:
        engine.dispose()


def test_snapshot_not_written_on_already_at_head_restart(tmp_path):
    # A fresh DB's very first migration IS pending (current=None != head), so the
    # first upgrade_to_head writes one snapshot. A second call against the same,
    # now-current schema must NOT write another — the plain-restart no-op case.
    engine = create_db_engine(tmp_path)
    try:
        upgrade_to_head(engine, tmp_path)
        backups_dir = tmp_path / "backups"
        first = list(backups_dir.glob("pre-*.db"))
        assert len(first) == 1
        upgrade_to_head(engine, tmp_path)
        assert list(backups_dir.glob("pre-*.db")) == first
    finally:
        engine.dispose()


def test_backup_before_migrate_false_skips_snapshot_entirely(tmp_path):
    engine = create_db_engine(tmp_path)
    try:
        upgrade_to_head(engine, tmp_path, backup_before_migrate=False)
        assert not (tmp_path / "backups").exists()
    finally:
        engine.dispose()


def test_prune_snapshots_keeps_only_the_newest_n_by_mtime(tmp_path):
    # Retention must key on mtime, NOT filename: the name is pre-<current>-<head>-<stamp>
    # and the leading revision ids are arbitrary Alembic hashes. Here the revision-id
    # prefixes are deliberately ordered OPPOSITE to time (the newest file has the
    # lexicographically-smallest prefix), so a name-sort would wrongly prune the newest.
    import os

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    # index 0 = oldest (prefix "zzz"), index 7 = newest (prefix "sss") — prefix order is
    # the REVERSE of time order, so a lexicographic sort disagrees with mtime.
    prefixes = ["zzz", "yyy", "xxx", "www", "vvv", "uuu", "ttt", "sss"]
    made = []
    for i, pfx in enumerate(prefixes):
        p = backups_dir / f"pre-{pfx}-head-2026010{i}T000000_000000Z.db"
        p.write_text("x")
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))  # ascending mtime = increasing recency
        made.append(p)
    bootstrap._prune_snapshots(backups_dir, keep=5)
    remaining = set(backups_dir.glob("pre-*.db"))
    assert remaining == set(made[-5:])  # the 5 newest-by-mtime survive
    # Regression guard vs a name-sort: the newest file (smallest-sorting prefix) must live,
    # the oldest (largest-sorting prefix) must be pruned.
    assert made[-1] in remaining
    assert made[0] not in remaining


def test_snapshot_prunes_pre_existing_snapshots_beyond_retention(tmp_path):
    # 6 pre-existing snapshot files + 1 freshly written one must prune to the
    # default retention of 5 — exercising the prune call inside the snapshot path.
    engine = create_db_engine(tmp_path)
    try:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        for i in range(6):
            (backups_dir / f"pre-old-old-2026010{i}T000000_000000Z.db").write_text("x")
        with engine.connect() as conn:
            current, head = bootstrap._pending_revision(conn)
        bootstrap._snapshot_before_migrate(engine, tmp_path, current, head)
        assert len(list(backups_dir.glob("pre-*.db"))) == 5
    finally:
        engine.dispose()


def test_snapshot_failure_logs_warning_and_migration_still_proceeds(tmp_path, caplog):
    # Failure policy (#795): a snapshot write failure is a WARNING, never fatal —
    # the migration (already transactional/fail-closed) must still complete.
    engine = create_db_engine(tmp_path)
    try:
        with (
            caplog.at_level(logging.WARNING, logger="clauster.db.bootstrap"),
            mock.patch("sqlite3.connect", side_effect=OSError("disk full")),
        ):
            upgrade_to_head(engine, tmp_path)  # must not raise
        assert "pre-migration snapshot failed" in caplog.text
        with engine.connect() as conn:
            current, head = bootstrap._pending_revision(conn)
        assert current == head  # migration completed despite the snapshot failure
    finally:
        engine.dispose()


def test_snapshot_skips_in_memory_engine(tmp_path):
    engine = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False})
    try:
        bootstrap._snapshot_before_migrate(engine, tmp_path, "a", "b")
        assert not (tmp_path / "backups").exists()
    finally:
        engine.dispose()


def test_snapshot_skips_when_db_file_not_yet_created(tmp_path):
    # The engine is built but never connected, so sqlite hasn't created the file
    # yet — nothing to snapshot.
    db_path = tmp_path / "clauster.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    try:
        assert not db_path.exists()
        bootstrap._snapshot_before_migrate(engine, tmp_path, "a", "b")
        assert not (tmp_path / "backups").exists()
    finally:
        engine.dispose()


@pytest.mark.real_migration  # drives Alembic itself; the template copy would bypass it
def test_persistence_snapshots_on_first_boot_by_default(tmp_path):
    p = Persistence(tmp_path)
    try:
        assert list((tmp_path / "backups").glob("pre-*.db"))
    finally:
        p.dispose()


@pytest.mark.real_migration  # negative twin of the marked test above: without a REAL
# migration the assertion is vacuous — no snapshot is written because nothing migrated
def test_persistence_backup_before_migrate_false_skips_snapshot(tmp_path):
    p = Persistence(tmp_path, backup_before_migrate=False)
    try:
        assert not (tmp_path / "backups").exists()
    finally:
        p.dispose()


# ----- one-time JSON import ----------------------------------------------


def _seed_json(state_dir):
    (state_dir / "state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "alpha": {
                        "label": "A",
                        "intentional_stop": True,
                        "spawn_mode": "session",
                        "permission_mode": "plan",
                    }
                },
            }
        )
    )
    (state_dir / "hosted_state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sessions": {"pid-1": {"project": "alpha", "label": "H", "daemon_last_seq": 5}},
            }
        )
    )


def _legacy_iid(project_name):
    # Mirrors bootstrap._project_instance_id: the deterministic UUID the import
    # derives for a legacy project-keyed record (issue 777).
    import uuid as _uuid

    return str(_uuid.uuid5(_uuid.NAMESPACE_DNS, f"clauster.instance.{project_name}"))


def test_first_boot_imports_legacy_json_and_retires_files(tmp_path):
    _seed_json(tmp_path)
    p = Persistence(tmp_path)
    try:
        assert p.state_store().load() == {
            _legacy_iid("alpha"): {
                "project_name": "alpha",
                "label": "A",
                "intentional_stop": True,
                "spawn_mode": "session",
                "permission_mode": "plan",
            }
        }
        assert p.hosted_state_store().load() == {
            "pid-1": {"project": "alpha", "label": "H", "daemon_last_seq": 5}
        }
    finally:
        p.dispose()
    # The JSON files are retired (renamed), not deleted.
    assert not (tmp_path / "state.json").exists()
    assert (tmp_path / "state.json.imported").exists()
    assert not (tmp_path / "hosted_state.json").exists()
    assert (tmp_path / "hosted_state.json.imported").exists()


def test_import_is_one_time_not_repeated_on_reopen(tmp_path):
    _seed_json(tmp_path)
    Persistence(tmp_path).dispose()  # first boot imports + retires
    # Recreate a stray state.json (as if a user copied an old file back); the
    # schema is no longer empty, so it must NOT be re-imported on top of live rows.
    (tmp_path / "state.json").write_text(
        json.dumps({"schema_version": 1, "instances": {"ghost": {"label": "G"}}})
    )
    p = Persistence(tmp_path)
    try:
        loaded = p.state_store().load()
        projects = {v.get("project_name") for v in loaded.values()}
        assert "ghost" not in projects  # not re-imported over existing rows
        assert "alpha" in projects
    finally:
        p.dispose()
    assert (tmp_path / "state.json").exists()  # left intact (no re-import)


def test_no_import_when_no_legacy_json(tmp_path):
    p = Persistence(tmp_path)
    try:
        assert p.state_store().load() == {}
    finally:
        p.dispose()


def test_import_with_only_state_json_present(tmp_path):
    # Only state.json exists (no hosted_state.json): it imports + retires, and the
    # absent hosted file's _retire is a no-op (never errors on a missing path).
    (tmp_path / "state.json").write_text(
        json.dumps({"schema_version": 1, "instances": {"solo": {"label": "S"}}})
    )
    p = Persistence(tmp_path)
    try:
        assert p.state_store().load() == {
            _legacy_iid("solo"): {"project_name": "solo", "label": "S"}
        }
        assert p.hosted_state_store().load() == {}
    finally:
        p.dispose()
    assert (tmp_path / "state.json.imported").exists()
    assert not (tmp_path / "hosted_state.json.imported").exists()


def test_import_failure_leaves_json_intact(tmp_path):
    _seed_json(tmp_path)
    engine = create_db_engine(tmp_path)
    upgrade_to_head(engine, tmp_path)
    factory = make_session_factory(engine)
    try:
        with mock.patch.object(bootstrap.StateStore, "_sync", side_effect=SQLAlchemyError):
            assert import_legacy_json(tmp_path, factory) is False
    finally:
        engine.dispose()
    # Fail-closed: the JSON is untouched, available for a retry next boot.
    assert (tmp_path / "state.json").exists()
    assert not (tmp_path / "state.json.imported").exists()


def test_retire_tolerates_rename_failure(tmp_path, caplog):
    _seed_json(tmp_path)
    engine = create_db_engine(tmp_path)
    upgrade_to_head(engine, tmp_path)
    factory = make_session_factory(engine)
    try:
        with mock.patch("pathlib.Path.rename", side_effect=OSError("denied")):
            # Import still succeeds; the rename failure is logged, not fatal.
            assert import_legacy_json(tmp_path, factory) is True
    finally:
        engine.dispose()
    assert "could not retire" in caplog.text


def test_import_retires_empty_present_json_without_importing(tmp_path):
    # Legacy files PRESENT but parse to empty dicts: the import transaction commits,
    # nothing is imported (imported=False, no "imported ..." log), and the files are
    # still retired so a later boot doesn't re-trigger. Covers bootstrap 120->126.
    (tmp_path / "state.json").write_text(json.dumps({"schema_version": 1, "instances": {}}))
    (tmp_path / "hosted_state.json").write_text(json.dumps({"schema_version": 1, "sessions": {}}))
    engine = create_db_engine(tmp_path)
    upgrade_to_head(engine, tmp_path)
    factory = make_session_factory(engine)
    try:
        assert import_legacy_json(tmp_path, factory) is False
    finally:
        engine.dispose()
    assert (tmp_path / "state.json.imported").exists()
    assert (tmp_path / "hosted_state.json.imported").exists()
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "hosted_state.json").exists()


def test_import_of_a_corrupt_legacy_file_commits_and_keeps_a_copy(tmp_path, caplog):
    # The headline of #1384, at the seam it actually matters: two of these shapes used
    # to raise out of KeyedJsonStore.load, and import_legacy_json catches only
    # SQLAlchemyError/OSError, so the exception killed the boot. Now each degrades to no
    # records -- the transaction still commits, BOTH files are retired, and the copy
    # written from inside the open transaction does not abort it. It also leaves the
    # database with no rows, which is what keeps the runbook's recovery step open.
    (tmp_path / "state.json").write_text("[" * 100_000, encoding="utf-8")
    (tmp_path / "hosted_state.json").write_bytes(b"\xff\xfe\x00not utf-8")
    engine = create_db_engine(tmp_path)
    upgrade_to_head(engine, tmp_path)
    factory = make_session_factory(engine)
    try:
        with caplog.at_level("WARNING", logger="clauster"):
            assert import_legacy_json(tmp_path, factory) is False
    finally:
        engine.dispose()

    assert (tmp_path / "state.json.imported").exists()
    assert (tmp_path / "hosted_state.json.imported").exists()
    assert (tmp_path / "state.json.corrupt.bak").read_text(encoding="utf-8") == "[" * 100_000
    assert (tmp_path / "hosted_state.json.corrupt.bak").read_bytes() == b"\xff\xfe\x00not utf-8"
    assert sum("ignoring corrupt" in r.getMessage() for r in caplog.records) == 2

    # The precondition docs/operations.md step 3 states: a first upgrade whose only
    # legacy files were damaged still leaves _schema_is_empty true, so putting a
    # repaired .corrupt.bak back and restarting really does re-run the import.
    engine = create_db_engine(tmp_path)
    try:
        with make_session_factory(engine)() as session:
            assert bootstrap._schema_is_empty(session) is True
    finally:
        engine.dispose()


def test_import_leaves_an_unreadable_legacy_file_in_place_and_retries(tmp_path, caplog):
    # An unreadable file is not a corrupt one: nothing was read, so there is no copy and
    # nothing was imported. KeyedJsonStore.load() degrades it to {} all the same, and the
    # import used to commit that and rename the file to *.imported, which hid records it
    # never read. Now the read error fails the import: neither file is retired, nothing is
    # half-imported, and the next boot tries again.
    _seed_json(tmp_path)
    (tmp_path / "state.json").unlink()
    # read_text on a directory raises IsADirectoryError on POSIX and PermissionError on
    # Windows, both OSError, with no chmod (which Windows and root both ignore).
    (tmp_path / "state.json").mkdir()
    engine = create_db_engine(tmp_path)
    upgrade_to_head(engine, tmp_path)
    factory = make_session_factory(engine)
    try:
        with caplog.at_level("WARNING", logger="clauster"):
            assert import_legacy_json(tmp_path, factory) is False
        assert (tmp_path / "state.json").is_dir()
        assert (tmp_path / "hosted_state.json").is_file()
        assert not list(tmp_path.glob("*.imported"))
        assert not list(tmp_path.glob("*.corrupt.bak"))
        assert "legacy JSON import failed; leaving JSON in place" in caplog.text
        with factory() as session:
            assert bootstrap._schema_is_empty(session) is True

        # Once the file is readable again, the next boot imports both.
        (tmp_path / "state.json").rmdir()
        _seed_json(tmp_path)
        assert import_legacy_json(tmp_path, factory) is True
    finally:
        engine.dispose()
    assert (tmp_path / "state.json.imported").is_file()
    assert (tmp_path / "hosted_state.json.imported").is_file()


# ----- packaged migration env: standalone + offline paths ----------------


def _standalone_cfg(db_path):
    """Build an alembic Config that locates the packaged env without an injected conn."""
    cfg = Config(str(bootstrap._ALEMBIC_INI))
    cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def test_env_standalone_online_builds_own_engine(tmp_path):
    # No config.attributes["connection"]: env.run_migrations_online() falls through to
    # engine_from_config and opens its own connection. Covers env.py lines 63-75.
    from alembic import command

    db_path = tmp_path / "standalone.db"
    cfg = _standalone_cfg(db_path)
    command.upgrade(cfg, "head")
    # Connect directly at db_path (not create_db_engine, which always targets
    # <state_dir>/clauster.db) — this only verifies the migration wrote the tables.
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    try:
        with engine.connect() as conn:
            names = set(
                conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
            )
        assert {"projects", "instances", "hosted_sessions"} <= names
    finally:
        engine.dispose()


def test_env_standalone_online_honors_db_url_env(tmp_path, monkeypatch):
    # CLAUSTER_DB_URL overrides the ini url in the standalone online path (env.py 64-66).
    from alembic import command

    db_path = tmp_path / "via_env.db"
    monkeypatch.setenv("CLAUSTER_DB_URL", f"sqlite:///{db_path.as_posix()}")
    cfg = Config(str(bootstrap._ALEMBIC_INI))
    cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    command.upgrade(cfg, "head")
    assert db_path.exists()  # the env-supplied URL drove the engine, not the (unset) ini url


def test_env_offline_mode_emits_sql(tmp_path, capsys):
    # sql=True puts alembic in offline/--sql mode: env.run_migrations_offline() emits DDL
    # to stdout with no DB connection. Covers env.py lines 30-41 and the offline branch (79).
    from alembic import command

    cfg = _standalone_cfg(tmp_path / "offline.db")
    command.upgrade(cfg, "head", sql=True)
    out = capsys.readouterr().out
    assert "CREATE TABLE" in out
    assert "projects" in out
    assert not (tmp_path / "offline.db").exists()  # offline never touched a real DB
    # Migration 0003's offline branch: the instance-id re-key emits its set-based
    # copy into instances_new (no per-row Python INSERT, since there's no connection
    # to read rows through). Asserting it proves the is_offline_mode() branch ran.
    assert "INSERT INTO instances_new" in out
    assert "randomblob" in out  # the offline-only random-UUID id expression


def test_instance_id_migration_rekeys_existing_row_with_deterministic_uuid(tmp_path):
    # Online upgrade THROUGH 0003 with a pre-existing (project-name-keyed) instances
    # row: the re-key copies it to the new instance_id PK using the deterministic
    # UUID5 (namespace=DNS, name="clauster.instance.<project>"). Covers 0003's online
    # copy loop + _project_instance_id — a fresh-empty-DB upgrade has no rows to copy.
    import uuid

    from alembic import command

    expected_iid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "clauster.instance.alpha"))
    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            # Stop just before 0003 (0002 is the session_events revision), then seed a
            # legacy row keyed by project_name (the pre-777 shape).
            command.upgrade(cfg, "f4424422f656")
            conn.execute(
                text(
                    "INSERT INTO projects (name, created_at, updated_at) "
                    "VALUES ('alpha', '2026-01-01', '2026-01-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO instances "
                    "(project_name, label, resume_mode, created_at, updated_at) "
                    "VALUES ('alpha', 'Alpha', 'pty', '2026-01-01', '2026-01-01')"
                )
            )
            command.upgrade(cfg, "head")  # runs 0003's re-key over the seeded row
            rows = conn.execute(
                text("SELECT instance_id, project_name, label, resume_mode FROM instances")
            ).all()
        assert rows == [(expected_iid, "alpha", "Alpha", "pty")]
    finally:
        engine.dispose()


def test_hosted_instance_id_migration_adds_and_drops_nullable_column(tmp_path):
    # 0005 adds a nullable instance_id column to hosted_sessions (#841); upgrading
    # to head must expose it, and downgrading one step must cleanly remove it
    # again without disturbing the rest of the table (SQLite has no native ALTER,
    # so this also covers the batch_alter_table add/drop path on this backend).
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "instance_id" in columns

            command.downgrade(cfg, "c28a9ef64664")  # one step back, pre-0005
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "instance_id" not in columns
            assert "claustrum_process_id" in columns  # the rest of the table survives
    finally:
        engine.dispose()


def test_hosted_agent_start_ticks_migration_adds_and_drops_nullable_column(tmp_path):
    # 0011 adds a nullable agent_start_ticks column to hosted_sessions (#1404). Upgrading to
    # head must expose it, and downgrading one step must remove it without disturbing the
    # rest of the table — SQLite has no native ALTER, so this also covers the
    # batch_alter_table add/drop path, which rebuilds the table.
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "agent_start_ticks" in columns

            # Pinned by revision id, not "-1". A relative step silently re-aims at whatever
            # ends up below this migration, so it would keep passing after a parent change
            # even if that change were wrong.
            command.downgrade(cfg, "c1f4a70b9e63")  # 0010 — this migration's parent
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "agent_start_ticks" not in columns
            # The rest of the table survives the rebuild, including its orphan-recovery pair.
            assert {"claustrum_process_id", "agent_pid", "agent_proc_start"} <= columns
    finally:
        engine.dispose()


def test_hosted_agent_boot_id_migration_adds_and_drops_nullable_column(tmp_path):
    # 0013 adds a nullable agent_boot_id column to hosted_sessions (#1401). Upgrading to head
    # must expose it, and downgrading one step must remove it without disturbing the rest of
    # the table — SQLite has no native ALTER, so this also covers the batch_alter_table
    # add/drop path, which rebuilds the table.
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "agent_boot_id" in columns

            # Pinned by revision id, not "-1": a relative step silently re-aims at whatever
            # ends up below this migration if the parent ever changes.
            command.downgrade(cfg, "d0a7c3f21b84")  # 0012 — this migration's parent
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "agent_boot_id" not in columns
            # The rest of the table survives the rebuild, including its orphan-recovery pair.
            assert {"claustrum_process_id", "agent_pid", "agent_start_ticks"} <= columns
    finally:
        engine.dispose()


def test_hosted_parked_requests_migration_adds_and_drops_nullable_column(tmp_path):
    # 0015 adds a nullable parked_requests JSON column to hosted_sessions (TASK-537). A row
    # that predates it survives the upgrade with the column NULL, and downgrading to the
    # parent drops the column and keeps the row (batch_alter_table rebuilds the table).
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "9f7e9be8c129")  # 0014 — this migration's parent
            conn.execute(
                text(
                    "INSERT INTO hosted_sessions (claustrum_process_id, project, created_at, "
                    "updated_at) VALUES ('pid-old', 'alpha', '2026-01-01', '2026-01-01')"
                )
            )
            command.upgrade(cfg, "2c6e8a4f1d93")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "parked_requests" in columns
            assert conn.execute(
                text("SELECT claustrum_process_id, parked_requests FROM hosted_sessions")
            ).all() == [("pid-old", None)]

            # Pinned by revision id, not "-1": a relative step silently re-aims at whatever
            # ends up below this migration if the parent ever changes.
            command.downgrade(cfg, "9f7e9be8c129")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "parked_requests" not in columns
            assert conn.execute(
                text("SELECT claustrum_process_id, project FROM hosted_sessions")
            ).all() == [("pid-old", "alpha")]
    finally:
        engine.dispose()


def test_hosted_transport_migration_renames_the_key_and_keeps_a_1_6_row(tmp_path):
    # 0016 renames the key to the transport-neutral process_id and adds a nullable
    # transport column (TASK-611.3). A row a 1.6 build wrote keeps its id, reads back with
    # no transport, and the engine reads that as the claustrum daemon, the only transport
    # 1.6 had. The downgrade drops the column and restores the old key name.
    from alembic import command
    from sqlalchemy.orm import sessionmaker

    from clauster import hosted
    from clauster.db.stores import HostedStateStore as SqlHostedStateStore
    from clauster.hosted import HostedManager

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "2c6e8a4f1d93")  # 0015, the schema 1.6 shipped
            conn.execute(
                text(
                    "INSERT INTO hosted_sessions (claustrum_process_id, project, label, "
                    "daemon_last_seq, created_at, updated_at) VALUES ('pid-old', 'alpha', "
                    "'Alpha', 42, '2026-01-01', '2026-01-01')"
                )
            )
            command.upgrade(cfg, "7b3d5e9a2c41")
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert {"process_id", "transport"} <= columns
            assert "claustrum_process_id" not in columns

            store = SqlHostedStateStore(sessionmaker(bind=conn))
            loaded = store.load()
            assert loaded == {
                "pid-old": {"project": "alpha", "label": "Alpha", "daemon_last_seq": 42}
            }
            row = HostedManager._instance_from_record("pid-old", loaded["pid-old"])
            assert row.hosted_transport is None
            assert hosted._kind_of(row) == "claustrum"
            # A keeper row round-trips its transport kind.
            store.save({**loaded, "pid-new": {"project": "beta", "transport": "stream-keeper"}})
            assert store.load()["pid-new"] == {"project": "beta", "transport": "stream-keeper"}

            command.downgrade(cfg, "2c6e8a4f1d93")  # pinned by id, not "-1"
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(hosted_sessions)")).all()
            }
            assert "transport" not in columns and "process_id" not in columns
            assert conn.execute(
                text("SELECT claustrum_process_id, project FROM hosted_sessions ORDER BY 1")
            ).all() == [("pid-new", "beta"), ("pid-old", "alpha")]
    finally:
        engine.dispose()


def test_instance_bridge_boot_id_migration_adds_and_drops_nullable_column(tmp_path):
    # 0012 adds a nullable bridge_boot_id column to instances (#1401). Upgrading to head must
    # expose it, and downgrading one step must remove it without disturbing the rest of the
    # table — SQLite has no native ALTER, so this also covers the batch_alter_table add/drop
    # path, which rebuilds the table.
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert "bridge_boot_id" in columns

            # Pinned by revision id, not "-1". A relative step silently re-aims at whatever
            # ends up below this migration, so it would keep passing after the parent is
            # retargeted even if the retarget were wrong.
            command.downgrade(cfg, "c4f1b6a2e590")  # 0011 — this migration's parent
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert "bridge_boot_id" not in columns
            # The rest of the table survives the rebuild, including the pair it completes.
            assert {"bridge_pid", "bridge_proc_start", "bridge_start_ticks"} <= columns
    finally:
        engine.dispose()


def _seed_pre_sandbox_row(conn) -> None:
    """Seed one ``instances`` row in the shape a pre-0014 build wrote (no sandbox column)."""
    conn.execute(
        text(
            "INSERT INTO projects (name, created_at, updated_at) "
            "VALUES ('alpha', '2026-01-01', '2026-01-01')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO instances "
            "(instance_id, project_name, label, resume_mode, created_at, updated_at) "
            "VALUES ('iid-old', 'alpha', 'Alpha', 'standard', '2026-01-01', '2026-01-01')"
        )
    )


def test_instance_sandbox_mode_migration_adds_and_drops_nullable_column(tmp_path):
    # 0014 adds a nullable sandbox_mode column to instances (#1101). A row that predates it
    # must survive the upgrade with the column NULL, and downgrading to the parent must drop
    # the column and keep the row — SQLite has no native ALTER, so this also covers the
    # batch_alter_table add/drop path, which rebuilds the table in both directions.
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "f3a9d1c7b204")  # 0013 — this migration's parent
            _seed_pre_sandbox_row(conn)
            command.upgrade(cfg, "9f7e9be8c129")
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert "sandbox_mode" in columns
            assert conn.execute(
                text("SELECT instance_id, label, sandbox_mode FROM instances")
            ).all() == [("iid-old", "Alpha", None)]

            # Pinned by revision id, not "-1": a relative step silently re-aims at whatever
            # ends up below this migration if the parent ever changes.
            command.downgrade(cfg, "f3a9d1c7b204")
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert "sandbox_mode" not in columns
            assert conn.execute(text("SELECT instance_id, label FROM instances")).all() == [
                ("iid-old", "Alpha")
            ]
    finally:
        engine.dispose()


@pytest.mark.real_migration  # defensive: the DB file exists, so the stub runs the real upgrade
def test_pre_sandbox_row_loads_through_persistence(tmp_path):
    # #1101: a database written by a pre-0014 build is upgraded by Persistence on the next
    # boot. Its existing row must load with no `sandbox_mode` key (the store no longer reads
    # the column, now that the per-launch sandbox option is removed) and save back cleanly.
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "f3a9d1c7b204")  # stop at 0013, before the column exists
            _seed_pre_sandbox_row(conn)
            conn.commit()
    finally:
        engine.dispose()

    expected = {"iid-old": {"project_name": "alpha", "label": "Alpha", "resume_mode": "standard"}}
    p1 = Persistence(tmp_path)  # the real upgrade_to_head runs 0014 over the seeded row
    try:
        store = p1.state_store()
        assert store.load() == expected
        store.save(expected)
    finally:
        p1.dispose()
    p2 = Persistence(tmp_path)
    try:
        assert p2.state_store().load() == expected
    finally:
        p2.dispose()


def test_the_migration_chain_has_exactly_one_head():
    """A second Alembic head must red CI here, not fail every app boot (#1401).

    Alembic chains on revision IDs, not filenames, so PRs authored in parallel can each set
    ``down_revision`` to the same parent and each look fine alone. Merged together they are
    multiple heads, and ``bootstrap._pending_revision`` calls
    ``ScriptDirectory.get_current_head()``, which raises ``MultipleHeads`` — so the damage is
    not a broken migration but a refusal to BOOT, for every user, on upgrade.

    This is a cheap structural assertion with no engine and no database: it walks the versions
    directory only. It is written for the general case rather than for one PR's own ordering,
    so it keeps earning its place as the chain grows.
    """
    from alembic.script import ScriptDirectory

    cfg = Config(str(bootstrap._ALEMBIC_INI))
    cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, (
        "the migration chain forked into multiple heads "
        f"({sorted(heads)}) — every `upgrade_to_head` and every app boot raises "
        "MultipleHeads until one is rebased onto the other"
    )


def test_baseline_downgrade_drops_all_tables(tmp_path):
    # Upgrade then downgrade-to-base against an injected connection drops every foundation
    # table. Covers 0001_baseline.downgrade() (lines 70-72).
    from alembic import command

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "base")
            names = set(
                conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
            )
        assert not ({"projects", "instances", "hosted_sessions"} & names)
    finally:
        engine.dispose()


# ----- packaged migration packages import cleanly ------------------------


def test_migration_packages_import():
    import clauster.db.migrations as migrations_pkg
    import clauster.db.migrations.versions as versions_pkg

    assert migrations_pkg.__doc__
    assert versions_pkg.__doc__


def test_project_rex_session_id_migration_adds_and_drops_the_column(tmp_path):
    # 0017 adds a nullable rex_session_id to projects (TASK-636). A project row written
    # before it keeps its name and reads back with no stored id; the downgrade drops it.
    from alembic import command
    from sqlalchemy.orm import sessionmaker

    from clauster.db.stores import RexSessionStore

    engine = create_db_engine(tmp_path)
    try:
        with engine.connect() as conn:
            cfg = Config(str(bootstrap._ALEMBIC_INI))
            cfg.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "7b3d5e9a2c41")  # 0016, the schema before the Rex launcher
            conn.execute(
                text(
                    "INSERT INTO projects (name, created_at, updated_at) "
                    "VALUES ('alpha', '2026-01-01', '2026-01-01')"
                )
            )
            command.upgrade(cfg, "e4a91c7d2b58")
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(projects)")).all()}
            assert "rex_session_id" in columns
            # And the tab of each Rex-launched bridge, on its instance row.
            inst_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert {"rex_session_id", "rex_block_id"} <= inst_cols
            store = RexSessionStore(sessionmaker(bind=conn))
            assert store.get("alpha") is None
            store.set("alpha", "session:1")
            store.set("beta", "session:2")  # a project with no row yet gets one
            assert (store.get("alpha"), store.get("beta")) == ("session:1", "session:2")

            command.downgrade(cfg, "7b3d5e9a2c41")  # pinned by id, not "-1"
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(projects)")).all()}
            assert "rex_session_id" not in columns
            inst_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(instances)")).all()}
            assert not {"rex_session_id", "rex_block_id"} & inst_cols
            assert conn.execute(text("SELECT name FROM projects ORDER BY 1")).all() == [
                ("alpha",),
                ("beta",),
            ]
    finally:
        engine.dispose()


def test_rex_session_store_reads_none_and_drops_a_write_on_a_db_error(tmp_path, caplog):
    persistence = Persistence(tmp_path)
    try:
        store = persistence.rex_session_store()
        with mock.patch.object(store, "_sessions", side_effect=SQLAlchemyError("boom")):
            assert store.get("alpha") is None
            store.set("alpha", "session:1")  # logged, never raised
        assert "rex session read failed" in caplog.text
        assert "rex session write failed" in caplog.text
        assert store.get("alpha") is None
    finally:
        persistence.dispose()


def test_rex_session_store_set_updates_a_project_row_another_writer_made_first(tmp_path, caplog):
    # The instance save creates a project row on demand, so it can insert the row between
    # this store's read and its insert. The insert then fails on the unique name: the write
    # must update the row that now exists, not drop the session id.
    from sqlalchemy.orm import Session

    persistence = Persistence(tmp_path)
    try:
        store = persistence.rex_session_store()
        store.set("alpha", "session:0")  # the row the other writer made
        real_get = Session.get
        calls = {"n": 0}

        def _get(self, entity, ident, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # read before the other writer's insert landed
            return real_get(self, entity, ident, **kw)

        with mock.patch.object(Session, "get", _get):
            store.set("alpha", "session:1")
        assert calls["n"] == 2  # the lost insert was retried as an update
        assert store.get("alpha") == "session:1"
        assert "rex session write failed" not in caplog.text
    finally:
        persistence.dispose()


def test_rex_session_store_set_logs_when_the_retry_loses_the_race_too(tmp_path, caplog):
    from sqlalchemy.orm import Session

    persistence = Persistence(tmp_path)
    try:
        store = persistence.rex_session_store()
        store.set("alpha", "session:0")
        with mock.patch.object(Session, "get", lambda self, entity, ident, **kw: None):
            store.set("alpha", "session:1")  # both inserts fail: logged, never raised
        assert caplog.text.count("rex session write failed") == 1
        assert store.get("alpha") == "session:0"
    finally:
        persistence.dispose()
