"""TASK-598: clear a dead bridge anchor before a Restart or Resume, only when it is alone."""

from __future__ import annotations

import http.client
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from clauster import anchor_check, pointers
from clauster.environments import Credentials, EnvironmentsAPIError

ANCHOR = "cse_A"
ENV = "env_x"


@pytest.fixture(autouse=True)
def _info_logs(caplog):
    """Capture the module's INFO lines: the keep reasons of TASK-607 log at INFO or WARNING."""
    caplog.set_level(logging.INFO, logger="clauster.anchor_check")


def _kept(caplog, project: Path) -> str:
    """Return the one keep line for ``project`` (TASK-607); fail if there is not exactly one."""
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "clauster.anchor_check"
        and r.getMessage().startswith("kept the bridge-pointer anchor for ")
    ]
    assert len(lines) == 1, lines
    assert str(project.resolve()) in lines[0]
    return lines[0]


def _pointer(
    tmp_path: Path, *, session_id: str = "session_A", pid: int = 81750, env: str = ENV
) -> tuple:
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
                "environmentId": env,
                "source": "standalone",
                "pid": pid,
                "procStart": "2590192",
            }
        )
    )
    return project, projects_dir, pointer


def _credentials(tmp_path: Path, token: str = "tok") -> tuple[Path, Path]:
    """Write the two files ``load_credentials`` reads; return their paths."""
    creds = tmp_path / "home" / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))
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


def _run(tmp_path, api, *, token: str = "tok", **pointer_kw) -> tuple[bool, Path]:
    project, projects_dir, pointer = _pointer(tmp_path, **pointer_kw)
    creds, claude_json = _credentials(tmp_path, token)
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
def test_another_open_session_in_the_environment_keeps_the_anchor(tmp_path, status, caplog):
    # Live or idle, a session that is not archived comes back when a client sends it work,
    # so a cleared anchor would add a blank second session beside it. An unknown status
    # (or none) counts as open.
    pages = [(200, {"data": [_session(ANCHOR, "archived"), _session("cse_B", status)]})]
    cleared, pointer = _run(tmp_path, _Api(pages=pages))
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"
    assert _kept(caplog, tmp_path / "proj").endswith(": its environment has an open session")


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


def test_the_anchor_listed_as_open_keeps_the_pointer(tmp_path, caplog):
    # The single GET said archived, the list says open: that is doubt, so keep.
    pages = [(200, {"data": [_session(ANCHOR, "active")]})]
    assert _run(tmp_path, _Api(pages=pages))[0] is False
    assert "its environment has an open session" in _kept(caplog, tmp_path / "proj")


@pytest.mark.parametrize("session_id", ["session_a b", "session_x\n", "cse_A", "session_"])
def test_a_malformed_anchor_is_kept_and_nothing_is_sent(tmp_path, session_id, caplog):
    api = _Api()
    cleared, pointer = _run(tmp_path, api, session_id=session_id)
    assert cleared is False and api.calls == []
    assert json.loads(pointer.read_text())["sessionId"] == session_id
    assert _kept(caplog, tmp_path / "proj").endswith(": the anchor is malformed")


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


def _new_anchor(pointer):
    """Write a new anchor into ``pointer``, as a terminal bridge does meanwhile."""
    data = json.loads(pointer.read_text())
    pointer.write_text(json.dumps({**data, "sessionId": "session_NEW"}))


def test_an_anchor_that_changed_during_the_check_is_kept(tmp_path, caplog):
    cleared, pointer = _run_with(tmp_path, _new_anchor)
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_NEW"
    assert "the pointer changed or went away during the check" in _kept(caplog, tmp_path / "proj")


def test_a_pointer_that_vanished_during_the_check_is_kept(tmp_path, monkeypatch, caplog):
    calls: list[object] = []
    monkeypatch.setattr(pointers, "clear_pointer", lambda *a, **k: calls.append(a))
    cleared, pointer = _run_with(tmp_path, lambda p: p.unlink())
    assert cleared is False and not pointer.exists()
    assert calls == [], "the clear must not run once the pointer is gone"
    assert "the pointer changed or went away during the check" in _kept(caplog, tmp_path / "proj")


