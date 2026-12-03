"""Skill members that are not plain readable files, kept modes, and the flow ``?`` spelling.

TASK-500: a member that a save names keeps the stored file's mode on POSIX (setuid and
setgid cleared), the stored-tree walk refuses a tree over :data:`MAX_STORED_ENTRIES`, a
regular file at ``skills/<name>`` is a 422, and ``SKILL.md`` is read without blocking on a
FIFO. TASK-531: reading a member that is a directory, a FIFO, a device or unreadable is a
named 422, never a 500 and never a blocked thread. TASK-530: a ``?`` inside a flow
collection, which YAML 1.1 and the YAML 1.2 that Claude Code reads split, is refused with
its own message, and a resent wholly masked header is refused with that real cause.
TASK-573: an anchor or alias name that the two versions end in different places is refused
the same way.
"""

from __future__ import annotations

import os
import re
import stat
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clauster import config_write as cw
from clauster import config_write_skills as sk
from clauster.app import create_app
from clauster.config import load_config
from conftest import FAKE_CLAUDE, needs_symlink

MASK = cw.REDACTION_SENTINEL
_VALID_MD = "---\ndescription: does a thing\n---\nInstructions here.\n"
_RUN_SH = b"#!/bin/sh\necho run\n"
_POSIX_MODES = pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
_NON_ROOT = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs POSIX mode bits and a non-root user"
)
_FIFO = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo (POSIX)")


def _store(tmp_path: Path) -> Path:
    """Store skill ``s`` by hand: SKILL.md and an executable script."""
    skill_dir = tmp_path / "skills" / "s"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / sk.SKILL_FILENAME).write_bytes(_VALID_MD.encode())
    (skill_dir / "scripts" / "run.sh").write_bytes(_RUN_SH)
    return skill_dir


def _save(tmp_path: Path, files: dict[str, str], **kwargs: object) -> None:
    kwargs.setdefault("expected_hash", cw.hash_bytes(_VALID_MD.encode()))
    kwargs.setdefault("confirm_scripts", sk.SCRIPT_CONFIRM_TOKEN)
    sk.write_skill(tmp_path, "s", files, **kwargs)  # type: ignore[arg-type]


def _no_orphans(skills_root: Path) -> None:
    assert [p.name for p in skills_root.iterdir() if p.name.startswith(".")] == []


def _returns_within(seconds: float, fifo: Path, call):
    """Run ``call()`` in a thread; fail (and unblock it) if it does not return in time.

    A read that opens the FIFO would block until a writer opens it, so on a timeout this
    opens the FIFO for writing once, which lets the blocked open return and the test end.
    """
    box: dict[str, object] = {}

    def _run() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # handed back to the test thread below
            box["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(seconds)
        pytest.fail(f"the call blocked on the FIFO {fifo.name}")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box.get("value")


# --- TASK-500: a named member keeps the stored mode ------------------------------------


@_POSIX_MODES
@pytest.mark.parametrize(
    ("stored", "kept"),
    [(0o755, 0o755), (0o700, 0o700), (0o640, 0o640), (0o4755, 0o755), (0o2750, 0o750)],
)
def test_a_saved_member_keeps_its_stored_mode_without_set_id_bits(
    tmp_path: Path, stored: int, kept: int
) -> None:
    skill_dir = _store(tmp_path)
    run_sh = skill_dir / "scripts" / "run.sh"
    run_sh.chmod(stored)
    _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD, "scripts/run.sh": "echo new\n"})
    assert run_sh.read_bytes() == b"echo new\n"
    assert run_sh.stat().st_mode & 0o7777 == kept


@_POSIX_MODES
def test_a_saved_member_under_another_key_spelling_keeps_its_mode(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / "scripts" / "run.sh").chmod(0o750)
    _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD, "scripts//run.sh": "echo new\n"})
    assert (skill_dir / "scripts" / "run.sh").stat().st_mode & 0o7777 == 0o750


