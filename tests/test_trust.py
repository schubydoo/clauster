from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from clauster import atomicio, claude_json, trust

# The advisory flock is POSIX-only; on Windows `atomicio.fcntl` is None and the
# cross-process lock degrades to a no-op, so the serialization/lock-file tests don't
# apply. (`claude_json._locked` layers `atomicio.inproc_path_lock` +
# `atomicio.cross_process_lock`; trust routes its writes through it.)
needs_fcntl = pytest.mark.skipif(
    atomicio.fcntl is None, reason="advisory flock is POSIX-only (no fcntl)"
)
# POSIX-only behaviours: file-mode preservation (Windows stat reports 0o666 for any
# writable file) and atomic concurrent os.replace (Windows raises WinError 5 on a
# racing replace; the advisory lock that would serialize it is itself POSIX-only).
# Gate on os.name, NOT hasattr(os, "fchmod") — fchmod exists on Windows 3.13+ but the
# POSIX mode semantics still don't apply.
needs_posix = pytest.mark.skipif(
    os.name != "posix", reason="POSIX file-mode / atomic-replace semantics"
)


def test_trust_directory_sets_flag_and_preserves_other_keys(tmp_path: Path):
    cj = tmp_path / "claude.json"
    cj.write_text(
        json.dumps({"projects": {"/other": {"hasTrustDialogAccepted": True}}, "misc": 1})
    )
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)
    data = json.loads(cj.read_text())

    assert (
        data["projects"][claude_json.claude_project_key(target.resolve())][
            "hasTrustDialogAccepted"
        ]
        is True
    )
    assert data["projects"]["/other"]["hasTrustDialogAccepted"] is True  # untouched
    assert data["misc"] == 1  # unrelated keys preserved


def test_trust_directory_creates_backup_once(tmp_path: Path):
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"projects": {}}))
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)
    backup = cj.with_suffix(cj.suffix + ".bak")
    assert backup.exists()
    assert json.loads(backup.read_text()) == {"projects": {}}  # pre-modification snapshot


def test_is_trusted_git_repo_requires_own_key(tmp_path: Path):
    # is_trusted drives the spawn gate (runner._spawn_locked). Under Claude Code
    # 2.1.232+ (#1224) a git repo is NOT trusted by an ancestor grant — only its own
    # key — so the gate fails closed rather than passing a spawn the CLI then rejects.
    cj = tmp_path / "claude.json"
    repo = tmp_path / "projects" / "repo"
    (repo / ".git").mkdir(parents=True)

    cj.write_text(json.dumps({"projects": {str(repo.parent): {"hasTrustDialogAccepted": True}}}))
    assert trust.is_trusted(repo, cj) is False  # ancestor grant no longer counts

    trust.trust_directory(repo, cj)  # grant the repo its own key
    assert trust.is_trusted(repo, cj) is True


def test_is_trusted_non_git_dir_inherits(tmp_path: Path):
    # A non-repo directory still inherits trust from a trusted ancestor (#1224 keeps
    # the CLI's non-git behaviour), so the gate lets it through.
    cj = tmp_path / "claude.json"
    plain = tmp_path / "projects" / "plain"
    plain.mkdir(parents=True)
    cj.write_text(json.dumps({"projects": {str(plain.parent): {"hasTrustDialogAccepted": True}}}))
    assert trust.is_trusted(plain, cj) is True


def test_trust_directory_idempotent_and_is_trusted(tmp_path: Path):
    cj = tmp_path / "claude.json"
    cj.write_text("{}")
    target = tmp_path / "proj"
    target.mkdir()

    assert trust.is_trusted(target, cj) is False
    trust.trust_directory(target, cj)
    trust.trust_directory(target, cj)  # second call must not corrupt
    assert trust.is_trusted(target, cj) is True


def test_trust_missing_file_is_created(tmp_path: Path):
    cj = tmp_path / "claude.json"  # does not exist
    target = tmp_path / "proj"
    target.mkdir()
    trust.trust_directory(target, cj)
    assert trust.is_trusted(target, cj) is True


_NOT_AN_OBJECT = [
    pytest.param(b'{"projects": {"/keep": {"hasTrustDialogAccepted": true}}, "oauth', id="trunc"),
    pytest.param(b'["not", "a", "dict"]', id="array-root"),
    pytest.param(b"\xff\xfe{}", id="non-utf8"),
]


