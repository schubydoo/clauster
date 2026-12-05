"""Ops CLIs (spec §"v0.2"): doctor / backup / restore / migrate / install-service."""

from __future__ import annotations

import http.server
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

from _growth import count_ops
from clauster import deps
from clauster import ops as ops_mod
from clauster.config import load_config
from clauster.ops import (
    FAIL,
    OK,
    WARN,
    Check,
    _check_auth,
    _check_claude_login,
    _check_extras,
    _check_node_toolchain,
    _check_port,
    _check_repo_freshness,
    _check_running_server,
    _check_state_dir_writable,
    _check_systemd_killmode,
    _safe_extract_tar,
    _server_cert_file,
    _version_ge,
    make_backup,
    migrate_state,
    project_preflight_checks,
    render_service_unit,
    restore_backup,
    run_doctor,
)
from clauster.tls_provision import generate_self_signed
from conftest import needs_symlink

# .cmd on Windows so the version probe resolves on Python 3.11 too (3.12+ would
# find the sibling claude.cmd via PATHEXT, but 3.11 won't — be explicit).
_WIN_STUB_SUFFIX = ".cmd" if sys.platform == "win32" else ""
FAKE_CLAUDE = (
    Path(__file__).resolve().parent / "fixtures" / "fake_claude" / f"claude{_WIN_STUB_SUFFIX}"
)


# ----- _version_ge ------------------------------------------------------


@pytest.mark.parametrize(
    "have,want,expected",
    [
        ("2.1.156", "2.1.145", True),
        ("2.1.145", "2.1.145", True),
        ("2.1.144", "2.1.145", False),
        ("2.2.0", "2.1.999", True),
        ("2.1", "2.1.0", True),  # missing patch treated as 0
        ("10.0.0", "9.9.9", True),  # numeric, not lexical
        ("v1.12.0", "v1.12.0", True),  # claustrum's v-prefixed tags
        ("v1.12.0", "1.11.9", True),
        ("v1.11.9", "v1.12.0", False),
        # Pre-release and build metadata follow semver precedence (#1304).
        ("1.9.0-rc.1", "1.9.0", False),  # a pre-release is below its release
        ("1.9.0-rc2", "1.9.1", False),  # was (1, 9, 2): digits scavenged from "0-rc2"
        ("1.9.0", "1.9.0-rc.1", True),
        ("1.9.0-rc.2", "1.9.0-rc.1", True),
        ("1.9.0-rc.1", "1.9.0-rc.2", False),
        ("1.9.0-rc.10", "1.9.0-rc.9", True),  # numeric identifiers compare as numbers
        ("1.9.0-alpha", "1.9.0-1", True),  # alphanumeric sorts above numeric
        ("1.9.0-rc", "1.9.0-rc.1", False),  # the shorter identifier list sorts first
        ("1.9.0+build.5", "1.9.0", True),  # build metadata carries no precedence
        ("v1.9.0-3-gf0b3a9c", "v1.9.0", False),  # `git describe`: never over-reports
        ("v1.9.0-3-gf0b3a9c", "v1.8.0", True),
        # A one-segment FLOOR is operator config and means MAJOR.0.0.
        ("2.0.0", "2", True),
        ("1.9.9", "2", False),
        ("2.0.0-rc.1", "2", False),
        ("v1.12.0", "v1", True),
    ],
)
def test_version_ge(have, want, expected):
    assert _version_ge(have, want) is expected


@pytest.mark.parametrize(
    "token",
    [
        "f0b3a9c00742d1e5a7b86c2f9e3d4a1b0c5e6f78",  # full 40-hex commit SHA
        "f0b3a9c",  # short SHA
        "claustrum-dev",
        "unknown",
        "",
        "v",
        "2.1.",
        "2..1",
        "2.1.²",  # a Unicode digit: `str.isdigit` is True, but `int()` raised
        "2.1.１５６",  # full-width digits
        " 2.1.156",
    ],
)
def test_version_ge_never_passes_a_token_that_is_not_a_version(token):
    # #1304: the old parser kept each segment's digits, so a bare SHA became one enormous
    # integer that cleared any floor. Unparseable on either side is "cannot confirm".
    assert _version_ge(token, "0.0.1") is False
    assert _version_ge("999.0.0", token) is False
    assert ops_mod._parse_version(token, floor=False) is None
    assert ops_mod._parse_version(token, floor=True) is None


@pytest.mark.parametrize(
    "token",
    [
        "1234567",  # all-digit short SHA: a valid int, but not a reported version
        "20260828023803",  # a bare timestamp is the same shape
        "2",
        "v2",
    ],
)
def test_version_ge_rejects_a_one_segment_reported_version(token):
    # A `--version` can print an all-digit short SHA, so a reported version needs at least
    # MAJOR.MINOR. The same token is a legal FLOOR: an operator wrote it in clauster.yml.
    assert _version_ge(token, "0.0.1") is False
    assert ops_mod._parse_version(token, floor=False) is None
    assert ops_mod._parse_version(token, floor=True) is not None


# ----- doctor -----------------------------------------------------------


def _cfg_file(write_config, tmp_path, claude_extra: str = "") -> str:
    # Isolate state_dir under tmp (dot-prefixed so discovery never sees it as a project).
    extra = f"claude:\n  binary: {FAKE_CLAUDE}\n{claude_extra}state_dir: {tmp_path}/.cstate\n"
    return str(write_config(extra))


def test_doctor_all_ok(write_config, tmp_path):
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path))
    assert ok is True
    by = {c.name: c for c in checks}
    assert by["claude"].status == OK and "2.1.156" in by["claude"].detail
    assert by["config"].status == OK


def test_doctor_workspace_trust_reports_per_repo_coverage(write_config, tmp_path, monkeypatch):
    # #1224: the workspace-trust check reports how many DISCOVERED PROJECTS are trusted
    # (per-repo), not the now-meaningless projects_root state. Two of three trusted -> WARN.
    from clauster.models import Project, TrustState

    projs = [
        Project(name="a", path=Path("/p/a"), trust_state=TrustState.TRUSTED),
        Project(name="b", path=Path("/p/b"), trust_state=TrustState.TRUSTED),
        Project(name="c", path=Path("/p/c"), trust_state=TrustState.UNTRUSTED),
    ]
    monkeypatch.setattr(ops_mod, "discover_projects", lambda *a, **k: projs)
    wt = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}["workspace-trust"]
    assert wt.status == WARN
    assert wt.detail == "2/3 discovered projects trusted"


def test_doctor_workspace_trust_ok_when_all_trusted(write_config, tmp_path, monkeypatch):
    from clauster.models import Project, TrustState

    monkeypatch.setattr(
        ops_mod,
        "discover_projects",
        lambda *a, **k: [Project(name="a", path=Path("/p/a"), trust_state=TrustState.TRUSTED)],
    )
    wt = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}["workspace-trust"]
    assert wt.status == OK
    assert wt.detail == "1/1 discovered projects trusted"


def test_doctor_workspace_trust_no_projects(write_config, tmp_path, monkeypatch):
    monkeypatch.setattr(ops_mod, "discover_projects", lambda *a, **k: [])
    wt = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}["workspace-trust"]
    assert wt.status == OK
    assert wt.detail == "no projects discovered"


def test_doctor_missing_config_does_not_crash():
    checks, ok = run_doctor("/no/such/clauster.yml")
    assert ok is False
    assert checks[0].name == "config" and checks[0].status == FAIL


def test_doctor_old_claude_fails(write_config, tmp_path):
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path, '  min_version: "9.9.9"\n'))
    by = {c.name: c for c in checks}
    assert by["claude"].status == FAIL and ok is False
    # The FAIL message must carry a remediation hint, not just the bare comparison.
    assert "claude update" in by["claude"].detail and "9.9.9" in by["claude"].detail


@pytest.mark.parametrize("reported", ["f0b3a9c00742d1e5a7b86c2f9e3d4a1b0c5e6f78", "1234567"])
def test_doctor_fails_a_claude_version_that_is_not_a_version(
    write_config, tmp_path, monkeypatch, reported
):
    # #1304: a bare SHA used to parse into a huge integer and PASS the floor. It cannot be
    # compared, so the hard `claude` floor fails, without claiming it is "< required".
    monkeypatch.setattr(ops_mod.claude_cli, "claude_version", lambda binary: reported)
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path))
    claude = {c.name: c for c in checks}["claude"]
    assert claude.status == FAIL and ok is False
    assert "cannot compare" in claude.detail and reported in claude.detail
    assert "`claude --version` reported" in claude.detail and "reinstall" in claude.detail
    assert "min_version" not in claude.detail  # the floor is fine; do not blame it
    assert "< required" not in claude.detail


def test_doctor_fails_an_unparseable_min_version(write_config, tmp_path):
    # The floor side of the same shape: `latest` scavenged to 0, so every claude passed it.
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path, '  min_version: "latest"\n'))
    claude = {c.name: c for c in checks}["claude"]
    assert claude.status == FAIL and ok is False
    assert "cannot compare" in claude.detail and "min_version 'latest'" in claude.detail
    assert "claude --version" not in claude.detail and "reinstall" not in claude.detail


def test_doctor_names_both_sides_when_neither_parses(write_config, tmp_path, monkeypatch):
    monkeypatch.setattr(ops_mod.claude_cli, "claude_version", lambda binary: "f0b3a9c")
    checks, _ = run_doctor(_cfg_file(write_config, tmp_path, '  min_version: "latest"\n'))
    claude = {c.name: c for c in checks}["claude"]
    assert claude.status == FAIL
    assert "reported 'f0b3a9c'" in claude.detail and "min_version 'latest'" in claude.detail


@pytest.mark.parametrize("floor,status", [("2", OK), ("3", FAIL)])
def test_doctor_accepts_a_one_segment_min_version(write_config, tmp_path, floor, status):
    # An operator-written floor of "2" means 2.0.0; the fake claude reports 2.1.156.
    checks, _ = run_doctor(_cfg_file(write_config, tmp_path, f'  min_version: "{floor}"\n'))
    claude = {c.name: c for c in checks}["claude"]
    assert claude.status == status
    assert "cannot compare" not in claude.detail


def test_doctor_invalid_config_fails(tmp_path):
    bad = tmp_path / "bad.yml"
    bad.write_text(f"projects_root: {tmp_path}/does-not-exist\n")  # fails validation -> ValueError
    checks, ok = run_doctor(str(bad))
    assert ok is False and checks[0].name == "config" and checks[0].status == FAIL


def test_doctor_unreadable_config_reports_a_row_not_a_500(write_config, tmp_path, monkeypatch):
    # #1439: a config file that EXISTS but cannot be READ (a root-owned 0600 file under a
    # service user raising PermissionError) had no arm in `run_doctor`, so the OSError
    # propagated and `/api/doctor` answered 500 on the panel whose whole job is diagnosing a
    # bad config. The row must fail closed instead — plainly, and without the file's contents.
    #
    # The read is monkeypatched, never a file mode: Windows does not honor 0600, so a
    # mode-based test would not reproduce on the CI leg the fix must also cover. The file is
    # real so `load_config`'s `is_file()` passes and the failure lands at its `open()`.
    cfg = Path(_cfg_file(write_config, tmp_path, f"# {_CFG_CANARY}\n"))
    real_open = Path.open

    def deny(self, *args, **kwargs):
        try:
            same = Path(self).resolve() == cfg.resolve()
        except OSError:
            same = os.fspath(self) == os.fspath(cfg)
        if same:
            raise PermissionError(13, "Permission denied", os.fspath(cfg))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    checks, ok = run_doctor(str(cfg), check_port=False)  # must NOT raise a 500
    row = checks[0]
    assert row.name == "config" and row.status == FAIL and ok is False
    # Fail closed and plainly: names the failure and the path, so an operator knows to fix the
    # file's permissions, not its contents.
    assert "unreadable" in row.detail and "PermissionError" in row.detail
    assert os.fspath(cfg) in row.detail
    # The read never completed, so no byte of the file — not even a canary comment — can be here.
    assert _CFG_CANARY not in row.detail


# ----- the config row never echoes the file's own contents (#1395) ------
#
# `/api/doctor` returns `Check.detail` verbatim with no redaction of its own, so a
# broken clauster.yml must not be able to put its text in the browser. One canary
# string, one test per arm of the config-load except chain.

_CFG_CANARY = "FAKEFAKEFAKEFAKEfake42"


def _config_detail(path: Path, body: str) -> str:
    # newline="" so the fixture is byte-exact `\n` on Windows too; a CRLF file shifts
    # nothing here today, but the line/column assertions below depend on the bytes.
    path.write_text(body, encoding="utf-8", newline="")
    return run_doctor(str(path), check_port=False)[0][0].detail


def test_doctor_yaml_error_detail_withholds_the_source_line(tmp_path):
    # PyYAML's str() re-emits the offending source line, so a malformed `token:` line
    # handed the token itself to the dashboard. Positions only now.
    detail = _config_detail(tmp_path / "bad.yml", f'auth:\n  token: "{_CFG_CANARY}\n')
    assert _CFG_CANARY not in detail
    # Still locates the fault: PyYAML's own class name plus a 1-based line and column.
    assert detail.startswith("config is not valid YAML (")
    assert "line " in detail and "column " in detail


def test_doctor_yaml_reader_error_names_the_file_not_a_frontmatter_block(tmp_path):
    # `_yaml_error_where`'s no-mark arm counts CHARACTERS, and its noun is the coordinate
    # space the caller handed `safe_load`. Its first caller passes a frontmatter slice; a
    # clauster.yml has no frontmatter, so doctor must not say it does. A control character
    # (pasted terminal output) is the reachable way in — it raises ReaderError, no mark.
    detail = _config_detail(tmp_path / "bad.yml", f"a: b\x01{_CFG_CANARY}\n")
    assert _CFG_CANARY not in detail
    assert "of the file)" in detail
    assert "frontmatter" not in detail


def test_doctor_unconstructable_value_detail_withholds_the_scalar(tmp_path):
    # PyYAML's SafeConstructor raises OUTSIDE yaml.YAMLError for a value it cannot build —
    # `!!int` a bare ValueError carrying the scalar, `!!timestamp` an AttributeError. The
    # first landed in the ValueError arm and leaked (the value sits mid-prose after
    # "base 10:", where the key-anchored redactor cannot reach it); the second tracebacked,
    # so `clauster doctor` crashed and /api/doctor answered 500 on a config it exists to
    # diagnose. `load_config` re-raises the family as a YAMLError subclass.
    for body in (
        f'auth:\n  token: !!int "{_CFG_CANARY}"\n',
        f'auth:\n  token: !!float "{_CFG_CANARY}"\n',
        f'auth:\n  token: !!bool "{_CFG_CANARY}"\n',
        f'a: !!timestamp "{_CFG_CANARY}"\n',
    ):
        detail = _config_detail(tmp_path / "bad.yml", body)
        # `!!float` lowercases the scalar before rejecting it — check that shape too.
        assert _CFG_CANARY not in detail and _CFG_CANARY.lower() not in detail
        assert detail == (
            "config is not valid YAML: a value could not be built into the type YAML "
            "resolved for it"
        )


