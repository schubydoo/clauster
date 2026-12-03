"""Settings values Claude Code ignores by scope, and MCP approval shapes, warn (TASK-491).

The settings reference gives ``sandbox.credentials``, ``spinnerTipsOverride``,
``forceLoginMethod`` and ``remote.defaultEnvironmentId`` "Any file" scope, but says that
Claude Code ignores some of their VALUES in project and local settings: a ``mask`` entry,
a tip object (and ``tipsFile``/``label``/``excludeDefault``), ``"gateway"`` and a
self-hosted ``ccpool_`` ID. The Settings tab saves each one and the save response carries
a warning (TASK-511: never a refusal). An MCP approval list that is not a list of names
warns the same way, at every scope.

Every test runs under the autouse HOME-isolation fixture and writes only into tmp paths.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clauster import config_write as cw
from clauster import config_write_settings as cws
from clauster.app import create_app
from clauster.config import load_config
from conftest import FAKE_CLAUDE

_ON = "config_write:\n  enabled: true\n  allow_user_scope: true\n"
_URL = "/api/config-write/settings"

# Each value Claude Code reads only from user or managed settings, and what the warning
# names for it.
_IGNORED_OUTSIDE_USER: list[tuple[dict[str, Any], str]] = [
    (
        {"sandbox": {"credentials": {"envVars": [{"name": "GH_TOKEN", "mode": "mask"}]}}},
        'the "mask" entry at sandbox.credentials.envVars.0',
    ),
    (
        {"sandbox": {"credentials": {"files": [{"path": "~/.netrc", "mode": "mask"}]}}},
        'the "mask" entry at sandbox.credentials.files.0',
    ),
    (
        {"spinnerTipsOverride": {"tips": ["plain", {"text": "rich"}]}},
        "the tip that is not text at spinnerTipsOverride.tips.1",
    ),
    ({"spinnerTipsOverride": {"tipsFile": "tips.txt"}}, "spinnerTipsOverride.tipsFile"),
    ({"spinnerTipsOverride": {"label": "Tip"}}, "spinnerTipsOverride.label"),
    ({"spinnerTipsOverride": {"excludeDefault": True}}, "spinnerTipsOverride.excludeDefault"),
    ({"forceLoginMethod": "gateway"}, 'forceLoginMethod: "gateway"'),
    (
        {"remote": {"defaultEnvironmentId": "ccpool_0123"}},
        "the self-hosted (ccpool_) remote.defaultEnvironmentId",
    ),
]


@pytest.mark.parametrize(("misc", "named"), _IGNORED_OUTSIDE_USER)
@pytest.mark.parametrize("scope", ["project", "local"])
def test_each_value_is_named_outside_user_scope(misc: dict, named: str, scope: str) -> None:
    assert cws._values_ignored_here(misc, scope) == [named]  # type: ignore[arg-type]


@pytest.mark.parametrize(("misc", "named"), _IGNORED_OUTSIDE_USER)
def test_no_value_is_named_at_user_scope(misc: dict, named: str) -> None:
    assert cws._values_ignored_here(misc, "user") == []


@pytest.mark.parametrize(
    "misc",
    [
        # The values Claude Code reads at every scope.
        {"sandbox": {"credentials": {"envVars": [{"name": "X", "mode": "deny"}]}}},
        {"sandbox": {"credentials": {"files": [{"path": "~/.netrc", "mode": "deny"}]}}},
        {"spinnerTipsOverride": {"tips": ["one", "two"]}},
        {"forceLoginMethod": "claudeai"},
        {"forceLoginMethod": "console"},
        {"remote": {"defaultEnvironmentId": "env_0123"}},
        # Hand-edited shapes: never a crash, never a warning about a value that is not there.
        {"sandbox": "on"},
        {"sandbox": {"credentials": ["x"]}},
        {"sandbox": {"credentials": {"envVars": "mask", "files": ["mask", None]}}},
        {"spinnerTipsOverride": ["tip"]},
        {"spinnerTipsOverride": {"tips": "one"}},
        {"forceLoginMethod": ["gateway"]},
        {"remote": "ccpool_0123"},
        {"remote": {"defaultEnvironmentId": 7}},
    ],
)
def test_values_read_at_every_scope_are_not_named(misc: dict) -> None:
    assert cws._values_ignored_here(misc, "project") == []


@pytest.mark.parametrize(
    "value",
    [
        ["fs", "github"],
        [],
    ],
)
def test_an_mcp_approval_list_of_names_has_no_problem(value: list) -> None:
    assert cws._mcp_approval_shape_problems({"enabledMcpjsonServers": value}) == []


@pytest.mark.parametrize("value", ["fs", None, {"fs": True}, ["fs", 1], ["fs", ""], [["fs"]]])
@pytest.mark.parametrize("key", ["enabledMcpjsonServers", "disabledMcpjsonServers"])
def test_an_mcp_approval_list_of_another_shape_is_a_problem(key: str, value: Any) -> None:
    assert cws._mcp_approval_shape_problems({key: value}) == [key]


@pytest.mark.parametrize("scope", ["user", "project", "local"])
def test_the_mcp_shape_warning_is_given_at_every_scope(scope: str) -> None:
    with cw.collect_value_warnings() as warnings:
        cws.warn_values_not_read({"disabledMcpjsonServers": "fs"}, scope)  # type: ignore[arg-type]
    assert warnings == [
        "disabledMcpjsonServers is not a list of server names. Claude Code expects the "
        "names of .mcp.json servers, each one as non-empty text. The save went through."
    ]


def test_a_warning_names_the_file_and_never_quotes_the_value() -> None:
    with cw.collect_value_warnings() as warnings:
        cws.warn_values_not_read(
            {"remote": {"defaultEnvironmentId": "ccpool_privatepoolname"}}, "local"
        )
    assert warnings == [
        "Claude Code ignores the self-hosted (ccpool_) remote.defaultEnvironmentId in local "
        "settings (.claude/settings.local.json), and reads such values only from user or "
        "managed settings. The save went through."
    ]
    assert "privatepoolname" not in warnings[0]


# --- the writer: the merged partition is checked, and nothing is refused ---------------


_WRITERS = {
    "project": (
        cw.project_settings_path,
        cws.read_project_settings,
        cws.write_project_settings,
        "project settings (.claude/settings.json)",
    ),
    "local": (
        cw.project_local_settings_path,
        cws.read_project_local_settings,
        cws.write_project_local_settings,
        "local settings (.claude/settings.local.json)",
    ),
}


@pytest.mark.parametrize(
    ("kind", "entry"),
    [
        ("envVars", {"name": "GH_TOKEN", "mode": "mask"}),
        ("files", {"path": "~/.netrc", "mode": "mask"}),
    ],
)
@pytest.mark.parametrize("scope", ["project", "local"])
def test_a_stored_mask_entry_resent_masked_still_warns(
    tmp_path: Path, scope: str, kind: str, entry: dict
) -> None:
    # The read masks the whole sandbox.credentials subtree (its key looks like a
    # credential), so an untouched mask entry comes back as "********". The warning is
    # judged on the merged value the save writes, not on the masked text it received, and
    # names the file of the writer's own scope.
    path_of, read, write, label = _WRITERS[scope]
    stored = {"sandbox": {"credentials": {kind: [entry]}}}
    path = path_of(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(stored), encoding="utf-8")
    shown, file_hash = read(tmp_path)
    assert shown["sandbox"]["credentials"][kind][0]["mode"] == cw.REDACTION_SENTINEL
    with cw.collect_value_warnings() as warnings:
        write(tmp_path, shown, file_hash)
    assert warnings == [
        f'Claude Code ignores the "mask" entry at sandbox.credentials.{kind}.0 in {label}, '
        "and reads such values only from user or managed settings. The save went through."
    ]
    assert json.loads(path.read_text(encoding="utf-8")) == stored  # saved, as stored


def test_many_entries_give_one_bounded_warning_per_list() -> None:
    # A cloned repository's file can hold any number of entries: one message per list,
    # naming at most five of them.
    tips = {"spinnerTipsOverride": {"tips": [{}] * 10_000}}
    with cw.collect_value_warnings() as warnings:
        cws.warn_values_not_read(tips, "project")
    assert warnings == [
        "Claude Code ignores the tips that are not text at spinnerTipsOverride.tips.0, "
        "spinnerTipsOverride.tips.1, spinnerTipsOverride.tips.2, spinnerTipsOverride.tips.3, "
        "spinnerTipsOverride.tips.4 and 9995 more in project settings (.claude/settings.json), "
        "and reads such values only from user or managed settings. The save went through."
    ]


def test_two_entries_are_named_without_a_count() -> None:
    entries = [
        {"name": "A", "mode": "mask"},
        {"name": "B", "mode": "deny"},
        {"name": "C", "mode": "mask"},
    ]
    misc = {"sandbox": {"credentials": {"envVars": entries}}}
    assert cws._values_ignored_here(misc, "local") == [
        'the "mask" entries at sandbox.credentials.envVars.0, sandbox.credentials.envVars.2'
    ]


def test_the_user_writer_records_no_scope_warning(tmp_path: Path) -> None:
    settings_json = tmp_path / ".claude" / "settings.json"
    with cw.collect_value_warnings() as warnings:
        cws.write_user_settings(settings_json, {"forceLoginMethod": "gateway"}, None)
    assert warnings == []
    assert json.loads(settings_json.read_text(encoding="utf-8")) == {"forceLoginMethod": "gateway"}


def test_a_refused_write_keeps_no_warning(tmp_path: Path) -> None:
    # A refusal raises before the lock, so the warning check never runs for it.
    with cw.collect_value_warnings() as warnings, pytest.raises(cw.InvalidCandidateError):
        cws.write_project_settings(
            tmp_path, {"forceLoginMethod": "gateway", "env": "not-an-object"}, None
        )
    assert warnings == []
    assert not cw.project_settings_path(tmp_path).exists()


# --- the route --------------------------------------------------------------------------


def _client(write_config, tmp_path: Path) -> TestClient:
    cfg = write_config(f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {tmp_path}/.s\n{_ON}")
    return TestClient(create_app(load_config(cfg)))


def test_route_saves_and_warns_at_project_scope(write_config, tmp_path, projects_root) -> None:
    settings = {"forceLoginMethod": "gateway", "enabledMcpjsonServers": ["fs", 3]}
    with _client(write_config, tmp_path) as c:
        resp = c.put(
            _URL,
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "settings": settings,
            },
        )
    assert resp.status_code == 200, resp.text
    warnings = resp.json()["warnings"]
    assert len(warnings) == 2
    assert warnings[0].startswith('Claude Code ignores forceLoginMethod: "gateway" in project ')
    assert warnings[1].startswith("enabledMcpjsonServers is not a list of server names.")
    stored = projects_root / "alpha" / ".claude" / "settings.json"
    assert json.loads(stored.read_text(encoding="utf-8")) == settings


def test_route_user_scope_and_a_clean_save_carry_empty_warnings(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path) as c:
        user = c.put(
            _URL,
            json={
                "scope": "user",
                "confirm": cw.USER_SCOPE_TOKEN,
                "settings": {"forceLoginMethod": "gateway"},
            },
        )
        clean = c.put(
            _URL,
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "settings": {"model": "sonnet"},
            },
        )
    assert user.status_code == 200 and user.json()["warnings"] == []
    assert clean.status_code == 200 and clean.json()["warnings"] == []


def test_route_refusal_inside_the_lock_carries_no_warnings(
    write_config, tmp_path, projects_root
) -> None:
    # A save refused inside the lock (here the stale-hash guard) answers with the error
    # only, and the file is unchanged.
    stored = projects_root / "alpha" / ".claude" / "settings.json"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text('{"model": "opus"}', encoding="utf-8")
    with _client(write_config, tmp_path) as c:
        resp = c.put(
            _URL,
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "settings": {"forceLoginMethod": "gateway"},
                "hash": cw.hash_bytes(b"another file"),
            },
        )
    assert resp.status_code == 409
    assert "warnings" not in resp.json()
    assert stored.read_text(encoding="utf-8") == '{"model": "opus"}'


def test_route_local_scope_warning_names_the_local_file(
    write_config, tmp_path, projects_root
) -> None:
    with _client(write_config, tmp_path) as c:
        resp = c.put(
            _URL,
            json={
                "scope": "local",
                "project": "alpha",
                "confirm": "alpha (local)",
                "settings": {"remote": {"defaultEnvironmentId": "ccpool_x"}},
            },
        )
    assert resp.status_code == 200, resp.text
    [warning] = resp.json()["warnings"]
    assert " in local settings (.claude/settings.local.json), " in warning