@pytest.mark.parametrize("content", _NOT_AN_OBJECT)
def test_trust_directory_refuses_an_unparseable_file(tmp_path: Path, content: bytes):
    # #1600: Press Trust on a truncated ~/.claude.json used to replace it with one
    # `projects` entry, dropping every other grant and the account. Now it raises and the
    # file is byte-identical.
    cj = tmp_path / "claude.json"
    cj.write_bytes(content)
    target = tmp_path / "proj"
    target.mkdir()

    with pytest.raises(claude_json.ClaudeJsonUnparseable):
        trust.trust_directory(target, cj)

    assert cj.read_bytes() == content
    assert trust.is_trusted(target, cj) is False


def test_ensure_remote_control_enabled_sets_flags_and_preserves(tmp_path: Path):
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"projects": {"/p": {"hasTrustDialogAccepted": True}}, "misc": 1}))

    changed = trust.ensure_remote_control_enabled(cj)
    data = json.loads(cj.read_text())

    assert changed is True
    assert data["hasUsedRemoteControl"] is True
    assert data["remoteDialogSeen"] is True
    assert data["projects"]["/p"]["hasTrustDialogAccepted"] is True  # untouched
    assert data["misc"] == 1


def test_ensure_remote_control_enabled_idempotent(tmp_path: Path):
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"hasUsedRemoteControl": True, "remoteDialogSeen": True, "x": 9}))

    changed = trust.ensure_remote_control_enabled(cj)

    assert changed is False  # already acknowledged -> no rewrite
    assert json.loads(cj.read_text())["x"] == 9


def test_ensure_remote_control_enabled_missing_file_created(tmp_path: Path):
    cj = tmp_path / "claude.json"  # does not exist
    assert trust.ensure_remote_control_enabled(cj) is True
    data = json.loads(cj.read_text())
    assert data["hasUsedRemoteControl"] is True and data["remoteDialogSeen"] is True


@pytest.mark.parametrize("content", _NOT_AN_OBJECT)
def test_ensure_remote_control_enabled_refuses_an_unparseable_file(tmp_path: Path, content: bytes):
    # The spawn path reaches this writer too (auto_enable_remote_control defaults on).
    cj = tmp_path / "claude.json"
    cj.write_bytes(content)

    with pytest.raises(claude_json.ClaudeJsonUnparseable):
        trust.ensure_remote_control_enabled(cj)

    assert cj.read_bytes() == content


def test_trust_backup_failure_is_logged_not_silent(tmp_path: Path, caplog, monkeypatch):
    # A failed pre-modification .bak write must be surfaced (audit: no silent
    # drops), while the trust write still completes. Monkeypatch the write rather
    # than chmod — Windows ignores a dir's write bit, and that cell is merge-blocking.
    import pathlib

    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()
    real_write_text = pathlib.Path.write_text

    def boom(self, *args, **kwargs):
        if self.suffix == ".bak":
            raise OSError("simulated: backup write failed")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", boom)
    with caplog.at_level("WARNING", logger="clauster.claude_json"):
        trust.trust_directory(target, cj)
    assert trust.is_trusted(target, cj) is True  # trust write still succeeded
    assert not cj.with_suffix(cj.suffix + ".bak").exists()  # backup genuinely failed
    assert any("backup" in r.message for r in caplog.records)  # surfaced, not silent