def test_doctor_unconstructable_value_covers_the_implicit_resolver_too(tmp_path):
    # The same constructor family fires with no `!!` anywhere: PyYAML resolves `2020-13-45`
    # to a timestamp and an over-long integer to an int, and both raise a bare ValueError.
    # The row must not name a tag the operator never wrote.
    for body in ("a: 2020-13-45\n", "port: " + "9" * 5000 + "\n"):
        detail = _config_detail(tmp_path / "bad.yml", body)
        assert detail.startswith("config is not valid YAML: a value could not be built")
        assert "tag" not in detail


def test_doctor_deeply_nested_yaml_does_not_crash(tmp_path):
    # RecursionError is not a YAMLError either, so the composer overflowing took doctor
    # down with it. run_doctor's contract is to stay resilient to a broken config.
    detail = _config_detail(tmp_path / "bad.yml", "[" * 5000)
    assert detail == "config is not valid YAML: the config is nested too deeply to parse"


def test_doctor_survives_a_self_referential_yaml_alias(tmp_path):
    # `safe_load` builds a genuinely cyclic dict for a recursive alias without complaint, and
    # pydantic hands that whole mapping to the renderer as a missing-field error's `input`.
    # A recursive leaf-walk never terminated: doctor tracebacked and /api/doctor 500'd, which
    # would have turned the leak this row exists to close into a crash on the same file.
    detail = _config_detail(
        tmp_path / "bad.yml",
        "auth: &a\n  enabled: true\n  token: supersecrettoken12345\n  self: *a\n",
    )
    assert "projects_root: Field required" in detail
    assert "supersecrettoken12345" not in detail


def test_doctor_is_not_exponential_on_a_yaml_alias_pyramid(tmp_path):
    # Without a `seen` set the leaf-walk is O(paths), not O(nodes): this 24-level pyramid is
    # ~540 bytes and took 16.9s inside run_doctor, doubling per level. The walk runs only for
    # a secret-shaped field, so the pyramid sits under `auth.password_hash`. The count of
    # Python lines catches a return to exponential on any host.
    body = ["a0: &a0 [x, y]"] + [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 25)]
    text = "\n".join(body) + "\nauth:\n  password_hash: *a24\n"
    count_ops(lambda: _config_detail(tmp_path / "bad.yml", text), budget=600_000)
    detail = _config_detail(tmp_path / "bad.yml", text)
    assert "projects_root: Field required" in detail
    assert "auth.password_hash:" in detail  # the field whose error runs the walk


def test_doctor_validation_error_detail_withholds_the_parsed_mapping(tmp_path):
    # pydantic embeds `input_value=`, and for a MISSING-field error that value is the
    # whole parsed config mapping — so an unrelated typo dumped every other key too.
    detail = _config_detail(tmp_path / "bad.yml", f"port: '{_CFG_CANARY}'\n")
    assert _CFG_CANARY not in detail
    # Both errors still reported, by field path and reason.
    assert detail.startswith("invalid config: ")
    assert "projects_root: Field required" in detail
    assert "port: Input should be a valid integer" in detail


@pytest.mark.parametrize(
    "body,expected",
    [
        # pydantic writes this reason from the CONSTRAINT, never from the input.
        (
            "auth:\n  session_max_age_seconds: '{c}'\n",
            "auth.session_max_age_seconds: Input should be a valid integer",
        ),
        # Clauster's own secret-field validators raise `value_error` with STATIC text — the
        # exact message an operator who pasted a truncated token needs.
        (
            "auth:\n  api_token_hash: '{c}'\n",
            "auth.api_token_hash: api_token_hash must be a 64-character lowercase hex string",
        ),
        (
            "auth:\n  reverse_proxy:\n    enabled: true\n    trusted_ips: []\n",
            "auth.reverse_proxy: reverse_proxy.enabled is true but trusted_ips is empty",
        ),
    ],
)
def test_doctor_validation_error_states_the_reason_under_a_secret_shaped_key(
    tmp_path, body, expected
):
    # Masking the whole line after a secret-shaped key blanked all three of these —
    # `_SECRET_KEY_RE` matches the bare word `auth`, so it swallowed the entire auth block
    # and cost the one command whose job is diagnosis its diagnosis. Only the value a
    # validator quoted back is masked now, and none of these quote one.
    detail = _config_detail(tmp_path / "bad.yml", body.format(c=_CFG_CANARY))
    assert _CFG_CANARY not in detail
    assert expected in detail


@pytest.mark.parametrize("value", ["a", "hash", "characters"])
def test_doctor_validation_reason_survives_a_short_rejected_value(tmp_path, value):
    # The mask is a substring replace, so a rejected `a` once rewrote every `a` in the
    # reason: "********pi_token_h********sh must be ******** 64-ch********r********cter …".
    # Each value here really is a substring of the message, so this is not vacuous.
    detail = _config_detail(tmp_path / "bad.yml", f"auth:\n  api_token_hash: {value}\n")
    assert "auth.api_token_hash: api_token_hash must be a 64-character lowercase hex" in detail
    assert "********" not in detail


def test_doctor_validation_error_keeps_a_rejected_path_readable(tmp_path):
    # A validator that quotes a PATH under an ordinary key is left alone on purpose: the
    # path IS the diagnosis, and docs/troubleshooting.md promises it. Only a secret-shaped
    # field path arms the mask.
    detail = _config_detail(tmp_path / "bad.yml", f"projects_root: {tmp_path}/{_CFG_CANARY}\n")
    assert f"projects_root does not exist or is not a directory: {tmp_path}" in detail
    assert _CFG_CANARY in detail


def test_doctor_non_mapping_root_detail_reports_type_and_path(tmp_path):
    # The residual (non-pydantic) ValueError arm: clauster's own message, which names
    # the root's TYPE and the file, never the document's values.
    bad = tmp_path / "bad.yml"
    detail = _config_detail(bad, f"- {_CFG_CANARY}\n")
    assert _CFG_CANARY not in detail
    assert "config root must be a mapping, got list" in detail
    assert bad.name in detail


def test_doctor_secret_file_error_stays_readable(write_config, tmp_path, monkeypatch):
    # The ValueError arm no longer runs `str(exc)` through the key-anchored `redact_secret_lines`
    # (#1472): that helper masks only a `<secret-ish key>: value` line whose key is a single
    # spaceless token, and every message on this arm opens with prose. A `_read_secret_file`
    # failure is prose that MENTIONS a secret-shaped env-var name (`..._PASSWORD_HASH_FILE` ->
    # `password`) but carries no value, so the operator's diagnosis must stay intact.
    empty = tmp_path / "pw_hash"
    empty.write_text("   \n", encoding="utf-8")
    monkeypatch.setenv("CLAUSTER_AUTH_PASSWORD_HASH_FILE", str(empty))
    detail = run_doctor(_cfg_file(write_config, tmp_path), check_port=False)[0][0].detail
    # `_read_secret_file` formats the path with `!r`, so match repr, not hand-written quotes:
    # on Windows repr doubles the backslashes and a hand-quoted path would differ (PR 1478 nit).
    assert detail == (
        f"invalid config: CLAUSTER_AUTH_PASSWORD_HASH_FILE points to an empty file {str(empty)!r}"
    )


def test_doctor_secret_file_error_never_leaks_secret_bytes(write_config, tmp_path, monkeypatch):
    # Invariant 4: a value-bearing failure must not put a config value on the surface. A
    # non-UTF-8 secret file is the reachable value-bearing shape — `_read_secret_file` raises
    # `from None` with a message that names the path, never the bytes, so nothing that reaches
    # the ValueError arm can carry the secret to `/api/doctor` even without a redactor.
    secret = tmp_path / "pw_hash"
    secret.write_bytes(b"\xff\xfe\x80" + _CFG_CANARY.encode())
    monkeypatch.setenv("CLAUSTER_AUTH_PASSWORD_HASH_FILE", str(secret))
    detail = run_doctor(_cfg_file(write_config, tmp_path), check_port=False)[0][0].detail
    assert _CFG_CANARY not in detail
    assert "is not valid UTF-8 text" in detail


def test_doctor_claude_not_found(write_config, tmp_path):
    cfg = str(write_config(f"claude:\n  binary: no-such-claude-bin\nstate_dir: {tmp_path}/.s\n"))
    by = {c.name: c for c in run_doctor(cfg)[0]}
    assert by["claude"].status == FAIL


def test_doctor_probe_exception(write_config, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "clauster.ops.claude_cli.claude_version",
        lambda b: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    by = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}
    assert by["claude"].status == FAIL and "boom" in by["claude"].detail


def test_doctor_git_missing_warns(write_config, tmp_path, monkeypatch):
    monkeypatch.setattr("clauster.ops.shutil.which", lambda n: None)
    by = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}
    assert by["git"].status == WARN


# ----- optional-extras rows (#904) --------------------------------------


def _extras_cfg(*, notify: bool = True, urls: list[str] | None = None):
    # Minimal config stand-in for _check_extras' feature gates (#1016): only apprise is gated,
    # on notifications.enabled AND a configured url (runtime imports apprise only then).
    from types import SimpleNamespace

    return SimpleNamespace(
        notifications=SimpleNamespace(
            enabled=notify, urls=urls if urls is not None else ["mailto://x"]
        ),
    )


def test_check_extras_warns_with_install_hint_when_missing(monkeypatch):
    monkeypatch.setattr(deps, "probe", lambda entry: False)
    monkeypatch.setattr(deps.sys, "platform", "linux")  # pywinpty (win32-only) is skipped
    by = {c.name: c for c in _check_extras(_extras_cfg())}  # both features enabled
    assert set(by) == {"extra:pyte", "extra:apprise"}
    assert by["extra:pyte"].status == WARN
    assert "Live terminal view (#534)" in by["extra:pyte"].detail
    assert "pip install 'clauster[pty]'" in by["extra:pyte"].detail
    assert by["extra:apprise"].status == WARN


def test_check_extras_ok_when_present(monkeypatch):
    monkeypatch.setattr(deps, "probe", lambda entry: True)
    monkeypatch.setattr(deps.sys, "platform", "linux")
    by = {c.name: c for c in _check_extras(_extras_cfg())}
    assert by["extra:pyte"].status == OK
    assert "available" in by["extra:pyte"].detail


def test_check_extras_includes_win32_entry_only_on_windows(monkeypatch):
    monkeypatch.setattr(deps, "probe", lambda entry: False)
    monkeypatch.setattr(deps.sys, "platform", "win32")
    names = {c.name for c in _check_extras(_extras_cfg())}
    assert "extra:pywinpty" in names


def test_check_extras_gates_apprise_on_notifications(monkeypatch):
    # #1016: apprise is nagged only when notifications will actually send — enabled AND a url
    # configured (runtime imports apprise only then). pyte/pywinpty are NOT gated: pyte also
    # reassembles the connect-URL and pywinpty is the Windows ConPTY backend, beyond the live view.
    monkeypatch.setattr(deps, "probe", lambda entry: False)
    monkeypatch.setattr(deps.sys, "platform", "linux")
    # notifications off -> no apprise row; pyte still shows (it's ungated)
    off = {c.name for c in _check_extras(_extras_cfg(notify=False))}
    assert "extra:apprise" not in off and "extra:pyte" in off
    # enabled but no url -> still no apprise (runtime would never import it)
    assert "extra:apprise" not in {c.name for c in _check_extras(_extras_cfg(urls=[]))}
    # enabled + a url -> apprise surfaces
    assert "extra:apprise" in {c.name for c in _check_extras(_extras_cfg(urls=["mailto://x"]))}


def test_doctor_adds_managed_deps_dir_before_probing(write_config, tmp_path, monkeypatch):
    # doctor must add <state_dir>/deps to sys.path (frozen-only, inside deps.add_...) BEFORE the
    # extra probes, so a side-installed extra isn't misreported as unavailable on frozen (#933).
    import clauster.ops as ops_mod

    cfg = _cfg_file(write_config, tmp_path)
    order: list[str] = []
    real_check = ops_mod._check_extras
    monkeypatch.setattr(deps, "add_deps_dir_to_sys_path", lambda sd: order.append(f"add:{sd}"))
    monkeypatch.setattr(
        ops_mod, "_check_extras", lambda cfg: order.append("probe") or real_check(cfg)
    )
    run_doctor(cfg, check_port=False)
    # Both that it ran with the right state_dir AND that it ran before the extra probes.
    assert order == [f"add:{load_config(cfg).state_dir}", "probe"]


def test_doctor_adds_external_pyte_path_before_probing(write_config, tmp_path, monkeypatch):
    # doctor must also apply the CLAUSTER_PYTE_PATH shim (pty_screen._maybe_add_external_pyte_path,
    # frozen-only) BEFORE the extra probes, so a pyte side-loaded via the env var isn't misreported
    # as unavailable — the env-var analogue of the managed-deps fix (#933), fixed in #1193.
    cfg = _cfg_file(write_config, tmp_path)
    order: list[str] = []
    real_check = ops_mod._check_extras
    monkeypatch.setattr(
        ops_mod.pty_screen, "_maybe_add_external_pyte_path", lambda: order.append("pyte-path")
    )
    monkeypatch.setattr(
        ops_mod, "_check_extras", lambda cfg: order.append("probe") or real_check(cfg)
    )
    run_doctor(cfg, check_port=False)
    assert order == ["pyte-path", "probe"]


def test_doctor_includes_extra_rows_never_failing(write_config, tmp_path):
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path))
    extra_rows = [c for c in checks if c.name.startswith("extra:")]
    assert extra_rows  # pyte is ungated (#1016), so it shows on a POSIX host by default
    # Extras are optional: a missing one WARNs but must never FAIL (which would flip the
    # doctor exit code for a dormant feature).
    assert all(c.status in {OK, WARN} for c in extra_rows)


def test_doctor_appends_repo_freshness_when_present(write_config, tmp_path, monkeypatch):
    # ops.py:150 — run_doctor appends the repo-freshness Check when _check_repo_freshness
    # returns one (an editable/from-source install). A wheel / non-git install returns None
    # and the append is skipped (the Windows-CI / no-.git case), so mock a Check here so the
    # append line is covered on every OS.
    fresh = Check("source", OK, "up to date")
    monkeypatch.setattr("clauster.ops._check_repo_freshness", lambda *a, **k: fresh)
    checks, _ok = run_doctor(_cfg_file(write_config, tmp_path))
    assert fresh in checks


def test_repo_freshness_none_for_non_git_install(tmp_path):
    # A PyPI/Docker install (no .git) reports nothing — there's no in-place upgrade.
    assert _check_repo_freshness(tmp_path) is None