@_POSIX_MODES
def test_a_new_member_gets_the_default_mode(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / "scripts" / "run.sh").chmod(0o700)
    probe = tmp_path / "probe"
    probe.touch()  # the default a new file gets here: 0o666 less the umask
    _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD, "scripts/new.sh": "echo new\n"})
    assert (skill_dir / "scripts" / "new.sh").stat().st_mode & 0o7777 == (
        probe.stat().st_mode & 0o7777
    )
    assert (skill_dir / "scripts" / "run.sh").stat().st_mode & 0o7777 == 0o700  # kept


@_POSIX_MODES
def test_skill_md_keeps_its_stored_mode_on_a_save(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / sk.SKILL_FILENAME).chmod(0o600)
    _save(tmp_path, {sk.SKILL_FILENAME: "---\ndescription: new\n---\nNew.\n"})
    assert (skill_dir / sk.SKILL_FILENAME).stat().st_mode & 0o7777 == 0o600


# --- TASK-500: the walk refuses a tree over the entry cap -------------------------------


def test_the_walk_refuses_a_tree_over_the_entry_cap(tmp_path: Path, monkeypatch) -> None:
    skill_dir = _store(tmp_path)  # SKILL.md, scripts, scripts/run.sh: three entries
    (skill_dir / "refs").mkdir()
    (skill_dir / "refs" / "a.md").write_bytes(b"")  # five entries, no bytes
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 4)
    with pytest.raises(cw.InvalidCandidateError, match="holds more than 4 stored files"):
        _save(tmp_path, {sk.SKILL_FILENAME: "---\ndescription: new\n---\n"})
    assert (skill_dir / sk.SKILL_FILENAME).read_bytes() == _VALID_MD.encode()
    assert (skill_dir / "refs" / "a.md").exists()
    _no_orphans(tmp_path / "skills")
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 5)  # exactly at the cap saves
    _save(tmp_path, {sk.SKILL_FILENAME: "---\ndescription: new\n---\n"})
    assert (skill_dir / "refs" / "a.md").exists()


def test_the_walk_stops_listing_a_huge_directory_at_the_cap(tmp_path: Path, monkeypatch) -> None:
    skill_dir = _store(tmp_path)
    for index in range(40):
        (skill_dir / f"f{index}").write_bytes(b"")
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 3)
    real = sk._list_stored_dir
    lengths: list[int] = []

    def _recording(path, expected, member, **kwargs):
        out = real(path, expected, member, **kwargs)
        lengths.append(len(out))
        return out

    monkeypatch.setattr(sk, "_list_stored_dir", _recording)
    with pytest.raises(cw.InvalidCandidateError, match="holds more than 3"):
        _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD})
    assert lengths == [4]  # the listing stopped one past the cap, not at 42 entries


# --- TASK-500 and TASK-531: entries that are not a plain readable file ------------------


def test_a_regular_file_at_the_skill_name_is_refused_on_save_and_read(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "s").write_bytes(b"not a skill\n")
    for expected_hash in (None, cw.hash_bytes(b"")):
        with pytest.raises(cw.InvalidCandidateError, match="'s' is not a directory"):
            sk.write_skill(
                tmp_path, "s", {sk.SKILL_FILENAME: _VALID_MD}, expected_hash=expected_hash
            )
    with pytest.raises(cw.InvalidCandidateError, match="'s' is not a directory"):
        sk._skill_md_hash(tmp_path / "skills", "s")
    with pytest.raises(cw.InvalidCandidateError, match="'s' is not a directory"):
        sk.read_skill_file(tmp_path, "s")
    assert (tmp_path / "skills" / "s").read_bytes() == b"not a skill\n"
    _no_orphans(tmp_path / "skills")