@needs_fcntl
def test_locked_serializes_concurrent_writers(tmp_path: Path, monkeypatch):
    # The lost-update fix: the flock makes read-modify-write a single critical
    # section, so two clauster threads can never both be inside it at once (which
    # is how the second writer would clobber the first's change). We slow the
    # read and assert the in-flight count never exceeds 1.
    cj = tmp_path / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()

    counter_lock = threading.Lock()
    active = 0
    max_active = 0
    real_read = claude_json._read_claude_json

    def slow_read(path):
        nonlocal active, max_active
        with counter_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.05)  # widen the window an unlocked RMW would overlap in
            return real_read(path)
        finally:
            with counter_lock:
                active -= 1

    monkeypatch.setattr(claude_json, "_read_claude_json", slow_read)

    threads = [threading.Thread(target=trust.trust_directory, args=(target, cj)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert max_active == 1  # flock fully serialized the writers
    assert trust.is_trusted(target, cj) is True
    json.loads(cj.read_text(encoding="utf-8"))  # never left half-written


def test_trust_write_leaves_no_lock_sidecar_beside_the_target(tmp_path: Path):
    # #1171: the flock lives under `<state_dir>/locks/`, so the trust write drops no
    # `<file>.lock` next to the file it edits. Asserted with the lock dir configured
    # (the flock really is taken) so this can't pass merely because it degraded.
    atomicio.configure_lock_dir(tmp_path / "state" / "locks")
    home = tmp_path / "home"
    home.mkdir()
    cj = home / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)

    assert trust.is_trusted(target, cj) is True
    assert sorted(p.name for p in home.iterdir()) == ["claude.json", "claude.json.bak"]


def test_trust_write_lands_when_no_lock_dir_is_configured(tmp_path: Path):
    # Degraded (no lock dir → in-process lock only, warned once by atomicio) the write
    # still completes: the atomic replace is independent of the lock.
    cj = tmp_path / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)

    assert trust.is_trusted(target, cj) is True
    assert not cj.with_suffix(cj.suffix + ".lock").exists()


def test_unreadable_file_propagates_not_clobbered(tmp_path: Path, monkeypatch):
    # A present-but-unreadable ~/.claude.json (e.g. PermissionError) must NOT be
    # treated as empty and overwritten with only the touched keys — that would
    # silently drop every other Claude setting. The read error propagates instead.
    cj = tmp_path / "claude.json"
    original = json.dumps({"projects": {"/keep": {"hasTrustDialogAccepted": True}}, "misc": 7})
    cj.write_text(original, encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()

    import pathlib

    real_read_text = pathlib.Path.read_text

    def boom(self, *args, **kwargs):
        if self.name == "claude.json":
            raise PermissionError("simulated: cannot read claude.json")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", boom)

    with pytest.raises(PermissionError):
        trust.trust_directory(target, cj)

    monkeypatch.undo()
    assert cj.read_text(encoding="utf-8") == original  # untouched — nothing clobbered


def test_atomic_write_uses_unique_temp_not_fixed_name(tmp_path: Path):
    # The write must not leave (or depend on) a single shared `<file>.tmp`; a
    # per-write temp is what keeps concurrent unlocked writers from stomping each
    # other. After a successful write, no fixed-name temp lingers.
    cj = tmp_path / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)

    assert not cj.with_suffix(cj.suffix + ".tmp").exists()  # no fixed-name temp
    assert trust.is_trusted(target, cj) is True
    leftover = list(tmp_path.glob("claude.json.*.tmp"))
    assert leftover == []  # unique temp was consumed by os.replace, none left behind


@needs_posix
def test_concurrent_writers_without_lock_keep_valid_json(tmp_path: Path, monkeypatch):
    # With the lock degraded to a no-op (fcntl absent), the unique-temp write still
    # never leaves the file half-written: every concurrent writer replaces atomically.
    # POSIX-only: this relies on rename() being atomic under concurrency; Windows
    # os.replace raises WinError 5 on a racing replace (and has no advisory lock to
    # serialize writers), so the property simply doesn't hold there.
    monkeypatch.setattr(atomicio, "fcntl", None)
    cj = tmp_path / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    targets = [tmp_path / f"proj{i}" for i in range(6)]
    for t in targets:
        t.mkdir()

    threads = [threading.Thread(target=trust.trust_directory, args=(t, cj)) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    json.loads(cj.read_text(encoding="utf-8"))  # always valid JSON, never torn
    assert list(tmp_path.glob("claude.json.*.tmp")) == []  # no temp debris


@needs_posix
def test_atomic_write_preserves_existing_file_mode(tmp_path: Path):
    # mkstemp creates the temp 0600; the replace must NOT silently tighten an
    # existing ~/.claude.json — its mode is mirrored onto the temp first.
    cj = tmp_path / "claude.json"
    cj.write_text("{}", encoding="utf-8")
    cj.chmod(0o644)
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)

    assert stat.S_IMODE(cj.stat().st_mode) == 0o644  # preserved, not reset to 0600