def _fake_git(monkeypatch, *, returncode=0, stdout=""):
    import subprocess as sp

    def fake_run(*a, **k):
        return sp.CompletedProcess(a[0] if a else [], returncode, stdout=stdout, stderr="")

    monkeypatch.setattr("clauster.ops.subprocess.run", fake_run)


def test_repo_freshness_behind_warns(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _fake_git(monkeypatch, returncode=0, stdout="3\t0\n")  # 3 behind, 0 ahead
    c = _check_repo_freshness(tmp_path)
    assert c is not None and c.status == WARN and "3 commits behind" in c.detail


def test_repo_freshness_up_to_date_ok(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _fake_git(monkeypatch, returncode=0, stdout="0\t2\n")  # 0 behind, 2 local ahead
    c = _check_repo_freshness(tmp_path)
    assert c is not None and c.status == OK and "+2 local" in c.detail


def test_repo_freshness_no_upstream_ok(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _fake_git(monkeypatch, returncode=128, stdout="")  # @{upstream} unresolvable
    c = _check_repo_freshness(tmp_path)
    assert c is not None and c.status == OK and "no upstream" in c.detail


# ----- _check_systemd_killmode ------------------------------------------


def _fake_systemctl(monkeypatch, *, present=True, returncode=0, stdout=""):
    import subprocess as sp

    monkeypatch.setattr(
        "clauster.ops.shutil.which", lambda n: "/bin/systemctl" if present else None
    )

    def fake_run(*a, **k):
        return sp.CompletedProcess(a[0] if a else [], returncode, stdout=stdout, stderr="")

    monkeypatch.setattr("clauster.ops.subprocess.run", fake_run)


def test_killmode_no_systemctl_returns_none(monkeypatch):
    _fake_systemctl(monkeypatch, present=False)
    assert _check_systemd_killmode() is None


def test_killmode_unit_not_loaded_returns_none(monkeypatch):
    _fake_systemctl(monkeypatch, stdout="LoadState=not-found\nKillMode=control-group\n")
    assert _check_systemd_killmode() is None


def test_killmode_query_failure_returns_none(monkeypatch):
    _fake_systemctl(monkeypatch, returncode=1, stdout="")
    assert _check_systemd_killmode() is None


def test_killmode_process_ok(monkeypatch):
    _fake_systemctl(monkeypatch, stdout="LoadState=loaded\nKillMode=process\n")
    c = _check_systemd_killmode()
    assert c is not None and c.status == OK and "process" in c.detail


def test_killmode_none_ok(monkeypatch):
    _fake_systemctl(monkeypatch, stdout="LoadState=loaded\nKillMode=none\n")
    c = _check_systemd_killmode()
    assert c is not None and c.status == OK


def test_killmode_control_group_warns(monkeypatch):
    _fake_systemctl(monkeypatch, stdout="LoadState=loaded\nKillMode=control-group\n")
    c = _check_systemd_killmode()
    assert c is not None and c.status == WARN
    assert "KillMode=process" in c.detail and "pty" in c.detail
    # The remediation must be actionable: a concrete install + reload command.
    assert "install-service systemd --write" in c.detail
    assert "systemctl daemon-reload" in c.detail


def test_killmode_subprocess_error_returns_none(monkeypatch):
    monkeypatch.setattr("clauster.ops.shutil.which", lambda n: "/bin/systemctl")

    def boom(*a, **k):
        raise OSError("no systemd")

    monkeypatch.setattr("clauster.ops.subprocess.run", boom)
    assert _check_systemd_killmode() is None


def test_doctor_includes_killmode_row_when_unit_loaded(monkeypatch, write_config, tmp_path):
    # A loaded Clauster unit → run_doctor appends the killmode row (never FAILs).
    _fake_systemctl(monkeypatch, stdout="LoadState=loaded\nKillMode=process\n")
    checks, _ok = run_doctor(_cfg_file(write_config, tmp_path))
    by = {c.name: c for c in checks}
    assert "systemd" in by and by["systemd"].status == OK


# ----- _check_node_toolchain --------------------------------------------


def _with_nvm(monkeypatch, tmp_path, *, present=True):
    """Point NVM_DIR at a tmp home that does/doesn't contain an nvm.sh.

    Also forces a POSIX ``sys.platform`` so the nvm branches run on a Windows runner
    too (nvm is POSIX-only, so the real check returns early on win32) — mirroring the
    ``sys.platform`` monkeypatch the procutil resolver tests use. The Windows-specific
    test re-sets ``win32`` after calling this.
    """
    monkeypatch.setattr("clauster.ops.sys.platform", "linux")
    nvm_home = tmp_path / ".nvm"
    nvm_home.mkdir(exist_ok=True)
    if present:
        (nvm_home / "nvm.sh").write_text("# stub nvm\n")
    monkeypatch.setenv("NVM_DIR", str(nvm_home))


def test_node_toolchain_windows_returns_none(monkeypatch, write_config, tmp_path):
    _with_nvm(monkeypatch, tmp_path)
    monkeypatch.setattr("clauster.ops.sys.platform", "win32")
    config = load_config(_cfg_file(write_config, tmp_path))
    assert _check_node_toolchain(config) is None


def test_node_toolchain_no_nvm_returns_none(monkeypatch, write_config, tmp_path):
    _with_nvm(monkeypatch, tmp_path, present=False)
    config = load_config(_cfg_file(write_config, tmp_path))
    assert _check_node_toolchain(config) is None


def test_node_toolchain_off_warns(monkeypatch, write_config, tmp_path):
    _with_nvm(monkeypatch, tmp_path)
    config = load_config(_cfg_file(write_config, tmp_path, "  node_from_nvm: false\n"))
    c = _check_node_toolchain(config)
    assert c is not None and c.status == WARN
    assert "node_from_nvm: true" in c.detail and "agent-browser" in c.detail


def test_node_toolchain_on_unresolved_warns(monkeypatch, write_config, tmp_path):
    _with_nvm(monkeypatch, tmp_path)
    monkeypatch.setattr("clauster.ops.procutil.resolve_nvm_default_node_bin_dir", lambda: None)
    config = load_config(_cfg_file(write_config, tmp_path))  # default node_from_nvm=True
    c = _check_node_toolchain(config)
    assert c is not None and c.status == WARN
    assert "nvm alias default" in c.detail


def test_node_toolchain_on_resolved_ok(monkeypatch, write_config, tmp_path):
    _with_nvm(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "clauster.ops.procutil.resolve_nvm_default_node_bin_dir", lambda: "/nvm/v24/bin"
    )
    config = load_config(_cfg_file(write_config, tmp_path))
    c = _check_node_toolchain(config)
    assert c is not None and c.status == OK and "/nvm/v24/bin" in c.detail


def test_doctor_includes_node_toolchain_row_when_nvm_present(monkeypatch, write_config, tmp_path):
    # node_from_nvm off + nvm present → run_doctor appends the WARN row (never FAILs).
    _with_nvm(monkeypatch, tmp_path)
    checks, ok = run_doctor(_cfg_file(write_config, tmp_path, "  node_from_nvm: false\n"))
    by = {c.name: c for c in checks}
    assert "node-toolchain" in by and by["node-toolchain"].status == WARN


def test_doctor_state_dir_not_writable_fails(write_config, tmp_path):
    blocker = tmp_path / "afile"
    blocker.write_text("x")  # state_dir points at a file -> probe fails
    cfg = str(write_config(f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {blocker}\n"))
    by = {c.name: c for c in run_doctor(cfg)[0]}
    assert by["state_dir"].status == FAIL


def test_doctor_absent_state_dir_ok_without_creating(write_config, tmp_path):
    sd = tmp_path / "willcreate"  # absent
    cfg = str(write_config(f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {sd}\n"))
    by = {c.name: c for c in run_doctor(cfg)[0]}
    assert by["state_dir"].status == OK
    assert not sd.exists()  # read-only diagnostic must NOT create the tree


def test_doctor_port_in_use_warns(write_config, tmp_path):
    import socket

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        cfg = str(
            write_config(
                f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {tmp_path}/.s\nport: {port}\n"
            )
        )
        by = {c.name: c for c in run_doctor(cfg)[0]}
        assert by["port"].status == WARN and str(port) in by["port"].detail
        # check_port=False (the running server's dashboard preflight): the port is held
        # by that server, so the probe is a guaranteed false positive — omit it entirely.
        names = {c.name for c in run_doctor(cfg, check_port=False)[0]}
        assert "port" not in names
    finally:
        srv.close()


def test_check_auth_branches(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    assert _check_auth(config).status == OK
    # password_required but no hash -> FAIL (mutate past the config validator)
    config.auth.password_required = True
    config.auth.password_hash = None
    assert _check_auth(config).status == FAIL
    # non-loopback with no auth -> FAIL; with explicit opt-out -> WARN
    c2 = load_config(_cfg_file(write_config, tmp_path))
    c2.host = "0.0.0.0"
    assert _check_auth(c2).status == FAIL
    c2.auth.allow_unauthenticated_network = True
    assert _check_auth(c2).status == WARN


# ----- project_preflight_checks -----------------------------------------


def _preflight(project, claude_json=None):
    return {c.name: c for c in project_preflight_checks(project, claude_json)}


def test_project_preflight_trusted_git_all_ok():
    from clauster.models import Project, TrustState

    proj = Project(
        name="alpha",
        path=Path("/p/alpha"),
        is_git_repo=True,
        trust_state=TrustState.TRUSTED,
    )
    checks = _preflight(proj)
    assert checks["trust"].status == OK
    assert checks["git"].status == OK
    # advisory only: trust/git are never FAIL, so a preflight never hard-blocks
    assert all(c.status != FAIL for c in checks.values())


def test_project_preflight_untrusted_warns():
    from clauster.models import Project, TrustState

    proj = Project(name="alpha", path=Path("/p/alpha"), trust_state=TrustState.UNTRUSTED)
    check = _preflight(proj)["trust"]
    assert check.status == WARN
    assert "untrusted" in check.detail and "Trust" in check.detail


def test_project_preflight_non_git_warns_about_worktree():
    from clauster.models import Project, TrustState

    proj = Project(
        name="alpha", path=Path("/p/alpha"), is_git_repo=False, trust_state=TrustState.TRUSTED
    )
    check = _preflight(proj)["git"]
    assert check.status == WARN
    assert "worktree" in check.detail


# ----- project_preflight_checks: #837 MCP-approval check -----------------


def test_project_preflight_no_claude_json_arg_omits_mcp_check(tmp_path: Path):
    # claude_json defaults to None (backward compatible with existing callers/tests
    # that only care about trust+git) -> no mcp-approval check is even attempted.
    from clauster.models import Project, TrustState

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    (project_dir / ".mcp.json").write_text('{"mcpServers": {"a": {"command": "x"}}}')
    proj = Project(
        name="alpha", path=project_dir, is_git_repo=True, trust_state=TrustState.TRUSTED
    )
    checks = _preflight(proj)
    assert "mcp-approval" not in checks


def test_project_preflight_no_mcp_json_omits_mcp_check(tmp_path: Path):
    # A project with no .mcp.json at all has nothing to warn about.
    from clauster.models import Project, TrustState

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    cj = tmp_path / "claude.json"
    proj = Project(
        name="alpha", path=project_dir, is_git_repo=True, trust_state=TrustState.TRUSTED
    )
    checks = _preflight(proj, cj)
    assert "mcp-approval" not in checks


def test_project_preflight_all_approved_omits_mcp_check(tmp_path: Path):
    from clauster import config_write_mcp
    from clauster.models import Project, TrustState

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    (project_dir / ".mcp.json").write_text('{"mcpServers": {"a": {"command": "x"}}}')
    cj = tmp_path / "claude.json"
    config_write_mcp.write_project_approvals(cj, project_dir.resolve(), ["a"], [])
    proj = Project(
        name="alpha", path=project_dir, is_git_repo=True, trust_state=TrustState.TRUSTED
    )
    checks = _preflight(proj, cj)
    assert "mcp-approval" not in checks


def test_project_preflight_unapproved_mcp_servers_warns(tmp_path: Path):
    from clauster.models import Project, TrustState

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    (project_dir / ".mcp.json").write_text(
        '{"mcpServers": {"a": {"command": "x"}, "b": {"command": "y"}}}'
    )
    cj = tmp_path / "claude.json"  # no approvals recorded at all
    proj = Project(
        name="alpha", path=project_dir, is_git_repo=True, trust_state=TrustState.TRUSTED
    )
    checks = _preflight(proj, cj)
    check = checks["mcp-approval"]
    assert check.status == WARN
    assert check.status != FAIL  # advisory only, never blocks
    assert "2 MCP servers" in check.detail
    assert "a" in check.detail and "b" in check.detail
    assert "Server approvals" in check.detail


def test_project_preflight_mcp_check_never_raises_on_malformed_mcp_json(tmp_path: Path):
    # Malformed .mcp.json must degrade the whole preflight to trust+git only, never
    # crash the launch-readiness path.
    from clauster.models import Project, TrustState

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    (project_dir / ".mcp.json").write_text("{not valid json")
    cj = tmp_path / "claude.json"
    proj = Project(
        name="alpha", path=project_dir, is_git_repo=True, trust_state=TrustState.TRUSTED
    )
    checks = _preflight(proj, cj)
    assert "mcp-approval" not in checks
    assert "trust" in checks and "git" in checks


# ----- _check_claude_login ----------------------------------------------


def _creds(tmp_path: Path, payload: str) -> Path:
    p = tmp_path / ".credentials.json"
    p.write_text(payload)
    return p


def test_login_ok_with_token(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(_creds(tmp_path, '{"claudeAiOauth": {"accessToken": "tok"}}'))
    assert c.name == "claude-login" and c.status == OK


def test_login_missing_file_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(tmp_path / "nope.json")
    assert c.status == WARN and "not logged in" in c.detail


def test_login_api_key_overrides_absent_creds(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    c = _check_claude_login(tmp_path / "nope.json")
    assert c.status == OK and "ANTHROPIC_API_KEY" in c.detail


def test_login_present_but_no_token_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(_creds(tmp_path, '{"claudeAiOauth": {}}'))
    assert c.status == WARN and "no access token" in c.detail


def test_login_malformed_json_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(_creds(tmp_path, "{not json"))
    assert c.status == WARN and "not valid JSON" in c.detail


@pytest.mark.parametrize(
    "payload",
    [
        # Deeply-nested JSON raises RecursionError, which is not a ValueError at all.
        pytest.param("[" * 100_000, id="deeply-nested"),
        # A >4300-digit int literal raises a bare ValueError, not a JSONDecodeError.
        pytest.param("1" * 5000, id="oversized-int"),
    ],
)
def test_login_unparseable_json_warns_not_crashes(tmp_path, monkeypatch, payload):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(_creds(tmp_path, payload))
    assert c.status == WARN and "not valid JSON" in c.detail


@pytest.mark.parametrize("payload", ["null", "123", "[]", '"x"'])
def test_login_non_object_json_does_not_crash(tmp_path, monkeypatch, payload):
    # Valid JSON that isn't an object must WARN, never raise AttributeError (CodeRabbit).
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = _check_claude_login(_creds(tmp_path, payload))
    assert c.status == WARN


# ----- backup / restore -------------------------------------------------


def _seed_state(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text('{"schema_version": 1, "instances": {}}')
    (state_dir / "claude_md_audit.log").write_text('{"project":"x"}\n')


def test_backup_restore_roundtrip(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    outdir = tmp_path / "out"
    outdir.mkdir()
    archive = make_backup(config, outdir)  # dir -> auto-named clauster-backup-<ts>.tar.gz
    assert archive.is_file() and archive.suffix == ".gz" and archive.parent == outdir

    dest = tmp_path / "restored-state"
    result = restore_backup(archive, state_dir=dest)
    assert (dest / "state.json").is_file()
    assert (dest / "claude_md_audit.log").is_file()
    assert result["state_files"] >= 2


def test_backup_includes_config(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    cfg_out = tmp_path / "restored.yml"
    result = restore_backup(archive, state_dir=tmp_path / "st", config_out=cfg_out)
    assert cfg_out.is_file() and result["config"] == str(cfg_out)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file-mode semantics")
def test_restore_config_out_forces_0600_even_when_source_is_loose(write_config, tmp_path):
    # The restored config carries the argon2 password hash, so restore --config-out must
    # write it owner-only (0600) — never the umask-derived 0644 that shutil.copy2 would
    # otherwise carry over from the loose extracted source (matching config_writer / the
    # setup wizard). Pin the umask to 0022 so extraction reproduces the 0644 source the
    # finding describes, then prove the destination is tightened to 0600 regardless.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    cfg_out = tmp_path / "restored.yml"
    old_umask = os.umask(0o022)
    try:
        result = restore_backup(archive, state_dir=tmp_path / "st", config_out=cfg_out)
    finally:
        os.umask(old_umask)
    assert result["config"] == str(cfg_out)
    assert cfg_out.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink/mode semantics")
def test_restore_config_out_replaces_symlink_without_touching_its_target(write_config, tmp_path):
    # A symlink sitting at --config-out must be REPLACED, not written through: copy2 would
    # follow it, overwriting an unrelated file with the config (and the old chmod would then
    # tighten that unrelated file). os.replace swaps the link itself, so the victim keeps
    # both its content and its mode.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")

    victim = tmp_path / "unrelated.txt"
    victim.write_text("do not clobber", encoding="utf-8")
    victim.chmod(0o644)
    cfg_out = tmp_path / "restored.yml"
    cfg_out.symlink_to(victim)

    restore_backup(archive, state_dir=tmp_path / "st", config_out=cfg_out, force=True)

    assert victim.read_text(encoding="utf-8") == "do not clobber"
    assert victim.stat().st_mode & 0o777 == 0o644
    assert not cfg_out.is_symlink()
    assert cfg_out.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode semantics")
def test_restore_config_out_does_not_tighten_its_parent_directory(write_config, tmp_path):
    # --config-out is an operator-chosen path (often a shared /etc or project dir), so the
    # restore must not chmod its parent to 0700 the way atomicio.atomic_write_text does —
    # that would lock out other users/services (the #978 reasoning the setup wizard records).
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")

    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    restore_backup(archive, state_dir=tmp_path / "st", config_out=shared / "clauster.yml")

    assert shared.stat().st_mode & 0o777 == 0o755


def test_restore_config_out_failure_leaves_no_temp_and_no_partial(
    write_config, tmp_path, monkeypatch
):
    # If the atomic swap fails, the restore must leave NOTHING behind: no half-written temp
    # beside the destination (it would hold the argon2 hash), and no partial destination.
    # This is the branch that replaced the old copy2+chmod, whose failure mode was a
    # permissive config left on disk after a restore reported as failed.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    cfg_out = dest_dir / "clauster.yml"

    def _boom(src, dst, **kwargs):
        raise OSError("swap failed")

    monkeypatch.setattr(ops_mod.atomicio, "replace_with_retry", _boom)
    with pytest.raises(OSError, match="swap failed"):
        restore_backup(archive, state_dir=tmp_path / "st", config_out=cfg_out)

    assert not cfg_out.exists()
    assert list(dest_dir.iterdir()) == []


def test_restore_config_out_closes_fd_when_fdopen_fails(write_config, tmp_path, monkeypatch):
    # Mirror of test_atomic_write_text_closes_fd_when_fdopen_fails for the restore path:
    # if os.fdopen raises before the `with` adopts the fd (EMFILE under fd-table pressure),
    # the raw mkstemp fd must be closed rather than leaked onto an unlinked inode, and the
    # temp — which would hold the argon2 hash — removed.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    captured: dict[str, int] = {}
    real_mkstemp = ops_mod.tempfile.mkstemp
    real_close = ops_mod.os.close
    closed: list[int] = []

    def _spy_mkstemp(*a, **k):
        fd, name = real_mkstemp(*a, **k)
        captured["fd"] = fd
        return fd, name

    def _boom_fdopen(*a, **k):
        raise OSError("too many open files")

    def _spy_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(ops_mod.tempfile, "mkstemp", _spy_mkstemp)
    monkeypatch.setattr(ops_mod.os, "fdopen", _boom_fdopen)
    monkeypatch.setattr(ops_mod.os, "close", _spy_close)

    with pytest.raises(OSError, match="too many open files"):
        restore_backup(archive, state_dir=tmp_path / "st", config_out=dest_dir / "clauster.yml")
    assert captured["fd"] in closed  # the raw fd was closed, not leaked
    assert list(dest_dir.iterdir()) == []  # temp removed, destination not written


def test_restore_refuses_nonempty_without_force(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "keepme").write_text("x")
    with pytest.raises(FileExistsError):
        restore_backup(archive, state_dir=dest)
    restore_backup(archive, state_dir=dest, force=True)  # force overwrites
    assert (dest / "state.json").is_file()


def test_restore_recreates_subdirs(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    sd = config.state_dir
    (sd / "sub").mkdir(parents=True, exist_ok=True)
    (sd / "sub" / "nested.json").write_text("{}")
    outdir = tmp_path / "o"
    outdir.mkdir()
    archive = make_backup(config, outdir)
    dest = tmp_path / "restored"
    restore_backup(archive, state_dir=dest)
    assert (dest / "sub" / "nested.json").is_file()  # directory member rebuilt


def test_restore_config_out_conflict_without_force(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    outdir = tmp_path / "o"
    outdir.mkdir()
    archive = make_backup(config, outdir)
    existing = tmp_path / "existing.yml"
    existing.write_text("keep me")
    dest = tmp_path / "freshstate"  # does not exist yet
    with pytest.raises(FileExistsError):
        restore_backup(archive, state_dir=dest, config_out=existing)
    # config conflict is detected up front, so state must NOT be half-applied.
    assert not dest.exists()
    assert existing.read_text() == "keep me"  # untouched


def test_restore_skips_link_members(tmp_path):
    import io

    arch = tmp_path / "s.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        data = b"hi"
        f = tarfile.TarInfo("state/ok.txt")
        f.size = len(data)
        tar.addfile(f, io.BytesIO(data))
        link = tarfile.TarInfo("state/evil-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
    res = restore_backup(arch, state_dir=tmp_path / "out")
    assert (tmp_path / "out" / "ok.txt").is_file()
    assert not (tmp_path / "out" / "evil-link").exists()  # link member dropped
    assert res["state_files"] == 1


def test_restore_force_is_replace_not_merge(write_config, tmp_path):
    # A forced restore must REPLACE the state dir, not merge into it: a stale file
    # that isn't in the backup must be gone afterwards (it would otherwise survive
    # and silently outlive the restore).
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "stale.json").write_text("from a previous life")

    restore_backup(archive, state_dir=dest, force=True)

    assert (dest / "state.json").is_file()  # backup contents present
    assert not (dest / "stale.json").exists()  # stale file replaced away


def test_restore_rolls_back_on_copy_failure(write_config, tmp_path, monkeypatch):
    # If the copy fails partway, the original state_dir must be left intact — never
    # a half-applied mix of old and new.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    dest = tmp_path / "live"
    dest.mkdir()
    (dest / "keepme.json").write_text("precious")

    import clauster.ops as ops

    def boom(src, dst, *a, **k):
        raise OSError("simulated: disk full mid-restore")

    monkeypatch.setattr(ops.shutil, "copy2", boom)
    with pytest.raises(OSError):
        restore_backup(archive, state_dir=dest, force=True)

    assert (dest / "keepme.json").read_text() == "precious"  # untouched
    assert not (dest / "state.json").exists()  # nothing half-applied


@pytest.mark.parametrize("evil", ["../evil.txt", "/etc/evil.txt"])
def test_restore_rejects_malicious_tar(tmp_path, evil):
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo(evil)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError):
        restore_backup(bad, state_dir=tmp_path / "st")
    assert not (tmp_path / "evil.txt").exists()
    assert not Path("/etc/evil.txt").exists()


# ----- migrate ----------------------------------------------------------


def test_migrate_upgrades_old_schema(write_config, tmp_path):
    config = load_config(_cfg_file(write_config, tmp_path))
    config.state_dir.mkdir(parents=True, exist_ok=True)
    sj = config.state_dir / "state.json"
    sj.write_text(
        json.dumps(
            {
                "schema_version": 0,
                "instances": {
                    "alpha": {
                        "label": "alpha",
                        "intentional_stop": True,
                        "spawn_mode": "same-dir",
                    }
                },
            }
        )
    )
    result = migrate_state(config)
    assert result["schema_version"] == 1
    assert json.loads(sj.read_text())["schema_version"] == 1
    assert (config.state_dir / "state.json.bak").is_file()  # migration backed up


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("[" * 100_000, id="deeply-nested"),
        pytest.param("1" * 5000, id="oversized-int"),
        pytest.param('["not", "a", "dict"]', id="wrong-shape"),
        pytest.param('{"schema_version": 0, "instances": ["a"]}', id="legacy-schema-wrong-shape"),
    ],
)
def test_migrate_refuses_to_rewrite_a_corrupt_state_file(write_config, tmp_path, payload):
    # migrate_state is load() -> save(). A tolerant read of a file it cannot understand
    # therefore overwrites that file with an empty one and reports success -- a wipe.
    # It reads strictly instead: nothing is written, the file is byte-identical, and the
    # reason comes back so the CLI can exit non-zero.
    config = load_config(_cfg_file(write_config, tmp_path))
    config.state_dir.mkdir(parents=True, exist_ok=True)
    sj = config.state_dir / "state.json"
    sj.write_text(payload, encoding="utf-8")

    result = migrate_state(config)

    assert result["corrupt"] is not None
    assert result["instances"] == 0
    assert sj.read_text(encoding="utf-8") == payload  # untouched, not rewritten empty
    # A strict read degrades nothing, so it also takes no copy: there is nothing to
    # recover FROM. The original is still the original.
    assert not (config.state_dir / "state.json.corrupt.bak").exists()


def test_migrate_refuses_to_rewrite_a_state_file_it_cannot_read(
    write_config, tmp_path, monkeypatch
):
    # The other route to the same wipe: `save` needs only the directory to be writable,
    # so an unreadable state.json would be replaced by an empty one and reported as a
    # success. Monkeypatch rather than chmod -- Windows ignores a file's read bit.
    config = load_config(_cfg_file(write_config, tmp_path))
    config.state_dir.mkdir(parents=True, exist_ok=True)
    sj = config.state_dir / "state.json"
    payload = json.dumps({"schema_version": 1, "instances": {"a": {"label": "a"}}})
    sj.write_text(payload, encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("simulated: EIO")

    monkeypatch.setattr(Path, "read_text", boom)
    result = migrate_state(config)

    assert result["corrupt"] is not None
    assert result["instances"] == 0
    monkeypatch.undo()
    assert sj.read_text(encoding="utf-8") == payload  # untouched, not rewritten empty


def test_migrate_reports_no_corruption_on_a_healthy_file(write_config, tmp_path):
    # The other half of the CLI's exit code: a normal migrate must not look corrupt.
    config = load_config(_cfg_file(write_config, tmp_path))
    config.state_dir.mkdir(parents=True, exist_ok=True)
    (config.state_dir / "state.json").write_text(
        json.dumps({"schema_version": 0, "instances": {"a": {"label": "a"}}}), encoding="utf-8"
    )
    result = migrate_state(config)
    assert result["corrupt"] is None
    assert result["instances"] == 1


# ----- install-service --------------------------------------------------


def test_service_systemd():
    unit = render_service_unit(
        "systemd",
        python="/usr/bin/python3",
        config_path="/etc/clauster/clauster.yml",
        user="clauster",
    )
    assert "[Service]" in unit and "ExecStart=/usr/bin/python3 -m clauster run" in unit
    assert "User=clauster" in unit and "Restart=on-failure" in unit
    # KillMode=process so detached pty (true-resume) bridges survive a restart
    # instead of being reaped with the service cgroup (the default control-group).
    assert "KillMode=process" in unit
    # #590: bake a PATH so spawned bridges (which inherit it via child_env) resolve
    # ~/.local/bin tools; comment points operators at the path_append / env knobs. The
    # assignment is quoted so a space in the home dir can't truncate the value.
    assert 'Environment="PATH=' in unit
    assert "/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin" in unit
    assert "claude.path_append" in unit


def test_service_launchd():
    unit = render_service_unit(
        "launchd", python="/usr/bin/python3", config_path="/etc/clauster/clauster.yml"
    )
    assert "<plist" in unit and "org.clauster.daemon" in unit and "RunAtLoad" in unit
    # #590: the EnvironmentVariables dict carries a PATH so bridges resolve ~/.local/bin.
    assert "<key>PATH</key>" in unit
    assert "/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin" in unit


def test_service_path_falls_back_to_home_for_unknown_user(monkeypatch):
    # #590: rendering for a user not present on the host (e.g. created post-render)
    # falls back to <root>/<user>/.local/bin rather than failing the passwd lookup.
    # Pin the platform so the home root is deterministic across CI runners (macOS
    # would otherwise use /Users).
    monkeypatch.setattr(sys, "platform", "linux")
    unit = render_service_unit(
        "systemd", config_path="/etc/clauster/clauster.yml", user="no_such_user_zzz"
    )
    assert 'Environment="PATH=/home/no_such_user_zzz/.local/bin:' in unit


def test_service_path_fallback_uses_users_root_on_macos(monkeypatch):
    # #590: on a macOS host the home-root guess for a not-yet-created user is /Users,
    # not /home, so a rendered launchd unit points at the right ~/.local/bin. The bogus
    # username misses the passwd lookup on every runner, so the platform branch decides.
    monkeypatch.setattr(sys, "platform", "darwin")
    unit = render_service_unit(
        "launchd", config_path="/etc/clauster/clauster.yml", user="no_such_user_zzz"
    )
    assert "/Users/no_such_user_zzz/.local/bin:" in unit


@pytest.mark.skipif(sys.platform == "win32", reason="pwd is POSIX-only")
def test_service_path_uses_passwd_home_when_user_exists(monkeypatch):
    # #590: when the run-as user exists, resolve their real home via the passwd db.
    import pwd as _pwd

    fake = _pwd.struct_passwd(("svc", "x", 0, 0, "svc", "/opt/svc-home", "/bin/sh"))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: fake)
    unit = render_service_unit("systemd", config_path="/etc/clauster/clauster.yml", user="svc")
    assert 'Environment="PATH=/opt/svc-home/.local/bin:' in unit


@pytest.mark.skipif(sys.platform == "win32", reason="pwd is POSIX-only")
def test_service_systemd_path_quoted_for_space_in_home(monkeypatch):
    # #590 (greptile P2): a home dir with a space must not truncate the PATH. systemd
    # splits an unquoted Environment= value on whitespace, so the assignment is quoted.
    import pwd as _pwd

    fake = _pwd.struct_passwd(("svc", "x", 0, 0, "svc", "/home/john doe", "/bin/sh"))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: fake)
    unit = render_service_unit("systemd", config_path="/etc/clauster/clauster.yml", user="svc")
    # The whole assignment is wrapped in double quotes, keeping the space intact.
    assert 'Environment="PATH=/home/john doe/.local/bin:' in unit


def test_service_windows():
    # Without a state_dir the batch falls back to a bare `shawl` (resolved from PATH).
    unit = render_service_unit(
        "windows", python="C:\\py\\python.exe", config_path="C:\\clauster.yml"
    )
    assert '"shawl" add --name Clauster' in unit
    assert "sc config Clauster start= auto" in unit
    assert "nssm" not in unit


def test_service_windows_points_at_managed_shawl_when_state_dir_given():
    # With a state_dir, the service binPath references the managed <state_dir>/deps/bin/shawl.exe
    # that `clauster deps install shawl` places, not a bare PATH lookup.
    unit = render_service_unit(
        "windows", python="C:\\py\\python.exe", config_path="C:\\clauster.yml", state_dir="C:\\st"
    )
    assert '"C:\\st\\deps\\bin\\shawl.exe" add --name Clauster' in unit


def test_service_launchd_escapes_xml_special_chars():
    # Item-5 (#408): a path with XML-significant chars (& < >) must be escaped so the
    # plist stays well-formed (and can't be injected). Parsing both proves it's valid
    # XML and lets us assert the escaped values round-trip back to the originals.
    import xml.dom.minidom

    unit = render_service_unit(
        "launchd",
        python="/opt/py & co/python3",
        config_path="/etc/clauster/<weird>&.yml",
        workdir="/srv/a&b<c>",
    )
    # The literal special chars never appear unescaped inside the rendered document.
    assert "/opt/py & co/python3" not in unit  # the raw '&' was escaped
    assert "&amp;" in unit and "&lt;" in unit and "&gt;" in unit
    # Valid XML (would raise on a stray & / unescaped <); the escaped values
    # round-trip back to the originals when parsed. Parsing our OWN rendered output,
    # not untrusted data, so S318 (defusedxml) does not apply.
    doc = xml.dom.minidom.parseString(unit)  # noqa: S318
    strings = [n.firstChild.data for n in doc.getElementsByTagName("string") if n.firstChild]
    assert "/opt/py & co/python3" in strings
    assert "/srv/a&b<c>" in strings


def test_service_windows_rejects_quote_in_path():
    # Item-5 (#408): a double-quote is illegal in a Windows path; reject it rather
    # than let it break out of the "%s" quoting and inject extra batch tokens.
    with pytest.raises(ValueError, match="illegal double-quote"):
        render_service_unit("windows", python='C:\\p"x\\python.exe')
    with pytest.raises(ValueError, match="illegal double-quote"):
        render_service_unit("windows", python="C:\\py\\python.exe", workdir='C:\\bad"dir')


def test_service_frozen_binary_drops_module_flag(monkeypatch):
    # #587: for a frozen/standalone binary sys.executable IS clauster, so the unit
    # must invoke it directly. Prepending `-m clauster` produced `clauster -m clauster
    # run`, which clauster's own argparse rejects — the service never started.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/home/u/.local/bin/clauster")
    unit = render_service_unit("systemd", config_path="/etc/clauster/clauster.yml")
    assert "ExecStart=/home/u/.local/bin/clauster run -c /etc/clauster/clauster.yml" in unit
    assert "-m clauster" not in unit


def test_service_frozen_binary_drops_module_flag_all_kinds(monkeypatch):
    # The argv builder is shared across kinds, so launchd and windows must drop the
    # `-m clauster` prefix for a frozen binary too — not just systemd.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/clauster/clauster")
    for kind in ("systemd", "launchd", "windows"):
        unit = render_service_unit(kind, config_path="/etc/clauster/clauster.yml")
        assert "-m clauster" not in unit
        assert "/opt/clauster/clauster" in unit


def test_service_console_script_drops_module_flag(monkeypatch):
    # #587: a `clauster` console script on PATH (uv tool / pipx / pip) is a stable
    # entry point — invoke it directly rather than `<venv-python> -m clauster`, across
    # all three renderers. The absolute-path guard uses the *host's* path rules, so
    # pick a path absolute on this host (a POSIX `/path` is not absolute on Windows).
    script = (
        "C:\\Tools\\clauster.exe"
        if sys.platform.startswith("win")
        else "/home/u/.local/bin/clauster"
    )
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr("shutil.which", lambda name: script)
    for kind in ("systemd", "launchd", "windows"):
        unit = render_service_unit(kind, config_path="/etc/clauster/clauster.yml")
        assert script in unit
        assert "-m clauster" not in unit


def test_service_interpreter_fallback_keeps_module_flag(monkeypatch):
    # Dev / `python -m clauster`: no frozen binary and no console script on PATH, so
    # the bare interpreter still needs the `-m clauster` module form. The literal
    # `-m clauster` substring is systemd-specific (space-joined argv); for every kind
    # the interpreter must be the launch token rather than a direct clauster call.
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr("shutil.which", lambda name: None)
    units = {
        kind: render_service_unit(kind, config_path="/etc/clauster/clauster.yml")
        for kind in ("systemd", "launchd", "windows")
    }
    for unit in units.values():
        assert "/usr/bin/python3" in unit
    assert "ExecStart=/usr/bin/python3 -m clauster run -c" in units["systemd"]


def test_service_frozen_wins_over_console_script(monkeypatch):
    # #587: the frozen binary is the authoritative running clauster — it must take
    # precedence over any (possibly different) `clauster` found on PATH.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/clauster/clauster")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/clauster")
    unit = render_service_unit("systemd", config_path="/etc/clauster/clauster.yml")
    assert "ExecStart=/opt/clauster/clauster run -c" in unit
    assert "/usr/bin/clauster" not in unit


def test_service_relative_console_script_falls_back_to_interpreter(monkeypatch):
    # A relative `which` result (PATH contains a relative entry) would emit a
    # relative ExecStart the service manager rejects — fall back to `-m clauster`.
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr("shutil.which", lambda name: "bin/clauster")
    unit = render_service_unit("systemd", config_path="/etc/clauster/clauster.yml")
    assert "ExecStart=/usr/bin/python3 -m clauster run -c" in unit


def test_service_launch_command_branches(monkeypatch):
    # Branch selection lives in this kind-agnostic helper; the rendered unit for
    # every service kind flows from the (exe, args) it returns. Asserting the tuple
    # directly is platform-robust (no per-kind/host string-format coupling).
    from clauster.ops import _service_launch_command

    # Explicit interpreter override → module form (back-compat).
    assert _service_launch_command("/usr/bin/python3") == ("/usr/bin/python3", ["-m", "clauster"])

    # Frozen binary → sys.executable directly, no module prefix.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/clauster/clauster")
    assert _service_launch_command(None) == ("/opt/clauster/clauster", [])

    # Console script resolvable + absolute (host rules) → invoke it directly.
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    abs_script = (
        "C:\\Tools\\clauster.exe" if sys.platform.startswith("win") else "/usr/local/bin/clauster"
    )
    monkeypatch.setattr("shutil.which", lambda name: abs_script)
    assert _service_launch_command(None) == (abs_script, [])

    # Relative `which` result → rejected; fall back to the interpreter module form.
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr("shutil.which", lambda name: "bin/clauster")
    assert _service_launch_command(None) == ("/usr/bin/python3", ["-m", "clauster"])

    # No console script at all → interpreter module form.
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert _service_launch_command(None) == ("/usr/bin/python3", ["-m", "clauster"])


def test_service_unknown_kind():
    with pytest.raises(ValueError):
        render_service_unit("upstart")


def test_default_service_path_per_kind():
    from clauster.ops import default_service_path

    assert default_service_path("systemd") == Path("/etc/systemd/system/clauster.service")
    assert default_service_path("launchd").name == "org.clauster.daemon.plist"
    assert default_service_path("windows").name == "install-clauster-service.bat"


def test_default_service_path_unknown_kind():
    from clauster.ops import default_service_path

    with pytest.raises(ValueError):
        default_service_path("upstart")


# ----- audited coverage gaps (2026-07 audit) -----------------------------


def test_repo_freshness_git_invocation_failure_warns(tmp_path, monkeypatch):
    # ops.py 211-212: a git invocation that fails outright (OSError) must degrade to a
    # WARN with the reason surfaced — never crash doctor or silently claim freshness.
    (tmp_path / ".git").mkdir()

    def _boom(*a, **k):
        raise OSError("git exploded")

    monkeypatch.setattr("clauster.ops.subprocess.run", _boom)
    c = _check_repo_freshness(tmp_path)
    assert c is not None and c.status == WARN
    assert "git freshness check failed" in c.detail and "git exploded" in c.detail


def test_repo_freshness_garbled_counts_still_ok(tmp_path, monkeypatch):
    # ops.py 218-219: rev-list output that isn't two ints parses to a plain
    # "source checkout" OK — an odd git build must not fail the whole doctor run.
    (tmp_path / ".git").mkdir()
    _fake_git(monkeypatch, returncode=0, stdout="not-a-count\n")
    c = _check_repo_freshness(tmp_path)
    assert c is not None and c.status == OK and c.detail == "source checkout"


def test_doctor_skips_freshness_check_for_installed_package(write_config, tmp_path, monkeypatch):
    # ops.py 149->153: a PyPI/Docker install (no source checkout) contributes no
    # "version" freshness check at all — the doctor list simply omits it.
    monkeypatch.setattr("clauster.ops._check_repo_freshness", lambda: None)
    by = {c.name: c for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}
    assert "version" not in by


def test_check_port_probe_oserror_treated_as_free(monkeypatch):
    # ops.py 367-371: a socket-layer OSError during the probe means "can't tell",
    # which the check treats as free (OK) — a broken loopback must not FAIL doctor.
    class _BoomSocket:
        def __init__(self, *a, **k) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def settimeout(self, t) -> None:
            pass

        def connect_ex(self, addr):
            raise OSError("no local sockets")

    monkeypatch.setattr("clauster.ops.socket.socket", _BoomSocket)
    c = _check_port("127.0.0.1", 7621)
    assert c.status == OK and "free" in c.detail


def test_state_dir_uncreatable_ancestor_fails(tmp_path, monkeypatch):
    # ops.py 357->359 + 359: an absent state_dir whose nearest existing ancestor is
    # not writable is a FAIL — doctor must say the dir can't even be created. Force the
    # not-writable verdict via os.access so the FAIL branch runs on every OS.
    monkeypatch.setattr("clauster.ops.os.access", lambda path, mode: False)
    c = _check_state_dir_writable(tmp_path / "a" / "b")
    assert c.status == FAIL and "can't be created" in c.detail


def test_backup_without_state_or_config_is_manifest_only(projects_root, tmp_path):
    # ops.py 404->406 + 406->408: no state_dir on disk and no source config path ->
    # the archive holds only the manifest (neither member is silently invented).
    from clauster.config import ClausterConfig

    config = ClausterConfig(projects_root=projects_root, state_dir=tmp_path / "never-created")
    assert config.source_path is None  # built programmatically, not loaded from a file
    out = tmp_path / "out"
    out.mkdir()
    archive = make_backup(config, out)
    with tarfile.open(archive, "r:gz") as tar:
        assert tar.getnames() == ["manifest.json"]

    # ops.py 525->531: restoring that archive is an explicit no-op result, and the
    # absent state member must not conjure a state_dir on disk.
    result = restore_backup(archive, state_dir=tmp_path / "st", config_out=tmp_path / "c.yml")
    assert result == {"state_files": 0, "config": None}
    assert not (tmp_path / "st").exists()
    assert not (tmp_path / "c.yml").exists()


def test_restore_empty_config_dir_leaves_config_none(tmp_path):
    # ops.py 534->538: an archive with a config/ directory member but no config file
    # in it restores nothing and reports config: None (not a crash or a bogus path).
    arch = tmp_path / "a.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        d = tarfile.TarInfo("config")
        d.type = tarfile.DIRTYPE
        tar.addfile(d)
    result = restore_backup(arch, state_dir=tmp_path / "st", config_out=tmp_path / "c.yml")
    assert result == {"state_files": 0, "config": None}
    assert not (tmp_path / "c.yml").exists()


@needs_symlink
def test_safe_extract_refuses_member_escaping_through_dest_symlink(tmp_path):
    # ops.py 433-434: a member whose parts are clean (no '..', not absolute) can still
    # RESOLVE outside the destination through a pre-existing symlink inside it. The
    # resolve()-based guard is the second traversal layer and must refuse — this is
    # the classic tar symlink-escape that the parts check alone cannot catch.
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "link").symlink_to(outside)
    arch = tmp_path / "evil.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo("link/evil.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="escapes destination"):
        _safe_extract_tar(arch, dest)
    assert not (outside / "evil.txt").exists()  # nothing landed outside dest


def test_safe_extract_refuses_member_resolving_outside_dest(tmp_path, monkeypatch):
    # ops.py 528: the resolve()-based containment guard rejects a member whose parts are
    # clean (no '..', not absolute) but whose RESOLVED target lands outside dest. The
    # symlink test above proves this on a real FS (POSIX-only via needs_symlink); this
    # forces the same resolved-escape via monkeypatch so line 528 runs on every OS.
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "outside"
    arch = tmp_path / "evil.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo("evil.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    real_resolve = Path.resolve

    def fake_resolve(self, *args, **kwargs):
        if self.name == "evil.txt":  # the joined (dest / rel) target
            return outside / "evil.txt"
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="escapes destination"):
        _safe_extract_tar(arch, dest)
    assert not (outside / "evil.txt").exists()  # nothing landed outside dest


def test_safe_extract_skips_member_without_file_object(tmp_path, monkeypatch):
    # ops.py 440-441: extractfile() returning None for an isfile() member (a weird /
    # truncated archive entry) is skipped, never dereferenced — no file is written
    # and extraction continues instead of crashing on the None.
    arch = tmp_path / "odd.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        data = b"hi"
        info = tarfile.TarInfo("state/ghost.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda self, member: None)
    dest = tmp_path / "out"
    dest.mkdir()
    _safe_extract_tar(arch, dest)
    assert not (dest / "state" / "ghost.txt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX execute-bit semantics")
def test_safe_extract_never_grants_execute_bit(tmp_path):
    # A restore archive is untrusted: _safe_extract_tar must NOT carry an archived member's
    # mode onto disk. If it did, a crafted backup could set the execute bit on e.g.
    # state/deps/bin/claustrum and — since deps.installed_binary_path gates only on
    # is_file(), not os.access(X_OK) — get a planted native binary executed by the next
    # daemon spawn (execve requires the exec bit). Extraction writes via open(..., "wb") at
    # the umask default, which never sets an execute bit, so an archived 0755 member lands
    # non-executable regardless of the ambient umask.
    arch = tmp_path / "evil.tar.gz"
    with tarfile.open(arch, "w:gz") as tar:
        data = b"#!/bin/sh\necho pwned\n"
        info = tarfile.TarInfo("state/deps/bin/claustrum")
        info.size = len(data)
        info.mode = 0o755  # attacker-set executable bit in the archive
        tar.addfile(info, io.BytesIO(data))
    dest = tmp_path / "out"
    dest.mkdir()
    _safe_extract_tar(arch, dest)
    planted = dest / "state" / "deps" / "bin" / "claustrum"
    assert planted.is_file()
    assert not (planted.stat().st_mode & 0o111)  # no user/group/other execute bits


def test_restore_rolls_back_when_swap_fails(write_config, tmp_path, monkeypatch):
    # ops.py 484-488: when the staged->live rename fails mid-swap (old dir already
    # moved aside), the old state_dir must be moved BACK and the staged copy removed —
    # a failed forced restore leaves the pre-restore state intact, never half-gone.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    dest = tmp_path / "live"
    dest.mkdir()
    (dest / "keepme.json").write_text("precious")

    real_replace = os.replace

    def _fail_swap_in(src, dst, *a, **k):
        # Fail ONLY the staged->live swap; the move-aside and the rollback (whose
        # source ends in ".old") must still work or the test would mask the recovery.
        if Path(dst) == dest and not Path(src).name.endswith(".old"):
            raise OSError("simulated: rename failed mid-swap")
        return real_replace(src, dst, *a, **k)

    import clauster.ops as ops

    monkeypatch.setattr(ops.os, "replace", _fail_swap_in)
    with pytest.raises(OSError, match="mid-swap"):
        restore_backup(archive, state_dir=dest, force=True)

    assert (dest / "keepme.json").read_text() == "precious"  # old dir rolled back
    assert not (dest / "state.json").exists()  # nothing half-applied
    assert not list(tmp_path.glob(".live.restore-*"))  # staged + aside dirs cleaned up


def test_restore_swap_failure_into_fresh_dest_cleans_staging(write_config, tmp_path, monkeypatch):
    # ops.py 485->487: the same swap failure when the destination did NOT pre-exist
    # (moved_old False) — there is nothing to roll back, but the staged copy must
    # still be removed and the error re-raised; the dest stays absent, never partial.
    config = load_config(_cfg_file(write_config, tmp_path))
    _seed_state(config.state_dir)
    archive = make_backup(config, tmp_path / "out")
    dest = tmp_path / "fresh"  # intentionally never created

    real_replace = os.replace

    def _fail_swap_in(src, dst, *a, **k):
        if Path(dst) == dest and not Path(src).name.endswith(".old"):
            raise OSError("simulated: rename failed mid-swap")
        return real_replace(src, dst, *a, **k)

    import clauster.ops as ops

    monkeypatch.setattr(ops.os, "replace", _fail_swap_in)
    with pytest.raises(OSError, match="mid-swap"):
        restore_backup(archive, state_dir=dest)

    assert not dest.exists()  # never half-created
    assert not list(tmp_path.glob(".fresh.restore-*"))  # staged dir cleaned up


def _bin_cfg(tmp_path, *, claustrum_enabled=False, claustrum_binary=None, transport="claustrum"):
    """Minimal config stand-in for _check_binary_deps: state_dir + a real claustrum sub-config.

    Uses a real ``ClaustrumConfig`` (not a bare namespace) so the binary resolver can read
    ``claustrum.binary`` and its pydantic default (#1013). ``uses_claustrum`` mirrors the
    real property (TASK-611.4): claustrum runs hosted sessions only when selected.
    """
    from types import SimpleNamespace

    from clauster.config import ClaustrumConfig

    claustrum = (
        ClaustrumConfig(enabled=claustrum_enabled, binary=claustrum_binary)
        if claustrum_binary is not None
        else ClaustrumConfig(enabled=claustrum_enabled)
    )
    return SimpleNamespace(
        state_dir=tmp_path,
        claustrum=claustrum,
        uses_claustrum=transport == "claustrum" and claustrum.enabled,
    )


def test_check_binary_deps_warns_when_shawl_missing(monkeypatch, tmp_path):
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    monkeypatch.setattr(ops.shutil, "which", lambda name: None)  # not on PATH, not in managed dir
    by = {c.name: c for c in ops._check_binary_deps(_bin_cfg(tmp_path))}
    assert by["binary:shawl"].status == WARN
    assert "clauster deps install shawl" in by["binary:shawl"].detail


def test_check_binary_deps_ok_via_managed_dir(monkeypatch, tmp_path):
    from clauster import deps, ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    monkeypatch.setattr(ops.shutil, "which", lambda name: None)
    exe = deps.managed_bin_dir(tmp_path) / "shawl.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    by = {c.name: c for c in ops._check_binary_deps(_bin_cfg(tmp_path))}
    assert by["binary:shawl"].status == OK


def test_check_binary_deps_ok_via_path(monkeypatch, tmp_path):
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    monkeypatch.setattr(ops.shutil, "which", lambda name: "/usr/bin/shawl")
    by = {c.name: c for c in ops._check_binary_deps(_bin_cfg(tmp_path))}
    assert by["binary:shawl"].status == OK


def test_check_binary_deps_skips_off_platform(monkeypatch, tmp_path):
    from clauster import ops

    # shawl is win32-only; claustrum is gated OFF here, so a linux host with the channel
    # disabled reports no managed-binary checks.
    monkeypatch.setattr(ops.deps.sys, "platform", "linux")
    assert ops._check_binary_deps(_bin_cfg(tmp_path)) == []


def test_check_binary_deps_claustrum_gated_on_enabled(monkeypatch, tmp_path):
    from clauster import ops

    # Direct Session channel OFF -> claustrum is not surfaced even on a supported platform.
    monkeypatch.setattr(ops.deps.sys, "platform", "linux")
    monkeypatch.setattr(ops.deps.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(ops.shutil, "which", lambda name: None)
    assert not [
        c for c in ops._check_binary_deps(_bin_cfg(tmp_path)) if c.name == "binary:claustrum"
    ]
    # Channel ON + binary absent -> a WARN nudging `deps install claustrum`.
    by = {c.name: c for c in ops._check_binary_deps(_bin_cfg(tmp_path, claustrum_enabled=True))}
    assert by["binary:claustrum"].status == WARN
    assert "clauster deps install claustrum" in by["binary:claustrum"].detail


def test_check_binary_deps_honors_configured_claustrum_binary(monkeypatch, tmp_path):
    from clauster import ops

    # #1013 Bug 1: a configured claustrum.binary (the documented minimal-PATH workaround —
    # an absolute path off PATH and outside the managed dir) must read as AVAILABLE, not a
    # false "unavailable". Preflight/doctor now resolve the same way the daemon spawns.
    monkeypatch.setattr(ops.deps.sys, "platform", "linux")
    monkeypatch.setattr(ops.deps.platform, "machine", lambda: "x86_64")
    # PATH resolves ONLY the operator's absolute path; nothing in the managed dir.
    monkeypatch.setattr(
        ops.shutil,
        "which",
        lambda name: "/home/op/go/bin/claustrum" if name.startswith("/") else None,
    )
    # A resolved claustrum is version-probed (#1013 Bug 3-4); stub a current version so this
    # test stays about presence resolution (Bug 1), not the floor.
    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: deps.claustrum_pinned_version())
    cfg = _bin_cfg(tmp_path, claustrum_enabled=True, claustrum_binary="/home/op/go/bin/claustrum")
    by = {c.name: c for c in ops._check_binary_deps(cfg)}
    assert by["binary:claustrum"].status == OK
    assert "available" in by["binary:claustrum"].detail


# ----- claustrum version floor + shadowing (#1013 Bug 3-5) ---------------


def _stub_run(stdout):
    from types import SimpleNamespace

    return lambda *a, **k: SimpleNamespace(stdout=stdout)


def test_claustrum_version_parses_program_prefixed_output(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops.subprocess, "run", _stub_run("claustrum v1.7.1 (built 2026-01-01)\n"))
    assert ops._claustrum_version("/x/claustrum") == "v1.7.1"


def test_claustrum_version_tolerates_unstamped_dev_build(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(
        ops.subprocess, "run", _stub_run("claustrum claustrum-dev (built unknown)\n")
    )
    assert ops._claustrum_version("/x/claustrum") == "claustrum-dev"


def test_claustrum_version_tolerates_bare_version(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops.subprocess, "run", _stub_run("v1.8.0\n"))
    assert ops._claustrum_version("/x/claustrum") == "v1.8.0"


def test_claustrum_version_empty_output_returns_empty(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops.subprocess, "run", _stub_run("\n"))
    assert ops._claustrum_version("/x/claustrum") == ""


def test_check_claustrum_version_ok_at_or_above_floor(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "v9.9.9")
    c = ops._check_claustrum_version("/x/claustrum")
    assert c.status == OK and "v9.9.9" in c.detail


def test_check_claustrum_version_warns_below_floor(monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "v0.0.1")
    c = ops._check_claustrum_version("/x/claustrum")
    assert c.status == WARN and "could not confirm" in c.detail


def test_check_claustrum_version_warns_on_unstamped_dev(monkeypatch):
    # The maintainer's own dogfood runs an unstamped `claustrum-dev`: advisory WARN, never FAIL.
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "claustrum-dev")
    c = ops._check_claustrum_version("/x/claustrum")
    assert c.status == WARN and "claustrum-dev" in c.detail


def test_check_claustrum_version_warns_on_probe_error(monkeypatch):
    from clauster import ops

    def _boom(binary):
        raise subprocess.SubprocessError("boom")

    monkeypatch.setattr(ops, "_claustrum_version", _boom)
    c = ops._check_claustrum_version("/x/claustrum")
    assert c.status == WARN and "version" in c.detail.lower()


# ----- Go buildinfo fallback for the claustrum version (#1087) -----------
#
# Fixtures are crafted bytes, not a real Go toolchain: the blob layout is a stable published
# format, and a build-time dependency on `go` would make these tests unrunnable in CI.

_MOD_SENTINEL_START = bytes.fromhex("3077af0c9274080241e1c107e6d618e6")
_MOD_SENTINEL_END = bytes.fromhex("f932433186182072008242104116d8f2")


def _uvarint(n):
    out = bytearray()
    while True:
        chunk = n & 0x7F
        n >>= 7
        out.append(chunk | 0x80 if n else chunk)
        if not n:
            return bytes(out)


_DEFAULT_MOD_LINES = (
    "path\tgithub.com/schubydoo/claustrum",
    "mod\tgithub.com/schubydoo/claustrum\tv1.3.1\t",
    "build\t-buildmode=exe",
)


def _go_binary(
    tmp_path,
    lines=_DEFAULT_MOD_LINES,
    *,
    name="claustrum",
    flags=0x02,
    toolchain=b"go1.26.7",
    lead=b"\x7fELF" + b"\x00" * 512,
    framed=True,
    truncate=None,
):
    """Write a fake Go executable carrying a buildinfo blob and return its path as a str."""
    body = ("\n".join(lines) + "\n").encode() if lines else b""
    table = _MOD_SENTINEL_START + body + _MOD_SENTINEL_END if framed else body
    header = b"\xff Go buildinf:" + bytes([8, flags]) + b"\x00" * 16
    blob = header + _uvarint(len(toolchain)) + toolchain + _uvarint(len(table)) + table
    raw = lead + blob + b"\x00" * 32
    path = tmp_path / name
    path.write_bytes(raw if truncate is None else raw[:truncate])
    return str(path)


def test_go_main_module_reads_module_path_and_version(tmp_path):
    from clauster import ops

    assert ops._go_main_module(_go_binary(tmp_path)) == (
        "github.com/schubydoo/claustrum",
        "v1.3.1",
    )


def test_claustrum_embedded_version_reads_go_buildinfo(tmp_path):
    from clauster import ops

    assert ops._claustrum_embedded_version(_go_binary(tmp_path)) == "v1.3.1"


def test_claustrum_embedded_version_finds_magic_straddling_a_scan_chunk(tmp_path, monkeypatch):
    # The chunked scan carries a magic-sized overlap; shrink the chunk so the blob spans one.
    from clauster import ops

    monkeypatch.setattr(ops, "_GO_BUILDINFO_SCAN_CHUNK", 16)
    assert ops._claustrum_embedded_version(_go_binary(tmp_path)) == "v1.3.1"


def test_claustrum_embedded_version_none_for_non_go_file(tmp_path):
    from clauster import ops

    plain = tmp_path / "claustrum"
    plain.write_bytes(b"\x7fELF" + b"\x11" * 4096)
    assert ops._claustrum_embedded_version(str(plain)) is None


def test_claustrum_embedded_version_none_for_missing_or_non_regular_path(tmp_path):
    # A directory stands in for the class doctor must never block on (device/FIFO/absent).
    from clauster import ops

    assert ops._claustrum_embedded_version(str(tmp_path / "nope")) is None
    assert ops._claustrum_embedded_version(str(tmp_path)) is None


def test_claustrum_embedded_version_none_for_pre_go118_pointer_layout(tmp_path):
    from clauster import ops

    assert ops._claustrum_embedded_version(_go_binary(tmp_path, flags=0x00)) is None


def test_claustrum_embedded_version_none_for_unframed_module_table(tmp_path):
    from clauster import ops

    assert ops._claustrum_embedded_version(_go_binary(tmp_path, framed=False)) is None


def test_claustrum_embedded_version_none_when_module_body_lacks_trailing_newline(tmp_path):
    from clauster import ops

    body = b"mod\tgithub.com/schubydoo/claustrum\tv1.3.1\t" + b"x" * 8
    table = _MOD_SENTINEL_START + body + _MOD_SENTINEL_END
    header = b"\xff Go buildinf:" + bytes([8, 0x02]) + b"\x00" * 16
    blob = header + _uvarint(8) + b"go1.26.7" + _uvarint(len(table)) + table
    path = tmp_path / "claustrum"
    path.write_bytes(blob)
    assert ops._claustrum_embedded_version(str(path)) is None


def test_claustrum_embedded_version_none_for_truncated_blob(tmp_path):
    from clauster import ops

    full = _go_binary(tmp_path, name="full")
    truncated = _go_binary(tmp_path, truncate=len(Path(full).read_bytes()) - 40)
    assert ops._claustrum_embedded_version(truncated) is None


def test_claustrum_embedded_version_none_for_runaway_varint(tmp_path):
    from clauster import ops

    header = b"\xff Go buildinf:" + bytes([8, 0x02]) + b"\x00" * 16
    path = tmp_path / "claustrum"
    path.write_bytes(header + b"\xff" * 64)
    assert ops._claustrum_embedded_version(str(path)) is None


def test_claustrum_embedded_version_none_for_a_different_go_program(tmp_path):
    # A mis-configured claustrum.binary pointing at some other Go tool must read as unknown,
    # never as that tool's version dressed up as claustrum's.
    from clauster import ops

    other = _go_binary(tmp_path, ("mod\tgithub.com/cli/cli/v2\tv2.98.0\t",))
    assert ops._go_main_module(other) == ("github.com/cli/cli/v2", "v2.98.0")
    assert ops._claustrum_embedded_version(other) is None


def test_claustrum_embedded_version_none_for_devel_source_build(tmp_path):
    from clauster import ops

    devel = _go_binary(tmp_path, ("mod\tgithub.com/schubydoo/claustrum\t(devel)\t",))
    assert ops._claustrum_embedded_version(devel) is None


@pytest.mark.parametrize(
    "version",
    [
        # A pseudo-version denotes a COMMIT, not a release — v1.9.0-0.<ts>-<hash> is a
        # commit BEFORE the v1.9.0 release. Not an answer.
        "v1.9.0-0.20260828023803-f0b3a9c00742",
        "v1.9.1-0.20260828023803-f0b3a9c00742",
        "v1.9.0-rc.1",  # any prerelease: same class
        "v1.9",  # not a full release triple
        "v1.9.0.4",  # not a semver release shape either
    ],
)
def test_claustrum_embedded_version_none_for_non_release_versions(tmp_path, version):
    from clauster import ops

    binary = _go_binary(tmp_path, (f"mod\tgithub.com/schubydoo/claustrum\t{version}\t",))
    assert ops._claustrum_embedded_version(binary) is None


def test_claustrum_embedded_version_none_when_module_table_has_no_mod_line(tmp_path):
    from clauster import ops

    no_mod = _go_binary(tmp_path, ("build\t-buildmode=exe",))
    assert ops._claustrum_embedded_version(no_mod) is None


def test_check_claustrum_version_names_the_release_behind_a_dev_stamp(tmp_path, monkeypatch):
    # The #1087 headline case: `go install` leaves the dev sentinel, and buildinfo turns
    # "unstamped/dev or older build" into a definite "v1.3.1 is below the floor".
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "claustrum-dev")
    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.7.1")
    c = ops._check_claustrum_version(_go_binary(tmp_path))
    assert c.status == WARN
    assert "v1.3.1 < required v1.7.1" in c.detail
    assert "buildinfo" in c.detail and "claustrum-dev" in c.detail
    assert "could not confirm" not in c.detail


def test_check_claustrum_version_ok_when_buildinfo_clears_the_floor(tmp_path, monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "claustrum-dev")
    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.0.0")
    c = ops._check_claustrum_version(_go_binary(tmp_path))
    assert c.status == OK and "v1.3.1 available (>= v1.0.0)" in c.detail
    assert "buildinfo" in c.detail


def test_check_claustrum_version_falls_back_to_buildinfo_when_probe_errors(tmp_path, monkeypatch):
    from clauster import ops

    def _boom(binary):
        raise OSError("no such file")

    monkeypatch.setattr(ops, "_claustrum_version", _boom)
    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.7.1")
    c = ops._check_claustrum_version(_go_binary(tmp_path))
    assert c.status == WARN and "v1.3.1 < required v1.7.1" in c.detail
    assert "reports nothing" in c.detail


def test_check_claustrum_version_keeps_the_old_advisory_without_buildinfo(tmp_path, monkeypatch):
    # No readable buildinfo -> the pre-#1087 shrug is still what an operator sees.
    from clauster import ops

    plain = tmp_path / "claustrum"
    plain.write_bytes(b"not a go binary")
    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: "claustrum-dev")
    c = ops._check_claustrum_version(str(plain))
    assert c.status == WARN and "could not confirm" in c.detail


_SHA_STAMPS = ["f0b3a9c00742d1e5a7b86c2f9e3d4a1b0c5e6f78", "f0b3a9c", "1234567"]


@pytest.mark.parametrize("stamp", _SHA_STAMPS)
def test_check_claustrum_version_warns_on_a_sha_stamp_without_buildinfo(
    tmp_path, monkeypatch, stamp
):
    # #1304: a local build whose `--version` is a bare commit SHA used to parse into a huge
    # integer and report OK against any floor. It is now the advisory "could not confirm".
    from clauster import ops

    plain = tmp_path / "claustrum"
    plain.write_bytes(b"not a go binary")
    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: stamp)
    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.7.1")
    c = ops._check_claustrum_version(str(plain))
    assert c.status == WARN
    assert "could not confirm >= v1.7.1" in c.detail and stamp in c.detail


@pytest.mark.parametrize("stamp", _SHA_STAMPS)
def test_check_claustrum_version_routes_a_sha_stamp_to_buildinfo(tmp_path, monkeypatch, stamp):
    # The fallback now runs for a SHA stamp, since the probe no longer "succeeds" on it.
    from clauster import ops

    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: stamp)
    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.7.1")
    below = ops._check_claustrum_version(_go_binary(tmp_path))
    assert below.status == WARN and "v1.3.1 < required v1.7.1" in below.detail
    assert f"`--version` reports {stamp}" in below.detail

    monkeypatch.setattr(ops.deps, "claustrum_pinned_version", lambda: "v1.0.0")
    above = ops._check_claustrum_version(_go_binary(tmp_path))
    assert above.status == OK and "v1.3.1 available (>= v1.0.0)" in above.detail
    assert "buildinfo" in above.detail


def _managed_shawl(tmp_path):
    """Create a managed shawl.exe under <tmp_path>/deps/bin and return its Path."""
    from clauster import ops

    exe = ops.deps.managed_bin_dir(tmp_path) / "shawl.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    return exe


def test_managed_shadow_check_warns_when_managed_shadowed(tmp_path, monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")  # shawl resolves on win32
    _managed_shawl(tmp_path)
    # A genuinely different executable (own inode) wins resolution.
    other = tmp_path / "elsewhere" / "shawl.exe"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"y")
    c = ops._managed_shadow_check("shawl", "Shawl", _bin_cfg(tmp_path), str(other))
    assert c is not None and c.status == WARN and "shadowed" in c.detail


def test_managed_shadow_check_none_when_resolved_is_managed(tmp_path, monkeypatch):
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    exe = _managed_shawl(tmp_path)
    assert ops._managed_shadow_check("shawl", "Shawl", _bin_cfg(tmp_path), str(exe)) is None


@needs_symlink
def test_managed_shadow_check_no_false_warning_via_symlink(tmp_path, monkeypatch):
    # #1013 Bug 5 review: a symlink / alternate spelling of the SAME file must not warn (compare
    # inode identity, not path strings).
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    exe = _managed_shawl(tmp_path)
    link = tmp_path / "link-to-shawl.exe"
    link.symlink_to(exe)
    assert ops._managed_shadow_check("shawl", "Shawl", _bin_cfg(tmp_path), str(link)) is None


def test_managed_shadow_check_none_when_resolved_unstattable(tmp_path, monkeypatch):
    # A racing removal (resolved path gone) can't confirm a shadow -> stay silent, don't nag.
    from clauster import ops

    monkeypatch.setattr(ops.deps.sys, "platform", "win32")
    _managed_shawl(tmp_path)
    assert (
        ops._managed_shadow_check("shawl", "Shawl", _bin_cfg(tmp_path), "/no/such/shawl") is None
    )


def test_managed_shadow_check_none_when_no_managed(tmp_path):
    from clauster import ops

    assert (
        ops._managed_shadow_check("shawl", "Shawl", _bin_cfg(tmp_path), "/usr/bin/shawl") is None
    )


def test_check_binary_deps_surfaces_claustrum_shadow(monkeypatch, tmp_path):
    from clauster import ops

    # managed claustrum installed, but PATH resolves a DIFFERENT binary -> OK version row + a
    # shadow WARN row (#1013 Bug 5).
    monkeypatch.setattr(ops.deps.sys, "platform", "linux")
    monkeypatch.setattr(ops.deps.platform, "machine", lambda: "x86_64")
    managed = ops.deps.managed_bin_dir(tmp_path) / "claustrum"
    managed.parent.mkdir(parents=True)
    managed.write_bytes(b"x")
    other = tmp_path / "elsewhere" / "claustrum"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"y")
    monkeypatch.setattr(ops.shutil, "which", lambda name: str(other))
    monkeypatch.setattr(ops, "_claustrum_version", lambda binary: deps.claustrum_pinned_version())
    by = {c.name: c for c in ops._check_binary_deps(_bin_cfg(tmp_path, claustrum_enabled=True))}
    assert by["binary:claustrum"].status == OK
    assert by["binary:claustrum:shadow"].status == WARN
    assert "shadowed" in by["binary:claustrum:shadow"].detail


def test_run_doctor_reports_malformed_yaml_instead_of_raising(tmp_path):
    # doctor is the one command whose whole job is diagnosing a broken config, and it was
    # the command that tracebacked on the most common way to break one — `yaml.YAMLError`
    # is not a `ValueError`, so it missed the catch entirely.
    bad = tmp_path / "clauster.yml"
    bad.write_text('claude:\n  binary: "unclosed\n  - [\n')

    checks, ok = ops_mod.run_doctor(str(bad), check_port=False)

    assert ok is False
    config_check = next(c for c in checks if c.name == "config")
    assert config_check.status == ops_mod.FAIL
    assert "YAML" in config_check.detail


def test_windows_service_commands_rejects_a_quoted_config_path(tmp_path):
    # The docstring promised "any interpolated path is rejected here too", but the loop
    # covered shawl/exe/workdir and skipped `cfg`. The paired `.bat` renderer DID validate
    # it, so the two forms the code calls identical disagreed on the same input.
    with pytest.raises(ValueError):
        ops_mod.windows_service_commands(
            python=sys.executable,
            config_path='C:\\bad"path\\clauster.yml',
            workdir=str(tmp_path),
            state_dir=str(tmp_path),
        )


def test_windows_service_commands_still_builds_for_a_clean_config_path(tmp_path):
    # Control: widening the validation must not reject the ordinary case. `cmd_args` also
    # carries "run" and "-c", so a too-eager check would break every install.
    cmds = ops_mod.windows_service_commands(
        python=sys.executable,
        config_path=str(tmp_path / "clauster.yml"),
        workdir=str(tmp_path),
        state_dir=str(tmp_path),
    )
    assert cmds and cmds[0][1] == "add"


# ----- the running server's own /healthz verdict (#1663) ----------------


def _serve_healthz(status: int, body: bytes):
    """Start a loopback HTTP server that answers every GET with ``status`` + ``body``."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize(
    ("status", "body", "expected", "fragment"),
    [
        (200, b'{"status": "ok"}', OK, "answers /healthz"),
        (
            503,
            b'{"detail": "unpacked program files are missing; restart Clauster"}',
            FAIL,
            "with 503: unpacked program files are missing; restart Clauster",
        ),
        (500, b"Internal Server Error", FAIL, "with 500"),
        (503, b'{"detail": {"not": "a string"}}', FAIL, "with 503"),
        (503, b"[" * 4000, FAIL, "with 503"),
    ],
)
def test_check_running_server_reports_the_healthz_verdict(status, body, expected, fragment):
    server = _serve_healthz(status, body)
    try:
        c = _check_running_server(server.server_address[1], cert_file=None)
    finally:
        server.shutdown()
        server.server_close()
    assert c is not None
    assert c.name == "server"
    assert c.status == expected
    assert c.detail.endswith(fragment)


def test_check_running_server_keeps_the_status_when_the_body_stalls(monkeypatch):
    # The status line is the verdict. A server that sends `503` and then never finishes
    # the body must still be a FAIL, not a dropped check.
    monkeypatch.setattr(ops_mod, "_SERVER_PROBE_TIMEOUT", 0.3)
    done = threading.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]

        def _stall() -> None:
            peer, _addr = s.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 64\r\n\r\n")
                done.wait(5)

        t = threading.Thread(target=_stall, daemon=True)
        t.start()
        try:
            c = _check_running_server(port, cert_file=None)
        finally:
            done.set()
            t.join(5)
    assert c is not None
    assert c.status == FAIL
    assert c.detail.endswith("answers /healthz with 503")


def test_check_running_server_is_silent_for_a_non_http_listener():
    # A listener that is not HTTP is not a Clauster we can read; the port check has
    # already warned about it, so no second line.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]

        def _hang_up() -> None:
            peer, _addr = s.accept()
            peer.close()

        t = threading.Thread(target=_hang_up, daemon=True)
        t.start()
        assert _check_running_server(port, cert_file=None) is None
        t.join(5)


def _serve_healthz_tls(cert: Path, key: Path):
    """Like :func:`_serve_healthz` (200), but over TLS with the given cert + key."""
    server = _serve_healthz(200, b'{"status": "ok"}')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def test_check_running_server_trusts_the_configured_certificate(tmp_path):
    # The cert names "example.test", never 127.0.0.1: the probe must still pass, because
    # it pins the configured certificate instead of comparing names.
    cert, key = generate_self_signed(tmp_path / "a", ["example.test"])
    server = _serve_healthz_tls(cert, key)
    try:
        c = _check_running_server(server.server_address[1], cert_file=cert)
    finally:
        server.shutdown()
        server.server_close()
    assert c is not None
    assert c.status == OK


def test_check_running_server_warns_on_a_different_certificate(tmp_path):
    # Verification stays ON: a listener holding any other certificate is not accepted.
    cert, key = generate_self_signed(tmp_path / "a", ["example.test"])
    other, _other_key = generate_self_signed(tmp_path / "b", ["example.test"])
    server = _serve_healthz_tls(cert, key)
    try:
        c = _check_running_server(server.server_address[1], cert_file=other)
    finally:
        server.shutdown()
        server.server_close()
    assert c is not None
    assert c.status == WARN
    assert "presents a different certificate" in c.detail


@pytest.mark.parametrize(
    "content",
    [
        None,
        "not a certificate",
        "caf\u00e9",
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n",
    ],
)
def test_check_running_server_warns_on_an_unreadable_certificate_file(tmp_path, content):
    cert_file = tmp_path / "server.crt"
    if content is not None:
        cert_file.write_text(content, encoding="utf-8")
    c = _check_running_server(1, cert_file=cert_file)
    assert c is not None
    assert c.status == WARN
    assert "is unreadable" in c.detail


def test_server_cert_file_follows_the_tls_mode(write_config, tmp_path):
    state = tmp_path / ".s"
    plain = load_config(write_config(f"state_dir: {state}\n"))
    assert _server_cert_file(plain) is None

    cert, key = generate_self_signed(tmp_path / "a", ["example.test"])
    supplied = load_config(
        write_config(
            f"state_dir: {state}\ntls:\n  cert_file: {cert.as_posix()}\n"
            f"  key_file: {key.as_posix()}\n"
        )
    )
    assert _server_cert_file(supplied) == cert

    generated = load_config(
        write_config(
            f"state_dir: {state}\ntls:\n  provision: self-signed\n  hostnames: [localhost]\n"
        )
    )
    assert _server_cert_file(generated) == state.resolve() / "tls" / "self-signed.crt"
    assert not (state / "tls").exists()  # doctor reads the path; it never creates it


def test_doctor_cli_adds_the_server_check_when_the_port_is_held(write_config, tmp_path):
    server = _serve_healthz(503, b'{"detail": "unpacked program files are missing"}')
    port = server.server_address[1]
    try:
        cfg = write_config(f"port: {port}\nstate_dir: {tmp_path / '.s'}\n")
        checks, ok = run_doctor(str(cfg))
    finally:
        server.shutdown()
        server.server_close()
    by = {c.name: c for c in checks}
    assert by["port"].status == WARN
    assert by["server"].status == FAIL
    assert ok is False


def test_doctor_cli_has_no_server_check_when_the_port_is_free(write_config, tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg = write_config(f"port: {port}\nstate_dir: {tmp_path / '.s'}\n")
    assert "server" not in {c.name for c in run_doctor(str(cfg))[0]}


# ----- doctor: an old binary's PyInstaller env in long-lived processes (issue 1708) -----

_LEAKED = {"_PYI_ARCHIVE_FILE": "/usr/local/bin/clauster", "PATH": "/usr/bin"}
_MEI_PATH = {"LD_LIBRARY_PATH": "/tmp/_MEI0042abc:/opt/lib", "PATH": "/usr/bin"}
_CLEAN = {"LD_LIBRARY_PATH": "/opt/lib", "PATH": "/usr/bin"}


@pytest.mark.parametrize(
    ("env", "carries"),
    [
        (_LEAKED, True),
        (_MEI_PATH, True),
        ({"LD_LIBRARY_PATH": "/var/tmp/_MEIx"}, True),
        (_CLEAN, False),
        ({"LD_LIBRARY_PATH": "/opt/not_MEI:/usr/lib"}, False),
        ({}, False),
    ],
)
def test_carries_bundle_env(env, carries):
    assert ops_mod._carries_bundle_env(env) is carries


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="/proc ownership is POSIX")
def test_proc_environ_tells_gone_from_unreadable(tmp_path, monkeypatch):
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "environ").write_bytes(b"_PYI_X=1\0PATH=/usr/bin\0junk\0")
    (tmp_path / "9").mkdir()
    (tmp_path / "9" / "environ").write_bytes(b"")  # a zombie / exiting process reads empty
    (tmp_path / "10").mkdir()  # the pid vanished between the stat and the read
    assert ops_mod._proc_environ(7, tmp_path) == {"_PYI_X": "1", "PATH": "/usr/bin"}
    assert ops_mod._proc_environ(8, tmp_path) == "gone"  # no such pid: it exited
    assert ops_mod._proc_environ(9, tmp_path) == "unreadable"
    assert ops_mod._proc_environ(10, tmp_path) == "gone"
    other_uid = os.getuid() + 1
    monkeypatch.setattr(ops_mod.os, "getuid", lambda: other_uid)
    assert ops_mod._proc_environ(7, tmp_path) == "unreadable"  # another user's: not read


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="/proc ownership is POSIX")
def test_proc_environ_a_permission_error_is_unreadable_not_gone(tmp_path, monkeypatch):
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "environ").write_bytes(b"PATH=/usr/bin\0")
    real_read = Path.read_bytes

    def _denied(self):
        if self.name == "environ":
            raise PermissionError(13, "Permission denied")
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", _denied)
    assert ops_mod._proc_environ(7, tmp_path) == "unreadable"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="/proc ownership is POSIX")
def test_proc_environ_esrch_mid_read_is_gone(tmp_path, monkeypatch):
    # The kernel answers ESRCH when the task dies between the lookup and the open.
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "environ").write_bytes(b"PATH=/usr/bin\0")

    def _esrch(self):
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(Path, "read_bytes", _esrch)
    assert ops_mod._proc_environ(7, tmp_path) == "gone"


def _bundle_check(monkeypatch, suspects, envs, *, platform="linux"):
    """Run the row with a fake /proc reader: ``envs`` maps pid -> env, "gone" or "unreadable"."""
    monkeypatch.setattr(ops_mod.sys, "platform", platform)
    monkeypatch.setattr(ops_mod, "_bundle_env_suspects", lambda config, projects: suspects)
    return ops_mod._check_bundle_env(None, [], read_environ=lambda pid: envs[pid])


def _assert_no_values(detail):
    for value in ("/usr/local/bin/clauster", "_MEI0042abc", "/opt/lib", "/usr/bin"):
        assert value not in detail  # names and pids only (redaction invariant)


def test_bundle_env_check_names_each_leaking_process_and_never_a_value(monkeypatch):
    suspects = [("bridge for a", 11), ("pty bridge for b", 22), ("bridge for c", 44)]
    check = _bundle_check(monkeypatch, suspects, {11: _LEAKED, 22: _MEI_PATH, 44: _CLEAN})
    assert check.status == WARN
    assert "bridge for a (pid 11)" in check.detail
    assert "pty bridge for b (pid 22)" in check.detail
    assert "pid 44" not in check.detail
    assert "restart it to drop the old binary's environment" in check.detail
    assert "could not be read" not in check.detail
    _assert_no_values(check.detail)


def test_bundle_env_check_all_readable_and_clean_is_ok(monkeypatch):
    suspects = [("bridge for a", 11), ("claustrum daemon", 33)]
    check = _bundle_check(monkeypatch, suspects, {11: _CLEAN, 33: _CLEAN})
    assert check.status == OK
    assert check.detail == "2 running process(es) have a clean environment"


def test_bundle_env_check_mixed_clean_and_unreadable_warns_and_names_the_unread(monkeypatch):
    suspects = [("bridge for a", 11), ("bridge for b", 12), ("claustrum daemon", 33)]
    check = _bundle_check(monkeypatch, suspects, {11: _CLEAN, 12: _CLEAN, 33: "unreadable"})
    assert check.status == WARN  # an unread process might be the leaking one
    assert check.detail == "2 clean, 1 could not be read: claustrum daemon (pid 33)"


def test_bundle_env_check_all_unreadable_is_not_completed(monkeypatch):
    # Invariant 1: reading nothing must never look like a pass.
    suspects = [("bridge for a", 11), ("claustrum daemon", 33)]
    check = _bundle_check(monkeypatch, suspects, {11: "unreadable", 33: "unreadable"})
    assert check.status == WARN
    assert check.detail == (
        "check not completed: could not read the environment of "
        "bridge for a (pid 11), claustrum daemon (pid 33)"
    )


def test_bundle_env_check_leaked_plus_unreadable_reports_both(monkeypatch):
    suspects = [("bridge for a", 11), ("claustrum daemon", 33)]
    check = _bundle_check(monkeypatch, suspects, {11: _LEAKED, 33: "unreadable"})
    assert check.status == WARN
    assert "old standalone binary's environment: bridge for a (pid 11)" in check.detail
    assert "could not be read: claustrum daemon (pid 33)" in check.detail
    _assert_no_values(check.detail)


def test_bundle_env_check_leaves_out_a_process_that_exited(monkeypatch):
    # A process gone since it was listed hands its environment to nobody: not a finding,
    # not a clean result, and not an unreadable one either.
    one_gone = _bundle_check(
        monkeypatch, [("bridge for a", 11), ("bridge for b", 12)], {11: _CLEAN, 12: "gone"}
    )
    assert one_gone.status == OK
    assert one_gone.detail == "1 running process(es) have a clean environment"
    all_gone = _bundle_check(monkeypatch, [("bridge for a", 11)], {11: "gone"})
    assert all_gone.status == OK and "no running bridge" in all_gone.detail


def test_bundle_env_check_ok_when_nothing_runs(monkeypatch):
    none = _bundle_check(monkeypatch, [], {})
    assert none.status == OK and "no running bridge" in none.detail


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_bundle_env_check_is_skipped_off_linux(monkeypatch, platform):
    check = _bundle_check(monkeypatch, [("bridge for a", 11)], {11: _LEAKED}, platform=platform)
    assert check.status == OK
    assert check.detail == f"not checked on {platform}: it reads Linux /proc"


def test_bundle_env_check_never_fails_doctor(monkeypatch):
    monkeypatch.setattr(ops_mod.sys, "platform", "linux")

    def _boom(config, projects):
        raise RuntimeError("sidecar dir vanished")

    monkeypatch.setattr(ops_mod, "_bundle_env_suspects", _boom)
    check = ops_mod._check_bundle_env(None, [])
    assert check.status == WARN
    assert check.detail == "could not check: RuntimeError"


def test_bundle_env_suspects_lists_each_live_tracked_process_and_nothing_else(
    write_config, tmp_path, monkeypatch
):
    # Every conjunct of every identity gate has a case that fails ONLY that conjunct.
    # A short mkdtemp state_dir, as test_claustrum_daemon's `make_daemon` does: the derived
    # AF_UNIX socket path must stay under the kernel limit, and macOS's tmp_path does not.
    import shutil
    import tempfile

    short_state = Path(tempfile.mkdtemp(prefix="cld-"))
    config = load_config(
        str(
            write_config(
                f"state_dir: {short_state}\nhosted:\n  transport: claustrum\n"
                "claustrum:\n  enabled: true\n"
            )
        )
    )
    try:
        _assert_bundle_env_suspects(config, tmp_path, monkeypatch)
    finally:
        shutil.rmtree(short_state, ignore_errors=True)


def _assert_bundle_env_suspects(config, tmp_path, monkeypatch):
    import types

    from clauster import pointers, procutil, pty_keeper, supervisor
    from clauster.claustrum_daemon import ClaustrumDaemon
    from clauster.models import Project, TrustState

    projects = [
        Project(name=n, path=Path(f"/p/{n}"), trust_state=TrustState.TRUSTED)
        for n in ("std", "idle", "stale")
    ]
    ptrs = {
        "std": types.SimpleNamespace(pid=101, proc_start="5"),
        "stale": types.SimpleNamespace(pid=102, proc_start="5"),  # pointer, but not live
    }
    monkeypatch.setattr(pointers, "pointer_for_project", lambda path: ptrs.get(path.name))
    monkeypatch.setattr(procutil, "is_live_standard_bridge", lambda pid, start: pid == 101)

    def _keeper(name, *, alive, bridge_pid):
        return types.SimpleNamespace(
            alive=alive, bridge_pid=bridge_pid, project=name, sidecar=tmp_path / f"{name}.json"
        )

    keepers = [
        _keeper("pty", alive=True, bridge_pid=202),
        _keeper("deadkeeper", alive=False, bridge_pid=302),  # bridge alive, keeper gone
        _keeper("recycled", alive=True, bridge_pid=502),  # bridge pid fails its identity
        _keeper("nobridge", alive=True, bridge_pid=None),
    ]
    monkeypatch.setattr(pty_keeper, "iter_keepers", lambda log_dir: keepers)
    sidecar_info = {
        "bridge_proc_start": 1717000000.0,
        "bridge_start_ticks": 770579,
        "boot_id": "b-1",
    }
    monkeypatch.setattr(pty_keeper, "_read_sidecar", lambda path: sidecar_info)
    seen_gate = []

    def _is_live_bridge(pid, start, *, start_ticks, boot_id):
        assert pid is not None, "a keeper without a bridge pid must never reach the gate"
        seen_gate.append((pid, start, start_ticks, boot_id))
        return pid in (202, 302)

    monkeypatch.setattr(procutil, "is_live_bridge", _is_live_bridge)
    workers = {
        "ab12cd34": {"pid": 601, "procStart": "9"},
        "ef567890": {"pid": 602, "procStart": "9"},  # not alive
        "<b>x</b>": {"pid": 603, "procStart": "9"},  # alive, but not a job-id shape
    }
    monkeypatch.setattr(supervisor, "load_roster_workers", lambda: workers)
    monkeypatch.setattr(supervisor, "worker_alive", lambda pid, start: pid in (601, 603))
    sock = str(ClaustrumDaemon(config).socket_path)
    procs = [
        types.SimpleNamespace(
            info={"pid": 401, "cmdline": ["claustrum", "-serve", "-socket", sock]}
        ),
        types.SimpleNamespace(
            info={"pid": 402, "cmdline": ["claustrum", "-serve", "-socket", "/other.sock"]}
        ),
        types.SimpleNamespace(info={"pid": 404, "cmdline": ["claustrum", "-socket", sock]}),
        types.SimpleNamespace(info={"pid": 403, "cmdline": None}),
    ]
    monkeypatch.setattr(ops_mod.psutil, "process_iter", lambda attrs: procs)
    assert ops_mod._bundle_env_suspects(config, projects) == [
        ("bridge for std", 101),
        ("pty bridge for pty", 202),  # the bridge, never its keeper
        ("background agent ab12cd34", 601),
        ("claustrum daemon", 401),
    ]
    # The pty bridge is checked with the identity the keeper recorded, not a bare pid.
    assert (202, 1717000000.0, 770579, "b-1") in seen_gate


def test_doctor_reports_the_bundle_env_row(write_config, tmp_path):
    names = {c.name for c in run_doctor(_cfg_file(write_config, tmp_path))[0]}
    assert "bundle-env" in names


def test_claustrum_daemon_pids_none_for_an_unusable_socket_path(monkeypatch):
    # A socket path the daemon could never bind means no daemon serves this deployment;
    # that is "nothing to check", not a doctor error.
    from clauster import claustrum_daemon
    from clauster.claustrum_client import ClaustrumError

    def _raise(config):
        raise ClaustrumError("socket path too long")

    monkeypatch.setattr(claustrum_daemon, "ClaustrumDaemon", _raise)
    assert ops_mod._claustrum_daemon_pids(None) == []