def test_a_skill_md_that_is_a_directory_is_refused_on_save_and_read(tmp_path: Path) -> None:
    (tmp_path / "skills" / "s" / sk.SKILL_FILENAME).mkdir(parents=True)
    with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' is a directory"):
        sk.write_skill(tmp_path, "s", {sk.SKILL_FILENAME: _VALID_MD}, expected_hash=None)
    with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' is a directory"):
        sk.read_skill_file(tmp_path, "s")
    assert (tmp_path / "skills" / "s" / sk.SKILL_FILENAME).is_dir()


@_FIFO
def test_a_fifo_at_skill_md_never_blocks_a_save(tmp_path: Path) -> None:
    fifo = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' is a symlink or not a regular"):
        _returns_within(
            5,
            fifo,
            lambda: sk.write_skill(
                tmp_path, "s", {sk.SKILL_FILENAME: _VALID_MD}, expected_hash=None
            ),
        )
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)
    _no_orphans(tmp_path / "skills")


@_FIFO
def test_a_fifo_at_skill_md_never_blocks_the_check_inside_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    # SKILL.md becomes a FIFO between the check outside the lock and the re-check inside.
    skill_dir = _store(tmp_path)
    real_replace_tree = sk.fw.replace_tree

    def _racing_replace_tree(root, relative, build):
        (skill_dir / sk.SKILL_FILENAME).unlink()
        os.mkfifo(skill_dir / sk.SKILL_FILENAME)
        return real_replace_tree(root, relative, build)

    monkeypatch.setattr(sk.fw, "replace_tree", _racing_replace_tree)
    with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' is a symlink or not a regular"):
        _returns_within(
            5,
            skill_dir / sk.SKILL_FILENAME,
            lambda: _save(tmp_path, {sk.SKILL_FILENAME: "---\ndescription: new\n---\n"}),
        )
    assert (skill_dir / "scripts" / "run.sh").read_bytes() == _RUN_SH
    _no_orphans(tmp_path / "skills")


@_FIFO
def test_the_skill_list_never_blocks_on_a_skill_md_swapped_for_a_fifo(
    tmp_path: Path, monkeypatch
) -> None:
    # SKILL.md becomes a FIFO between the listing's is_file() check and its read.
    fifo = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: self == fifo or real_is_file(self))
    listed = _returns_within(5, fifo, lambda: sk.list_skills(tmp_path))
    assert "is a symlink or not a regular file" in listed[0]["frontmatter_error"]


@needs_symlink
def test_a_symlinked_skill_md_is_refused_before_the_save_reads_it(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / "real.md").write_bytes(_VALID_MD.encode())
    (skill_dir / sk.SKILL_FILENAME).unlink()
    (skill_dir / sk.SKILL_FILENAME).symlink_to("real.md")
    with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' is a symlink or not a regular"):
        _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD})
    assert (skill_dir / sk.SKILL_FILENAME).is_symlink()


@_NON_ROOT
def test_an_unreadable_skill_md_is_a_named_refusal_on_save_and_read(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / sk.SKILL_FILENAME).chmod(0o000)
    try:
        with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' could not be read"):
            _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD})
        with pytest.raises(cw.InvalidCandidateError, match="'SKILL.md' could not be read"):
            sk.read_skill_file(tmp_path, "s")
    finally:
        (skill_dir / sk.SKILL_FILENAME).chmod(0o644)


@pytest.mark.parametrize("relative", ["scripts", "scripts/"])
def test_reading_a_directory_member_is_a_named_refusal(tmp_path: Path, relative: str) -> None:
    _store(tmp_path)
    with pytest.raises(cw.InvalidCandidateError, match="'scripts/?' is a directory in the skill"):
        sk.read_skill_file_for_edit(tmp_path, "s", relative)


@_FIFO
def test_reading_a_fifo_member_never_opens_it(tmp_path: Path) -> None:
    skill_dir = _store(tmp_path)
    fifo = skill_dir / "scripts" / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(cw.InvalidCandidateError, match="'scripts/pipe' is a symlink or not a"):
        _returns_within(
            5, fifo, lambda: sk.read_skill_file_for_edit(tmp_path, "s", "scripts/pipe")
        )