def test_the_last_page_ends_the_list_by_a_missing_or_null_cursor(tmp_path):
    # The live shape: the last page has a resume_token and no next_cursor.
    pages = [(200, {"data": [], "next_cursor": None, "resume_token": "t"})]
    assert _run(tmp_path, _Api(pages=pages))[0] is True


_SHAPE = "the anchor state is unknown: the anchor session reply has an unknown shape"
_NOT_404 = "the anchor state is unknown: the API answered HTTP 404 without a session-not-found"


@pytest.mark.parametrize(
    ("anchor", "reason"),
    [
        (
            (200, {"response_shape": {"status": "active"}}),
            ": the anchor session is not archived or deleted",
        ),
        ((200, {"response_shape": {}}), _SHAPE),
        ((200, {"response_shape": "x"}), _SHAPE),
        ((200, []), _SHAPE),
        ((404, {"error": {"type": "not_found_error"}}), _NOT_404),
        ((404, {"error": "gone"}), _NOT_404),
        ((404, []), _NOT_404),
        ((500, {}), "the anchor state is unknown: the API answered HTTP 500 for the anchor"),
        ((200, b"not json"), "the anchor state is unknown: the API reply (HTTP 200) was not JSON"),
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
def test_an_anchor_that_is_not_known_dead_is_kept_and_the_list_is_not_read(
    tmp_path, anchor, reason, caplog
):
    api = _Api(anchor=anchor)
    cleared, pointer = _run(tmp_path, api)
    assert cleared is False
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"
    assert [path for path, _ in api.calls] == [f"/v1/code/sessions/{ANCHOR}"]
    assert reason in _kept(caplog, tmp_path / "proj")


_PAGE = "a session list page has an unknown shape"
_ITEM = "a session list item has an unknown shape"
_PAGING = "the session list has an unknown paging shape"


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ((500, {}), "the API answered HTTP 500 for the session list"),
        ((200, []), _PAGE),
        ((200, {"data": "x"}), _PAGE),
        ((200, {"data": ["x"]}), _ITEM),
        ((200, {"data": [{"id": "cse_B", "status": "active"}]}), _ITEM),
        ((200, {"data": [{"status": "active", "environment_id": "env_y"}]}), _ITEM),
        ((200, {"data": [_session("cse_C", env="env_y")], "next_cursor": 7}), _PAGING),
        ((200, {"data": [_session("cse_C", env="env_y")], "next_cursor": 0}), _PAGING),
        ((200, {"data": [_session("cse_C", env="env_y")], "next_cursor": False}), _PAGING),
        ((200, {"data": [_session("cse_C", env="env_y")], "has_more": True}), _PAGING),
        ((200, b"{"), "the API reply (HTTP 200) was not JSON"),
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
def test_a_list_that_cannot_be_read_keeps_the_anchor(tmp_path, page, reason, caplog):
    assert _run(tmp_path, _Api(pages=[page]))[0] is False
    assert f"the environment's sessions are unknown: {reason}" in _kept(caplog, tmp_path / "proj")


def test_a_list_longer_than_the_page_cap_keeps_the_anchor(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(anchor_check, "_MAX_PAGES", 2)
    more = (200, {"data": [_session("cse_C", env="env_y")], "next_cursor": "more"})
    assert _run(tmp_path, _Api(pages=[more, more]))[0] is False
    assert "the session list is longer than 2 pages" in _kept(caplog, tmp_path / "proj")


def test_the_time_budget_keeps_the_anchor(tmp_path):
    times = iter([0.0, 0.0, anchor_check._BUDGET_SECONDS + 1])
    client = anchor_check.SessionsClient(
        Credentials("tok", "org"), transport=_Api(), clock=lambda: next(times)
    )
    assert client.anchor_is_dead(ANCHOR) is True
    assert client.environment_has_open_session(ENV) is None
    assert client.unknown_why == f"the {anchor_check._BUDGET_SECONDS} s time budget ran out"


def test_the_time_budget_is_the_logged_reason(tmp_path, monkeypatch, caplog):
    # The same exit through clear_dead_anchor: the budget runs out before the list.
    real = anchor_check.SessionsClient
    times = iter([0.0, 0.0, anchor_check._BUDGET_SECONDS + 1])

    def _client(credentials, *, transport):
        return real(credentials, transport=transport, clock=lambda: next(times))

    monkeypatch.setattr(anchor_check, "SessionsClient", _client)
    assert _run(tmp_path, _Api())[0] is False
    line = _kept(caplog, tmp_path / "proj")
    assert "the environment's sessions are unknown: the 20 s time budget ran out" in line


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
def test_a_transport_failure_keeps_the_anchor(tmp_path, exc, caplog):
    def _fail(*_a):
        raise exc

    assert _run(tmp_path, _fail)[0] is False
    line = _kept(caplog, tmp_path / "proj")
    assert f"the anchor state is unknown: the API request failed ({type(exc).__name__})" in line
    assert str(exc) not in line, "the error text can hold the URL, so only its type is logged"


def test_no_credentials_keeps_the_anchor_and_sends_nothing(tmp_path, caplog):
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
    line = _kept(caplog, project)
    assert "no usable credentials: could not read" in line and "missing.json" in line


@pytest.mark.parametrize("session_id", ["", None])
def test_no_pointer_or_no_anchor_sends_nothing(tmp_path, session_id, caplog):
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
    reason = "there is no bridge pointer" if session_id is None else "the pointer has no anchor"
    assert _kept(caplog, tmp_path / "proj").endswith(f": {reason}")


def test_a_pointer_with_no_environment_sends_nothing(tmp_path, caplog):
    api = _Api()
    cleared, _ = _run(tmp_path, api, env="")
    assert cleared is False and api.calls == []
    assert _kept(caplog, tmp_path / "proj").endswith(": the pointer names no environment")


def test_a_live_bridge_pointer_is_never_touched(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(pointers, "is_live", lambda _p: True)
    api = _Api()
    cleared, pointer = _run(tmp_path, api)
    assert cleared is False and api.calls == []
    assert json.loads(pointer.read_text())["sessionId"] == "session_A"
    line = _kept(caplog, tmp_path / "proj")
    assert line.endswith(": the bridge of the pointer is still running")


@pytest.mark.parametrize("exc", [OSError("disk"), pointers.PointerStillLive("raced")])
def test_a_failed_clear_is_logged_and_does_not_raise(tmp_path, monkeypatch, caplog, exc):
    def _raise(*_a, **_k):
        raise exc

    monkeypatch.setattr(pointers, "clear_pointer", _raise)
    cleared, _ = _run(tmp_path, _Api())
    assert cleared is False
    assert "could not clear the dead anchor" in caplog.text


def test_a_clear_that_changed_nothing_is_not_logged_as_a_clear(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(pointers, "clear_pointer", lambda *_a, **_k: False)
    assert _run(tmp_path, _Api())[0] is False
    assert "cleared the bridge-pointer anchor" not in caplog.text
    line = _kept(caplog, tmp_path / "proj")
    assert line.endswith(": the pointer went away or was already cleared")


# Every id and the token in the leak test below. None of them may reach a log line.
_TOKEN = "sk-ant-oat01-LEAKCHECKTOKEN"
_SECRETS = [_TOKEN, "session_A", "cse_A", ENV, "cse_B", "cse_C", "env_y", "session_NEW", "org-x"]


def _leak_scenarios(monkeypatch):
    """Yield ``(name, run)`` for each exit that keeps the pointer; ``run(base)`` runs it."""

    def plain(api, **kw):
        return lambda base: _run(base, api, token=_TOKEN, **kw)

    def no_pointer(base):
        (base / "proj").mkdir()
        creds, claude_json = _credentials(base, _TOKEN)
        anchor_check.clear_dead_anchor(
            base / "proj",
            claude_projects_dir=base / "none",
            credentials_path=creds,
            claude_json_path=claude_json,
            transport=_Api(),
        )

    def no_org(base):
        # The token file is there; the account file lacks the organization.
        project, projects_dir, _ = _pointer(base)
        creds, claude_json = _credentials(base, _TOKEN)
        claude_json.write_text("{}")
        anchor_check.clear_dead_anchor(
            project,
            claude_projects_dir=projects_dir,
            credentials_path=creds,
            claude_json_path=claude_json,
            transport=_Api(),
        )

    def live(base):
        with monkeypatch.context() as m:
            m.setattr(pointers, "is_live", lambda _p: True)
            _run(base, _Api(), token=_TOKEN)

    def failing(base):
        def _fail(method, url, headers, body):
            # A real error text can hold the URL and the auth header.
            raise OSError(f"GET {url} failed with {headers.get('Authorization')}")

        _run(base, _fail, token=_TOKEN)

    def changed(base):
        project, projects_dir, pointer = _pointer(base)
        creds, claude_json = _credentials(base, _TOKEN)
        api = _Api()

        def _transport(*args):
            if "?" in args[1]:
                _new_anchor(pointer)
            return api(*args)

        anchor_check.clear_dead_anchor(
            project,
            claude_projects_dir=projects_dir,
            credentials_path=creds,
            claude_json_path=claude_json,
            transport=_transport,
        )

    def nothing_cleared(base):
        with monkeypatch.context() as m:
            m.setattr(pointers, "clear_pointer", lambda *_a, **_k: False)
            _run(base, _Api(), token=_TOKEN)

    open_page = (200, {"data": [_session("cse_C", env="env_y"), _session("cse_B")]})
    yield "no-pointer", no_pointer
    yield "no-environment", plain(_Api(), env="")
    yield "no-anchor", plain(_Api(), session_id="")
    yield "malformed", plain(_Api(), session_id="session_A b")
    yield "live", live
    yield "incomplete-credentials", no_org
    yield "anchor-open", plain(_Api(anchor=(200, {"status": "active"})))
    yield "anchor-unknown", plain(_Api(anchor=(200, {"status": 7, "id": "cse_A"})))
    yield "anchor-request-failed", failing
    yield "environment-open", plain(_Api(pages=[open_page]))
    yield "list-unknown", plain(_Api(pages=[(200, {"data": [{"id": "cse_B"}]})]))
    # Error bodies that echo the ids: the reason never takes text from a body.
    yield "anchor-404-body", plain(_Api(anchor=(404, {"error": {"id": "cse_A", "env": ENV}})))
    yield "list-500-body", plain(_Api(pages=[(500, {"error": "cse_B in env_x", "token": _TOKEN})]))
    yield "changed", changed
    yield "nothing-cleared", nothing_cleared


def test_no_keep_line_carries_the_token_a_session_id_or_an_environment_id(
    tmp_path, monkeypatch, caplog
):
    # TASK-607 AC 2 (invariant 4). Each scenario hits a different exit; the test fails
    # unless every one of them wrote its line, so a silent exit cannot pass vacuously.
    names = []
    for i, (name, run) in enumerate(_leak_scenarios(monkeypatch)):
        base = tmp_path / f"s{i}"
        base.mkdir()
        caplog.clear()
        run(base)
        line = _kept(caplog, base / "proj")
        for secret in _SECRETS:
            assert secret not in caplog.text, (name, secret, line)
        names.append(name)
    assert len(names) == 15


@pytest.mark.parametrize(
    ("api", "pointer_kw", "level"),
    [
        (_Api(), {"session_id": ""}, logging.INFO),  # no anchor: a known answer
        (_Api(anchor=(200, {"status": "active"})), {}, logging.INFO),
        (_Api(pages=[(200, {"data": [_session("cse_B")]})]), {}, logging.INFO),
        (_Api(), {"session_id": "session_a b"}, logging.WARNING),  # malformed: a doubt
        (_Api(anchor=(500, {})), {}, logging.WARNING),
        (_Api(pages=[(500, {})]), {}, logging.WARNING),
    ],
    ids=["no-anchor", "anchor-open", "environment-open", "malformed", "anchor-500", "list-500"],
)
def test_a_known_answer_logs_at_info_and_a_doubt_at_warning(
    tmp_path, caplog, api, pointer_kw, level
):
    assert _run(tmp_path, api, **pointer_kw)[0] is False
    _kept(caplog, tmp_path / "proj")
    kept = [r for r in caplog.records if r.getMessage().startswith("kept the bridge-pointer")]
    assert [r.levelno for r in kept] == [level]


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
