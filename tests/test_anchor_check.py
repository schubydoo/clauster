"""TASK-598: clear a dead bridge anchor before a Restart or Resume, only when it is alone."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from clauster import anchor_check, pointers
from clauster.environments import Credentials, EnvironmentsAPIError

ANCHOR = "cse_A"
ENV = "env_x"


def _pointer(tmp_path: Path, *, session_id: str = "session_A", pid: int = 81750) -> tuple:
    """Write a non-live pointer for a project dir; return (project, projects_dir, pointer)."""
    project = tmp_path / "proj"
    project.mkdir()
    projects_dir = tmp_path / "home" / ".claude" / "projects"
    pdir = projects_dir / pointers.sanitize_cwd(project.resolve())
    pdir.mkdir(parents=True)
    pointer = pdir / "bridge-pointer.json"
    pointer.write_text(
        json.dumps(
            {
                "sessionId": session_id,
                "environmentId": ENV,
                "source": "standalone",
                "pid": pid,
                "procStart": "2590192",
            }
        )
    )
    return project, projects_dir, pointer


def _credentials(tmp_path: Path) -> tuple[Path, Path]:
    """Write the two files ``load_credentials`` reads; return their paths."""
    creds = tmp_path / "home" / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))
    claude_json = tmp_path / "home" / ".claude.json"
    claude_json.write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-x"}}))
    return creds, claude_json


class _Api:
    """A fake transport: one anchor answer and a list of session-list pages."""

    def __init__(self, anchor=(200, {"response_shape": {"status": "archived"}}), pages=None):
        self.anchor = anchor
        self.pages = pages if pages is not None else [(200, {"data": []})]
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, method, url, headers, body):
        assert method == "GET" and body is None
        parts = urlsplit(url)
        self.calls.append((parts.path, parse_qs(parts.query)))
        assert headers["anthropic-version"] == anchor_check.ANTHROPIC_VERSION
        if parts.path == f"/v1/code/sessions/{ANCHOR}":
            status, payload = self.anchor
        else:
            assert parts.path == "/v1/code/sessions"
            status, payload = self.pages[len([c for c in self.calls if c[0] == parts.path]) - 1]
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, raw


def _run(tmp_path, api, **pointer_kw) -> tuple[bool, Path]:
    project, projects_dir, pointer = _pointer(tmp_path, **pointer_kw)
    creds, claude_json = _credentials(tmp_path)
    cleared = anchor_check.clear_dead_anchor(
        project,
        claude_projects_dir=projects_dir,
        credentials_path=creds,
        claude_json_path=claude_json,
        transport=api,
    )
    return cleared, pointer


def _session(sid, status="active", env=ENV) -> dict:
    return {"id": sid, "status": status, "environment_id": env}


def test_code_session_id_for_swaps_the_prefix():
    assert anchor_check.code_session_id_for("session_01ABC") == "cse_01ABC"


@pytest.mark.parametrize(
    "anchor",
    [
        (200, {"response_shape": {"status": "archived"}}),
        (200, {"status": "archived"}),
        (
            404,
            {"error": {"type": "not_found_error", "resource_type": "session"}, "type": "error"},
        ),
    ],
    ids=["archived-wrapped", "archived-flat", "deleted"],
)
def test_a_dead_anchor_alone_in_its_environment_is_cleared(tmp_path, anchor):
    pages = [(200, {"data": [_session(ANCHOR, "archived"), _session("cse_other", env="env_y")]})]
    cleared, pointer = _run(tmp_path, _Api(anchor=anchor, pages=pages))
    assert cleared is True
    data = json.loads(pointer.read_text())
    assert data["sessionId"] == "" and data["environmentId"] == ENV


@pytest.mark.parametrize("status", ["active", "requires_action", None])
def test_another_open_session_in_the_environment_keeps_the_anchor(tmp_path, status):
    # Live or idle, a session that is not archived comes back when a client sends it work,
    # so a cleared anchor would add a blank second session beside it. An unknown status
    # (or none) counts as open.
    pages = [(200, {"data": [_session(ANCHOR, "archived"), _session("cse_B", status)]})]
    cleared, pointer = _run(tmp_path, _Api(pages=pages))
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"


def test_an_archived_session_in_the_environment_does_not_block_the_clear(tmp_path):
    pages = [(200, {"data": [_session("cse_B", "archived")]})]
    assert _run(tmp_path, _Api(pages=pages))[0] is True


def test_the_list_is_read_to_its_end_with_the_cursor_quoted(tmp_path):
    pages = [
        (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": "a+b/c=="}),
        (200, {"data": [_session("cse_B")]}),
    ]
    api = _Api(pages=pages)
    cleared, _ = _run(tmp_path, api)
    assert cleared is False  # the open session sat on the second page
    lists = [query for path, query in api.calls if path == "/v1/code/sessions"]
    assert lists[0] == {"limit": ["100"]}
    assert lists[1] == {"limit": ["100"], "cursor": ["a+b/c=="]}


def test_an_empty_page_with_a_cursor_does_not_end_the_list(tmp_path):
    pages = [(200, {"data": [], "next_cursor": "more"}), (200, {"data": [_session("cse_B")]})]
    assert _run(tmp_path, _Api(pages=pages))[0] is False


def test_the_anchor_listed_as_open_keeps_the_pointer(tmp_path):
    # The single GET said archived, the list says open: that is doubt, so keep.
    pages = [(200, {"data": [_session(ANCHOR, "active")]})]
    assert _run(tmp_path, _Api(pages=pages))[0] is False


@pytest.mark.parametrize("session_id", ["session_a b", "session_x\n", "cse_A", "session_"])
def test_a_malformed_anchor_is_kept_and_nothing_is_sent(tmp_path, session_id):
    api = _Api()
    cleared, pointer = _run(tmp_path, api, session_id=session_id)
    assert cleared is False and api.calls == []
    assert json.loads(pointer.read_text())["sessionId"] == session_id


def _run_with(tmp_path, during_list) -> tuple[bool, Path]:
    """Run the check and call ``during_list(pointer)`` when the session list is read."""
    project, projects_dir, pointer = _pointer(tmp_path)
    creds, claude_json = _credentials(tmp_path)
    api = _Api()

    def _transport(*args):
        if "?" in args[1]:
            during_list(pointer)
        return api(*args)

    cleared = anchor_check.clear_dead_anchor(
        project,
        claude_projects_dir=projects_dir,
        credentials_path=creds,
        claude_json_path=claude_json,
        transport=_transport,
    )
    return cleared, pointer


def test_an_anchor_that_changed_during_the_check_is_kept(tmp_path):
    def _new_anchor(pointer):  # a terminal bridge writes a new anchor meanwhile
        data = json.loads(pointer.read_text())
        pointer.write_text(json.dumps({**data, "sessionId": "session_NEW"}))

    cleared, pointer = _run_with(tmp_path, _new_anchor)
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_NEW"


def test_a_pointer_that_vanished_during_the_check_is_kept(tmp_path, monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(pointers, "clear_pointer", lambda *a, **k: calls.append(a))
    cleared, pointer = _run_with(tmp_path, lambda p: p.unlink())
    assert cleared is False and not pointer.exists()
    assert calls == [], "the clear must not run once the pointer is gone"


def test_the_last_page_ends_the_list_by_a_missing_or_null_cursor(tmp_path):
    # The live shape: the last page has a resume_token and no next_cursor.
    pages = [(200, {"data": [], "next_cursor": None, "resume_token": "t"})]
    assert _run(tmp_path, _Api(pages=pages))[0] is True


@pytest.mark.parametrize(
    "anchor",
    [
        (200, {"response_shape": {"status": "active"}}),
        (200, {"response_shape": {}}),
        (200, {"response_shape": "x"}),
        (200, []),
        (404, {"error": {"type": "not_found_error"}}),
        (404, {"error": "gone"}),
        (404, []),
        (500, {}),
        (200, b"not json"),
    ],
    ids=[
        "live",
        "no-status",
        "shape-not-dict",
        "body-not-dict",
        "route-404",
        "error-not-dict",
        "404-not-dict",
        "server-error",
        "garbled",
    ],
)
def test_an_anchor_that_is_not_known_dead_is_kept_and_the_list_is_not_read(tmp_path, anchor):
    api = _Api(anchor=anchor)
    cleared, pointer = _run(tmp_path, api)
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"
    assert [path for path, _ in api.calls] == [f"/v1/code/sessions/{ANCHOR}"]


@pytest.mark.parametrize(
    "page",
    [
        (500, {}),
        (200, []),
        (200, {"data": "x"}),
        (200, {"data": ["x"]}),
        (200, {"data": [{"id": "cse_B", "status": "active"}]}),
        (200, {"data": [{"status": "active", "environment_id": "env_y"}]}),
        (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": 7}),
        (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": 0}),
        (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": False}),
        (200, {"data": [_session("cse_C", env="env_y")], "has_more": True}),
        (200, b"{"),
    ],
    ids=[
        "server-error",
        "body-not-dict",
        "data-not-list",
        "item-not-dict",
        "item-without-environment",
        "item-without-id",
        "bad-cursor",
        "zero-cursor",
        "false-cursor",
        "has-more-without-cursor",
        "garbled",
    ],
)
def test_a_list_that_cannot_be_read_keeps_the_anchor(tmp_path, page):
    assert _run(tmp_path, _Api(pages=[page]))[0] is False


def test_a_list_longer_than_the_page_cap_keeps_the_anchor(tmp_path, monkeypatch):
    monkeypatch.setattr(anchor_check, "_MAX_PAGES", 2)
    more = (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": "more"})
    assert _run(tmp_path, _Api(pages=[more, more]))[0] is False


def test_the_time_budget_keeps_the_anchor(tmp_path):
    times = iter([0.0, 0.0, anchor_check._BUDGET_SECONDS + 1])
    client = anchor_check.SessionsClient(
        Credentials("tok", "org"), transport=_Api(), clock=lambda: next(times)
    )
    assert client.anchor_is_dead(ANCHOR) is True
    assert client.environment_has_open_session(ENV) is None


@pytest.mark.parametrize(
    "exc",
    [
        OSError("down"),
        EnvironmentsAPIError(0, "not https"),
        http.client.IncompleteRead(b"partial"),
        http.client.InvalidURL("bad"),
        UnicodeEncodeError("ascii", "x", 0, 1, "not ascii"),
    ],
)
def test_a_transport_failure_keeps_the_anchor(tmp_path, exc):
    def _fail(*_a):
        raise exc

    assert _run(tmp_path, _fail)[0] is False


def test_no_credentials_keeps_the_anchor_and_sends_nothing(tmp_path):
    project, projects_dir, pointer = _pointer(tmp_path)
    api = _Api()
    cleared = anchor_check.clear_dead_anchor(
        project,
        claude_projects_dir=projects_dir,
        credentials_path=tmp_path / "missing.json",
        claude_json_path=tmp_path / "missing2.json",
        transport=api,
    )
    assert cleared is False and api.calls == []


@pytest.mark.parametrize("session_id", ["", None])
def test_no_pointer_or_no_anchor_sends_nothing(tmp_path, session_id):
    api = _Api()
    if session_id is None:
        project = tmp_path / "proj"
        project.mkdir()
        creds, claude_json = _credentials(tmp_path)
        cleared = anchor_check.clear_dead_anchor(
            project,
            claude_projects_dir=tmp_path / "home" / ".claude" / "projects",
            credentials_path=creds,
            claude_json_path=claude_json,
            transport=api,
        )
    else:
        cleared, _ = _run(tmp_path, api, session_id=session_id)
    assert cleared is False and api.calls == []


def test_a_live_bridge_pointer_is_never_touched(tmp_path, monkeypatch):
    monkeypatch.setattr(pointers, "is_live", lambda _p: True)
    api = _Api()
    cleared, pointer = _run(tmp_path, api)
    assert cleared is False and api.calls == []
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"


@pytest.mark.parametrize("exc", [OSError("disk"), pointers.PointerStillLive("raced")])
def test_a_failed_clear_is_logged_and_does_not_raise(tmp_path, monkeypatch, caplog, exc):
    def _raise(*_a, **_k):
        raise exc

    monkeypatch.setattr(pointers, "clear_pointer", _raise)
    cleared, _ = _run(tmp_path, _Api())
    assert cleared is False
    assert "could not clear the dead anchor" in caplog.text


def test_a_clear_that_changed_nothing_is_not_logged(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(pointers, "clear_pointer", lambda *_a, **_k: False)
    caplog.set_level("INFO", logger="clauster.anchor_check")
    assert _run(tmp_path, _Api())[0] is False
    assert "cleared the bridge-pointer anchor" not in caplog.text


def test_the_default_transport_timeout_shrinks_to_the_budget_left(monkeypatch):
    timeouts: list[float] = []

    def _fake_https_transport(*, timeout):
        timeouts.append(timeout)
        return _Api()

    monkeypatch.setattr(anchor_check, "https_transport", _fake_https_transport)
    times = iter([0.0, 0.0, anchor_check._BUDGET_SECONDS - 2])
    client = anchor_check.SessionsClient(Credentials("tok", "org"), clock=lambda: next(times))
    assert client.anchor_is_dead(ANCHOR) is True
    assert client.environment_has_open_session(ENV) is False
    assert timeouts == [anchor_check._TIMEOUT_SECONDS, 2]