def test_reading_a_device_member_is_a_named_refusal(tmp_path: Path, monkeypatch) -> None:
    # A device node needs root to make, so the lstat answers as it would for one.
    skill_dir = _store(tmp_path)
    device = (skill_dir / "scripts" / "run.sh").resolve()
    real_lstat = sk.os.lstat

    def _lstat(path, *args, **kwargs):
        got = real_lstat(path, *args, **kwargs)
        if Path(path) == device:
            fields = list(got)[:10]
            fields[0] = stat.S_IFCHR | 0o600
            return os.stat_result(fields)
        return got

    opened: list[object] = []
    real_open = sk.os.open
    monkeypatch.setattr(sk.os, "lstat", _lstat)
    monkeypatch.setattr(sk.os, "open", lambda *a, **k: opened.append(a[0]) or real_open(*a, **k))
    with pytest.raises(cw.InvalidCandidateError, match="'scripts/run.sh' is a symlink or not a"):
        sk.read_skill_file_for_edit(tmp_path, "s", "scripts/run.sh")
    assert opened == []  # refused on the lstat, before any open


@_NON_ROOT
@pytest.mark.parametrize("unreadable", ["scripts/run.sh", "scripts"])
def test_reading_an_unreadable_member_is_a_named_refusal(tmp_path: Path, unreadable: str) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / unreadable).chmod(0o000)
    try:
        with pytest.raises(cw.InvalidCandidateError, match="could not be read"):
            sk.read_skill_file_for_edit(tmp_path, "s", "scripts/run.sh")
    finally:
        (skill_dir / unreadable).chmod(0o755)


def test_reading_a_member_swapped_after_the_lstat_is_refused(tmp_path: Path, monkeypatch) -> None:
    skill_dir = _store(tmp_path)
    (skill_dir / "other.sh").write_bytes(b"other\n")
    other = os.stat(skill_dir / "other.sh")
    real_fstat = sk.os.fstat
    monkeypatch.setattr(sk.os, "fstat", lambda fd: other if fd >= 0 else real_fstat(fd))
    with pytest.raises(cw.InvalidCandidateError, match="'scripts/run.sh' changed while it was"):
        sk.read_skill_file_for_edit(tmp_path, "s", "scripts/run.sh")


def test_reading_a_member_under_a_file_reads_as_absent(tmp_path: Path) -> None:
    _store(tmp_path)
    content, _hash, exists, _note = sk.read_skill_file_for_edit(tmp_path, "s", "scripts/run.sh/x")
    assert (content, exists) == ("", False)


_ROUTE_CFG = "config_write:\n  enabled: true\n"


def _route_client(write_config, tmp_path: Path) -> TestClient:
    cfg = write_config(f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {tmp_path}/.s\n{_ROUTE_CFG}")
    return TestClient(create_app(load_config(cfg)))


def test_the_routes_answer_422_for_a_directory_member_and_a_file_skill(
    write_config, tmp_path, projects_root
) -> None:
    skills = projects_root / "alpha" / ".claude" / "skills"
    _store(projects_root / "alpha" / ".claude")
    (skills / "flat").write_bytes(b"x\n")
    with _route_client(write_config, tmp_path) as c:
        directory = c.get(
            "/api/config-write/skills/file",
            params={"project": "alpha", "name": "s", "relative": "scripts"},
        )
        flat_read = c.get(
            "/api/config-write/skills/file", params={"project": "alpha", "name": "flat"}
        )
        flat_write = c.put(
            "/api/config-write/skills",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "name": "flat",
                "files": {sk.SKILL_FILENAME: _VALID_MD},
            },
        )
    assert directory.status_code == 422, directory.text
    assert "is a directory in the skill" in directory.json()["detail"]
    assert flat_read.status_code == 422, flat_read.text
    assert flat_write.status_code == 422, flat_write.text
    assert "is not a directory" in flat_write.json()["detail"]