@needs_posix
def test_atomic_write_new_file_is_owner_only(tmp_path: Path):
    # A brand-new ~/.claude.json (the file didn't exist) is created owner-only —
    # it can hold tokens, so 0600 is the safe default rather than the umask.
    cj = tmp_path / "claude.json"  # does not exist
    target = tmp_path / "proj"
    target.mkdir()

    trust.trust_directory(target, cj)

    assert stat.S_IMODE(cj.stat().st_mode) == 0o600


# --- TASK-618: the CLI's project key form (forward slashes on Windows) -------------------
#
# The claude CLI (2.1.337) keys `projects` with hJ(path), which on Windows replaces every
# `\` with `/`, and then looks the key up exactly. A `C:\proj` key is never read there.
# `claude_json._is_windows` is the seam that lets a POSIX host drive the Windows form.


@pytest.fixture
def windows_keys(monkeypatch):
    monkeypatch.setattr(claude_json, "_is_windows", lambda: True)


@pytest.fixture
def posix_keys(monkeypatch):
    monkeypatch.setattr(claude_json, "_is_windows", lambda: False)


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        (r"C:\proj", "C:/proj"),
        (r"C:\Users\me\work\proj", "C:/Users/me/work/proj"),
        ("C:\\", "C:/"),
        (r"\\server\share\proj", "//server/share/proj"),
    ],
)
def test_claude_project_key_uses_forward_slashes_on_windows(windows_keys, raw: str, key: str):
    assert claude_json.claude_project_key(PureWindowsPath(raw)) == key


def test_claude_project_key_is_byte_identical_off_windows(posix_keys):
    # POSIX keys are unchanged, even for a file name that holds a literal backslash: the
    # CLI's key function only rewrites on Windows.
    for raw in ("/srv/projects/alpha", "/srv/odd\\name", "/"):
        assert claude_json.claude_project_key(PurePosixPath(raw)) == raw


def _odd_dir(tmp_path: Path) -> Path:
    # On POSIX one directory whose name holds a literal backslash; on Windows two nested
    # directories. Either way `str(resolve())` holds a `\`, the legacy key shape.
    target = tmp_path / "odd\\proj"
    target.mkdir(parents=True)
    assert "\\" in str(target.resolve())
    return target


def test_trust_directory_writes_the_cli_key_form(tmp_path: Path, windows_keys):
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    key = str(target.resolve()).replace("\\", "/")

    trust.trust_directory(target, cj)

    projects = json.loads(cj.read_bytes())["projects"]
    assert list(projects) == [key]
    assert projects[key]["hasTrustDialogAccepted"] is True


def test_trust_directory_key_is_unchanged_off_windows(tmp_path: Path, posix_keys):
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)

    trust.trust_directory(target, cj)

    assert list(json.loads(cj.read_bytes())["projects"]) == [str(target.resolve())]


_PROJ = PureWindowsPath(r"C:\work\proj")
_YES = {"hasTrustDialogAccepted": True}


@pytest.mark.parametrize("is_git_repo", [True, False])
def test_migrate_copies_a_legacy_own_key_and_keeps_the_legacy_entry(windows_keys, is_git_repo):
    legacy = {"hasTrustDialogAccepted": True, "allowedTools": ["Bash"]}
    projects = {r"C:\work\proj": dict(legacy)}

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=is_git_repo) is True

    assert projects[r"C:\work\proj"] == legacy  # never deleted or edited
    assert projects["C:/work/proj"] == _YES


def test_migrate_copies_a_legacy_ancestor_key_for_a_non_repo(windows_keys):
    projects = {"C:\\work": dict(_YES)}

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=False) is True

    assert projects["C:/work"] == _YES
    assert "C:/work/proj" not in projects  # the grant is copied, not moved to the child


def test_migrate_copies_only_the_nearest_legacy_grant(windows_keys):
    # The gate relied on the nearest grant; turning on the wider one for the CLI too would
    # trust every folder under it.
    projects = {"C:\\": dict(_YES), "C:\\work": dict(_YES)}

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=False) is True

    assert projects["C:/work"] == _YES
    assert "C:/" not in projects