# --- TASK-530: a `?` in a flow collection -----------------------------------------------

_URL_FLOW = "---\ndescription: d\nmcpServers: {srv: {url: https://h.example/p?k=qv-q-one}}\n---\n"


@pytest.mark.parametrize(
    "header",
    [
        "mcpServers: {srv: {url: https://h.example/p?k=v}}",  # PyYAML: not valid YAML
        "mcpServers: {srv: {type: http, url: https://h.example/p?k=v, x: y}}",
        "mcpServers: {srv: {args: [a, ?b]}}",  # loads in both, as a key and as text
        "x: {?a: b}",
        "x: [a ? b]",
        "x: [a,\n  ?b]",
    ],
)
def test_a_question_mark_the_two_yaml_versions_split_is_refused(header: str) -> None:
    with pytest.raises(cw.InvalidCandidateError, match=r"has a '\?' at line \d+, column \d+"):
        sk.validate_skill_md_content(f"---\ndescription: d\n{header}\n---\nBody.\n")


def test_the_refusal_names_the_line_and_column_in_the_file() -> None:
    with pytest.raises(cw.InvalidCandidateError, match="at line 3, column 44 inside a '{...}'"):
        sk.validate_skill_md_content(_URL_FLOW)


@pytest.mark.parametrize(
    "header",
    [
        'mcpServers: {srv: {url: "https://h.example/p?k=v"}}',  # quoted, as the message asks
        "mcpServers:\n  srv:\n    url: https://h.example/p?k=v",  # block style
        "x: [? a, ? b]",  # an explicit key both read alike
        "x: {? a : b}",
        "x: [a, ?]",
        "argument-hint: what? why?",  # a plain value outside any flow collection
    ],
)
def test_a_question_mark_both_versions_read_alike_is_accepted(header: str) -> None:
    sk.validate_skill_md_content(f"---\ndescription: d\n{header}\n---\nBody.\n")


def test_the_subagent_surface_shares_the_refusal() -> None:
    with pytest.raises(
        cw.InvalidCandidateError, match=r"frontmatter has a '\?' at line 3, column 6"
    ):
        cw.load_frontmatter_yaml("name: a\nx: [a?b]", what="frontmatter", line_offset=1)


def test_a_flow_question_mark_header_is_masked_whole(tmp_path: Path) -> None:
    # PyYAML reads `?qv-env-one` as a mapping key, which the masked-value walk does not
    # mask, while Claude Code reads it as an `env` value, which the MCP tab masks.
    stored = "---\ndescription: d\nmcpServers: {srv: {env: {K: [?qv-env-one]}}}\n---\nRun it.\n"
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True)
    path.write_bytes(stored.encode())
    content, _hash, _exists = sk.read_skill_file(tmp_path, "s")
    assert "qv-env-one" not in content
    assert content == f"---\n{MASK}\n{MASK}\n---\nRun it.\n"


def test_a_resent_wholly_masked_header_is_refused_with_its_real_cause(tmp_path: Path) -> None:
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True)
    stored = _URL_FLOW + "Run it.\n"
    path.write_bytes(stored.encode())
    content, file_hash, _exists, _note = sk.read_skill_file_for_edit(tmp_path, "s")
    assert content == f"---\n{MASK}\n{MASK}\n---\nRun it.\n"  # masked whole
    listed = sk.list_skills(tmp_path)[0]["frontmatter_error"]
    with pytest.raises(cw.InvalidCandidateError) as caught:
        sk.write_skill(
            tmp_path, "s", {sk.SKILL_FILENAME: content + "More.\n"}, expected_hash=file_hash
        )
    message = str(caught.value)
    assert "'hooks' or 'mcpServers' changed" not in message
    assert "the stored file itself does not pass the checks" in message
    assert "has a '?' at line 3, column 44" in message
    assert listed in message  # the cause the skill list already shows, nothing more
    assert "qv-q-one" not in message
    assert path.read_bytes() == stored.encode()