def test_migrate_copies_the_own_key_not_an_ancestor(windows_keys):
    projects = {"C:\\work": dict(_YES), r"C:\work\proj": dict(_YES)}

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=False) is True

    assert projects["C:/work/proj"] == _YES
    assert "C:/work" not in projects


def test_migrate_keys_the_copy_by_the_resolved_path_case(windows_keys):
    # A Windows path compares case-insensitively, so clauster's gate counts this key; the
    # copy uses the resolved path's spelling, the key trust_directory writes.
    projects = {r"c:\WORK\proj": dict(_YES)}

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=True) is True

    assert projects["C:/work/proj"] == _YES


def test_migrate_adds_the_flag_to_an_existing_cli_entry(windows_keys):
    projects = {
        r"C:\work\proj": dict(_YES),
        "C:/work/proj": {"allowedTools": [], "hasTrustDialogAccepted": False},
    }

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=True) is True

    assert projects["C:/work/proj"] == {"allowedTools": [], "hasTrustDialogAccepted": True}


@pytest.mark.parametrize(
    ("projects", "is_git_repo"),
    [
        pytest.param({r"C:\other": _YES}, False, id="unrelated"),
        pytest.param({r"C:\work\proj\sub": _YES}, False, id="child"),
        pytest.param({r"C:\work\proj": {"hasTrustDialogAccepted": False}}, True, id="declined"),
        pytest.param({r"C:\work\proj": {"hasTrustDialogAccepted": "yes"}}, True, id="not-true"),
        pytest.param({r"C:\work\proj": True}, True, id="non-dict"),
        pytest.param({"C:/work/proj": _YES}, True, id="already-cli"),
        pytest.param({r"C:\work\proj": _YES, "C:/work/proj": _YES}, True, id="both-present"),
        # A git repo is not trusted by a parent grant, so the gate never relied on it.
        pytest.param({"C:\\work": _YES}, True, id="repo-legacy-ancestor"),
        # The CLI already trusts the path under its own key: do not turn on the ancestor.
        pytest.param({"C:\\work": _YES, "C:/work/proj": _YES}, True, id="repo-cli-own"),
        pytest.param({"C:\\work": _YES, "C:/work/proj": _YES}, False, id="dir-cli-own"),
        # The CLI already sees an ancestor grant for a non-repo directory.
        pytest.param({r"C:\work\proj": _YES, "C:/work": _YES}, False, id="dir-cli-ancestor"),
    ],
)
def test_migrate_leaves_projects_unchanged(windows_keys, projects: dict, is_git_repo: bool):
    projects = json.loads(json.dumps(projects))  # a fresh copy per case
    before = json.dumps(projects, sort_keys=True)

    assert trust._migrate_legacy_grants(projects, _PROJ, is_git_repo=is_git_repo) is False

    assert json.dumps(projects, sort_keys=True) == before


class _NoReads:
    """A ``claude_json`` stand-in that fails the test if anything reads it."""

    def read_text(self, *args, **kwargs):
        raise AssertionError("migrate_legacy_trust read claude.json off Windows")


def test_migrate_legacy_trust_does_no_io_off_windows(tmp_path: Path, posix_keys):
    assert trust.migrate_legacy_trust(_odd_dir(tmp_path), _NoReads()) is False


def test_migrate_legacy_trust_writes_nothing_when_a_writer_got_there_first(
    tmp_path: Path, windows_keys, monkeypatch
):
    # Between the read-only pass and the locked read, another writer adds the CLI key.
    # The locked pass then finds nothing to copy: no write, no backup.
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    legacy = str(target.resolve())
    cj.write_bytes(json.dumps({"projects": {legacy: _YES}}).encode())
    raced = json.dumps({"projects": {legacy: _YES, legacy.replace("\\", "/"): _YES}}).encode()
    real_update = trust.update_claude_json

    def _racing_update(path, mutate):
        path.write_bytes(raced)
        return real_update(path, mutate)

    monkeypatch.setattr(trust, "update_claude_json", _racing_update)

    assert trust.migrate_legacy_trust(target, cj) is False

    assert cj.read_bytes() == raced
    assert not cj.with_suffix(cj.suffix + ".bak").exists()