def test_an_edited_masked_header_is_still_blamed_on_the_sent_text(tmp_path: Path) -> None:
    # The operator's own broken line is the cause when the stored header passes.
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True)
    stored = "---\ndescription: d\napi_token: qv-t-one\n---\nRun it.\n"
    path.write_bytes(stored.encode())
    content, file_hash, _exists, _note = sk.read_skill_file_for_edit(tmp_path, "s")
    assert f"api_token: {MASK}\n" in content
    broken = content.replace("description: d\n", 'description: "d\n')
    with pytest.raises(cw.InvalidCandidateError) as caught:
        sk.write_skill(tmp_path, "s", {sk.SKILL_FILENAME: broken}, expected_hash=file_hash)
    assert "stored file itself" not in str(caught.value)
    assert path.read_bytes() == stored.encode()


@_NON_ROOT
def test_an_unsearchable_skills_root_is_a_named_refusal(tmp_path: Path) -> None:
    _store(tmp_path)
    (tmp_path / "skills").chmod(0o000)
    try:
        with pytest.raises(cw.InvalidCandidateError, match="skill 's' could not be read"):
            sk.read_skill_file(tmp_path, "s")
    finally:
        (tmp_path / "skills").chmod(0o755)


def test_the_skill_list_reports_a_skill_md_gone_since_its_check(
    tmp_path: Path, monkeypatch
) -> None:
    skill_md = _store(tmp_path) / sk.SKILL_FILENAME
    real_lstat = sk.os.lstat

    def _gone(path, *args, **kwargs):
        if Path(path) == skill_md:
            raise FileNotFoundError(2, "No such file or directory")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(sk.os, "lstat", _gone)
    listed = sk.list_skills(tmp_path)
    assert (
        listed[0]["frontmatter_error"] == "SKILL.md could not be read: No such file or directory"
    )


# --- review follow-ups ----------------------------------------------------------------


def test_matching_a_key_never_lists_a_huge_directory_in_full(tmp_path: Path, monkeypatch) -> None:
    # The key matcher runs before the walk; its listings stop one past the cap as well.
    skill_dir = _store(tmp_path)
    for index in range(40):
        (skill_dir / f"f{index}").write_bytes(b"")
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 3)
    real_scandir = sk.os.scandir
    seen: list[int] = []

    class _Counting:
        def __init__(self, path):
            self._inner = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()

        def __iter__(self):
            for count, entry in enumerate(self._inner, start=1):
                seen.append(count)
                yield entry

    monkeypatch.setattr(sk.os, "scandir", _Counting)
    replaced = sk._replaced_by(skill_dir, {"f0": ""})
    assert max(seen) == 4  # one past the cap, never all 42 entries
    assert replaced(Path("f0"))  # the key's own spelling still names its stored file
    monkeypatch.setattr(sk.os, "scandir", real_scandir)
    with pytest.raises(cw.InvalidCandidateError, match="holds more than 3"):
        _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD, "f0": ""})  # the walk refuses


def test_the_matcher_lists_a_directory_of_exactly_the_cap(tmp_path: Path, monkeypatch) -> None:
    directory = tmp_path / "d"
    directory.mkdir()
    for index in range(3):
        (directory / f"f{index}").write_bytes(b"")
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 3)
    assert sorted(sk._bounded_names(directory) or []) == ["f0", "f1", "f2"]
    (directory / "f3").write_bytes(b"")
    assert sk._bounded_names(directory) is None