def test_migrate_legacy_trust_writes_the_cli_key(tmp_path: Path, windows_keys):
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    legacy = str(target.resolve())
    cj.write_bytes(
        json.dumps({"projects": {legacy: {"hasTrustDialogAccepted": True}}, "misc": 1}).encode()
    )

    assert trust.migrate_legacy_trust(target, cj) is True
    assert trust.migrate_legacy_trust(target, cj) is False  # idempotent: no second write

    data = json.loads(cj.read_bytes())
    assert data["projects"][legacy] == {"hasTrustDialogAccepted": True}
    assert data["projects"][legacy.replace("\\", "/")] == {"hasTrustDialogAccepted": True}
    assert data["misc"] == 1


@pytest.mark.parametrize("content", [b"", b'{"misc": 1}', b'{"projects": []}'])
def test_migrate_legacy_trust_writes_nothing_without_a_grant(
    tmp_path: Path, windows_keys, content: bytes
):
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    if content:
        cj.write_bytes(content)

    assert trust.migrate_legacy_trust(target, cj) is False

    assert cj.exists() is bool(content)
    if content:
        assert cj.read_bytes() == content


@pytest.mark.parametrize("content", _NOT_AN_OBJECT)
def test_migrate_legacy_trust_leaves_an_unparseable_file_alone(
    tmp_path: Path, windows_keys, content: bytes
):
    # The gate reads such a file as trusting nothing, so there is no grant to copy and
    # the spawn never fails here.
    cj = tmp_path / "claude.json"
    cj.write_bytes(content)
    target = _odd_dir(tmp_path)

    assert trust.migrate_legacy_trust(target, cj) is False
    assert cj.read_bytes() == content


def _with_infinity(projects: dict) -> bytes:
    # Python's parser (the gate's) accepts Infinity; the strict writer refuses it.
    return json.dumps({"projects": projects, "n": float("inf")}).encode()


def test_migrate_legacy_trust_refuses_a_file_the_writer_cannot_keep(tmp_path: Path, windows_keys):
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    content = _with_infinity({str(target.resolve()): {"hasTrustDialogAccepted": True}})
    cj.write_bytes(content)

    with pytest.raises(claude_json.ClaudeJsonUnparseable):
        trust.migrate_legacy_trust(target, cj)
    assert cj.read_bytes() == content


def test_migrate_legacy_trust_needs_no_strict_read_without_a_grant(tmp_path: Path, windows_keys):
    # Nothing to copy: the strict reader never runs, so this file fails no spawn.
    cj = tmp_path / "claude.json"
    target = _odd_dir(tmp_path)
    key = str(target.resolve()).replace("\\", "/")
    content = _with_infinity({key: {"hasTrustDialogAccepted": True}})
    cj.write_bytes(content)

    assert trust.migrate_legacy_trust(target, cj) is False
    assert cj.read_bytes() == content


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows key form")
def test_trust_directory_on_windows_writes_a_forward_slash_key_into_the_isolated_home(
    tmp_path: Path,
):
    # No seam: the real platform check. The conftest fixture points HOME/USERPROFILE at a
    # throwaway dir, so this ~/.claude.json is never the developer's live one.
    real_home = Path(os.environ["CLAUSTER_TEST_REAL_HOME"])
    cj = Path.home() / ".claude.json"
    assert Path.home() != real_home
    assert real_home not in cj.parents
    target = tmp_path / "proj"
    target.mkdir()
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    legacy = str(legacy_dir.resolve())
    assert "\\" in legacy
    cj.write_bytes(json.dumps({"projects": {legacy: {"hasTrustDialogAccepted": True}}}).encode())

    trust.trust_directory(target, cj)
    assert trust.migrate_legacy_trust(legacy_dir, cj) is True

    projects = json.loads(cj.read_bytes())["projects"]
    assert projects[target.resolve().as_posix()] == {"hasTrustDialogAccepted": True}
    assert projects[legacy_dir.resolve().as_posix()] == {"hasTrustDialogAccepted": True}
    assert projects[legacy] == {"hasTrustDialogAccepted": True}  # kept
    assert str(target.resolve()) not in projects  # no new backslash key
    assert trust.is_trusted(target, cj) and trust.is_trusted(legacy_dir, cj)