@needs_symlink
def test_a_huge_directory_behind_a_stored_symlink_is_refused_as_the_symlink(
    tmp_path: Path, monkeypatch
) -> None:
    # The matcher follows a symlink in a parent part of a key; the walk names the true cause.
    skill_dir = _store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    for index in range(10):
        (outside / f"f{index}").write_bytes(b"")
    (skill_dir / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(sk, "MAX_STORED_ENTRIES", 5)
    with pytest.raises(cw.InvalidCandidateError, match="'link' is a symlink or not a regular"):
        _save(tmp_path, {sk.SKILL_FILENAME: _VALID_MD, "link/new.md": "x"})
    assert sorted(p.name for p in outside.iterdir()) == [f"f{i}" for i in range(10)]


@_FIFO
def test_a_fifo_swapped_in_after_the_lstat_never_blocks_the_open(
    tmp_path: Path, monkeypatch
) -> None:
    # The lstat saw a regular file; a FIFO is there by the open. O_NONBLOCK is then the only
    # guard: the open returns at once and the fstat check refuses the entry.
    skill_dir = _store(tmp_path)
    fifo = skill_dir / "scripts" / "pipe"
    os.mkfifo(fifo)
    regular = os.lstat(skill_dir / "scripts" / "run.sh")
    real_lstat = sk.os.lstat
    monkeypatch.setattr(
        sk.os,
        "lstat",
        lambda path, *a, **k: regular if Path(path) == fifo else real_lstat(path, *a, **k),
    )
    with pytest.raises(cw.InvalidCandidateError, match="'scripts/pipe' changed while it was"):
        _returns_within(
            5, fifo, lambda: sk.read_skill_file_for_edit(tmp_path, "s", "scripts/pipe")
        )


@_POSIX_MODES
def test_a_replaced_member_clears_group_bits_it_cannot_keep_for_the_stored_group(
    tmp_path: Path, monkeypatch
) -> None:
    stored_file = tmp_path / "stored"
    stored_file.write_bytes(b"old\n")
    target = tmp_path / "target"
    target.write_bytes(b"new\n")
    info = os.lstat(stored_file)
    fields = list(info)[:10]
    fields[0] = stat.S_IFREG | 0o1775  # with the sticky bit, which a file never keeps
    fields[5] = info.st_gid + 1  # st_gid: a group the save cannot give the new file
    stored = os.stat_result(fields)

    def _refuse(*_a, **_k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(sk.os, "chown", _refuse)
    sk._keep_replaced_mode(target, stored_file, {(info.st_dev, info.st_ino): stored})
    assert target.stat().st_mode & 0o7777 == 0o705


def test_the_stored_cause_is_redacted_like_the_skill_list(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True)
    path.write_bytes(b"---\ndescription: d\napi_token: qv-t-one\n---\nRun it.\n")
    content, file_hash, _exists, _note = sk.read_skill_file_for_edit(tmp_path, "s")

    def _fails(_text):
        raise cw.InvalidCandidateError("SKILL.md frontmatter is bad:\napi_token: qv-leak-value")

    monkeypatch.setattr(sk, "_check_skill_md", _fails)
    listed = sk.list_skills(tmp_path)[0]["frontmatter_error"]
    with pytest.raises(cw.InvalidCandidateError) as caught:
        sk.write_skill(tmp_path, "s", {sk.SKILL_FILENAME: content}, expected_hash=file_hash)
    assert "the stored file itself does not pass the checks" in str(caught.value)
    assert listed in str(caught.value)
    assert "qv-leak-value" not in str(caught.value)


# --- TASK-573: an anchor or alias name that YAML 1.1 and YAML 1.2 end in different places ---


@pytest.mark.parametrize(
    ("header", "char"),
    [
        # Each checked against eemeli/yaml: YAML 1.2 keeps the character in the name, so the
        # first reads `hello` there and `://x/a hello` in PyYAML.
        ("argument-hint: &https://x/a hello", ":"),
        ("argument-hint: &a:b hello", ":"),
        ("argument-hint: &a?b hello", "?"),
        # PyYAML refuses these, and YAML 1.2 reads them as written, so no retry text either.
        ("argument-hint: &a%b hello", "%"),
        ("argument-hint: &a@b hello", "@"),
        ("argument-hint: &a`b hello", "`"),
        # An alias: `{*x: 2}` has the key 1 to PyYAML and the unknown alias `x:` to YAML 1.2.
        ("x: &x 1\ny: {*x: 2}", ":"),
        ("x: &x 1\ny: [*x:z]", ":"),
        ("x: &x 1\n*x: 2", ":"),
    ],
)
def test_an_anchor_name_the_two_yaml_versions_split_is_refused(header: str, char: str) -> None:
    with pytest.raises(cw.InvalidCandidateError) as caught:
        sk.validate_skill_md_content(f"---\ndescription: d\n{header}\n---\nBody.\n")
    message = str(caught.value)
    assert f"anchor ('&name') or an alias ('*name') whose name is followed by '{char}'" in message
    assert "Put a space after the name" in message


def test_the_anchor_refusal_names_the_line_and_column_in_the_file() -> None:
    with pytest.raises(cw.InvalidCandidateError, match="followed by ':' at line 3, column 20"):
        cw.load_frontmatter_yaml(
            "name: a\ndescription: &https://x/a hello", what="frontmatter", line_offset=1
        )


@pytest.mark.parametrize(
    "header",
    [
        "x: &a hello\ny: *a",
        "x: &a-b_1 [1]\ny: [*a-b_1, *a-b_1]\nz: {k: *a-b_1}",
        "x: &a {k: 1}\ny:\n  <<: *a",
        "x: &a 1\ny: {*a : 2}",  # a space before the `:` of an alias key
        "x: 'a&b:c'",  # not an anchor: quoted text
        "x: a&b:c",  # not an anchor: inside a plain value
    ],
)
def test_an_anchor_name_both_versions_end_alike_is_accepted(header: str) -> None:
    sk.validate_skill_md_content(f"---\ndescription: d\n{header}\n---\nBody.\n")


def test_the_anchor_check_ends_at_an_earlier_scanner_error() -> None:
    # The parse reports that error itself, as for the flow `?` check.
    assert cw._version_split("x: 'open\ny: &a:b c\n") is None
    assert cw._version_split("y: &a:b c\n") == (True, 0, 5, ":")


@pytest.mark.parametrize(
    ("header", "found"),
    [
        # An earlier error sends the header to the CLI's re-quoting retry, which quotes only
        # top-level values: the nested split reaches YAML 1.2 in the retry text (eemeli/yaml
        # reads `c` for the first one), so the retry text is checked too.
        ("hint: run: now\nm:\n  k: &a:b c", "followed by ':' at line 5, column 8"),
        ("hint: run: now\nm:\n  k: &x 1\n  j: {*x: 2}", "followed by ':' at line 6, column 9"),
        ("hint: run: now\nm:\n  k: [a, ?b]", "has a '?' at line 5, column 10"),
    ],
)
def test_a_split_in_the_retry_text_is_refused(header: str, found: str) -> None:
    with pytest.raises(cw.InvalidCandidateError, match=re.escape(found)):
        sk.validate_skill_md_content(f"---\ndescription: d\n{header}\n---\nBody.\n")


def test_a_split_anchor_header_is_masked_whole(tmp_path: Path) -> None:
    # PyYAML reads the url as `://u:...` and the CLI as the text after the anchor, so the
    # node positions cannot place the url mask: every line is masked, as for a flow `?`.
    stored = (
        "---\ndescription: d\nmcpServers:\n  srv:\n    type: http\n"
        "    url: &https://u:qv-anchor@h.example/x?t=qv-q-two hello\n---\nRun it.\n"
    )
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True)
    path.write_bytes(stored.encode())
    content, _hash, _exists = sk.read_skill_file(tmp_path, "s")
    assert content == "---\n" + f"{MASK}\n" * 5 + "---\nRun it.\n"
    listed = sk.list_skills(tmp_path)[0]["frontmatter_error"]
    assert "followed by ':' at line 6, column 16" in listed
    assert "qv-anchor" not in listed
