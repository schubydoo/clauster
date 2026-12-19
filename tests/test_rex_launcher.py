"""The Rex launcher's client and screen reading (`claude.pty_launcher: rex`, TASK-636).

No real Rex runs here: the `rex` tool is the fixture stub `tests/fixtures/fake_rex/rex`,
or `RexClient.call` is replaced by a small in-memory server.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from clauster import rex_launcher
from clauster.rex_launcher import Readiness, RexClient, RexError

FAKE_REX_DIR = Path(__file__).parent / "fixtures" / "fake_rex"
FAKE_REX = FAKE_REX_DIR / "rex"
_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake rex stub is a POSIX script"
)
_RULE = chr(0x2500)  # the box-drawing rule claude draws around its prompt
_PROMPT = chr(0x276F)
_DOT = chr(0xB7)
_SESSION = "session_01TESTPTYSESSIONAAAAA"


class _Server:
    """Answer `RexClient.call` from canned per-method results, recording each call."""

    def __init__(self, results: dict[str, object]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        result = self.results.get(method, {})
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result(params)
        return result  # type: ignore[return-value]


def _client(monkeypatch, results: dict[str, object]) -> tuple[RexClient, _Server]:
    server = _Server(results)
    client = RexClient(binary=str(FAKE_REX), env={})
    monkeypatch.setattr(client, "call", server.call)
    return client, server


# ----- names and the credential refusal ------------------------------------------------


def test_session_label_is_prefixed() -> None:
    assert rex_launcher.session_label("alpha") == "clauster:alpha"


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "DB_PASSWORD",
        "MYSQL_PASSWD",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "OPENAI_APIKEY",
        "SSH_PRIVATE_KEY",
        "SESSION_COOKIE",
        "SIGNING_KEY",
        "KEY",
        "anthropic_api_key",
        "GH_PAT",
        "PROXY_AUTH",
        "SENTRY_DSN",
        "DATABASE_URL",
    ],
)
def test_credential_env_names_catches_credential_shaped_names(name: str) -> None:
    assert rex_launcher.credential_env_names({name: "x", "PATH": "/bin"}) == [name]


@pytest.mark.parametrize(
    "name", ["PATH", "HOME", "TERM", "SSH_AUTH_SOCK", "KEYBOARD_LAYOUT", "MONKEY", "LANG"]
)
def test_credential_env_names_leaves_ordinary_names(name: str) -> None:
    assert rex_launcher.credential_env_names({name: "x"}) == []


def test_credential_refusal_names_the_variables_and_never_a_value() -> None:
    env = {"GH_TOKEN": "ghp_secretvalue", "ANTHROPIC_API_KEY": "sk-ant-secretvalue"}
    text = rex_launcher.credential_refusal(rex_launcher.credential_env_names(env))
    assert "ANTHROPIC_API_KEY, GH_TOKEN" in text
    assert "claude.pty_launcher to native" in text
    assert "secretvalue" not in text


# ----- reading the screen -------------------------------------------------------------


def test_scan_screen_reads_the_connect_url_even_at_the_very_end() -> None:
    seen = rex_launcher.scan_screen(
        f"/remote-control is active - Continue at https://claude.ai/code/{_SESSION}",
        debug_log=None,
        url_due=False,
        seen_id=_SESSION,
    )
    assert seen == Readiness(
        state="ready", connect_url=f"https://claude.ai/code/{_SESSION}", session_id=_SESSION
    )


@pytest.mark.parametrize("after", ["", "   ", "\n"])
def test_scan_screen_holds_an_id_until_the_next_read_shows_it_again(after: str) -> None:
    # A read can land while claude still draws the id: the screen then ends in a part of it,
    # or in blank cells after that part, and either looks complete.
    part = _SESSION[:14]
    seen = rex_launcher.scan_screen(
        f"Continue at https://claude.ai/code/{part}{after}",
        debug_log=None,
        url_due=True,
        seen_id=None,
    )
    assert seen == Readiness(state="starting", session_id=part)
    # The next read shows more of the id: a new candidate, still not ready.
    seen = rex_launcher.scan_screen(
        f"Continue at https://claude.ai/code/{_SESSION}",
        debug_log=None,
        url_due=True,
        seen_id=seen.session_id,
    )
    assert seen == Readiness(state="starting", session_id=_SESSION)


def test_await_ready_waits_out_a_url_split_across_two_reads(monkeypatch) -> None:
    monkeypatch.setattr(rex_launcher, "_POLL_INTERVAL", 0.0)
    reads = iter(
        [
            {"content": f"Continue at https://claude.ai/code/{_SESSION[:14]}"},
            {"content": f"Continue at https://claude.ai/code/{_SESSION}"},
            {"content": f"Continue at https://claude.ai/code/{_SESSION}\n"},
        ]
    )
    client, _ = _client(monkeypatch, {"com.superlogical.terminal.format": lambda _p: next(reads)})
    far = time.monotonic() + 60
    seen = rex_launcher.await_ready(
        client, "s", "b", bridge_alive=lambda: True, debug_log=None, url_deadline=far, until=far
    )
    assert seen.state == "ready" and seen.session_id == _SESSION


def test_scan_screen_is_starting_until_the_url_is_due_then_ready_without_a_link() -> None:
    assert rex_launcher.scan_screen(
        "booting", debug_log=None, url_due=False, seen_id=None
    ).state == ("starting")
    assert rex_launcher.scan_screen(
        "booting", debug_log=None, url_due=True, seen_id=None
    ) == Readiness(state="ready")


def test_scan_screen_reads_the_login_screen_as_an_error() -> None:
    text = (
        "Welcome to Claude Code\n\nLet's get started.\n\n"
        "Choose the text style that looks best with your terminal\n"
    )
    seen = rex_launcher.scan_screen(text, debug_log=None, url_due=False, seen_id=None)
    assert seen.state == "error"
    assert seen.error == rex_launcher.pty_keeper._LOGIN_SCREEN_ERROR


def test_scan_screen_reads_the_settings_error_screen_as_an_error() -> None:
    text = (
        f"{_RULE * 4}\n  Settings Error \n\n  /srv/alpha/.claude/settings.json\n"
        "  permissions.defaultMode: Invalid value.\n\n"
        "  Files with errors are skipped entirely, not just the invalid settings.\n\n"
        "  1. Fix with Claude\n  2. Exit and fix manually\n"
        "  3. Continue without these settings\n"
    )
    seen = rex_launcher.scan_screen(text, debug_log=None, url_due=False, seen_id=None)
    assert seen.state == "error"
    assert "permissions.defaultMode: Invalid value." in (seen.error or "")


def test_scan_screen_reads_not_logged_in_as_an_error_only_with_the_debug_log_line(
    tmp_path,
) -> None:
    # A prompt box (rule, input line, rule) with the notice in its status line, as Rex's
    # `format text` renders claude's screen.
    text = f"{_RULE * 80}\n{_PROMPT} \n{_RULE * 80}\n  Not logged in {_DOT} run /login\n"
    log = tmp_path / "debug.log"
    log.write_text("nothing here\n", encoding="utf-8")
    assert (
        rex_launcher.scan_screen(text, debug_log=log, url_due=True, seen_id=None).state == "ready"
    )
    log.write_text(
        "2026-01-01T00:00:00.000Z [WARN] Remote Control requires a claude.ai subscription. "
        "--remote-control ignored.\n",
        encoding="utf-8",
    )
    seen = rex_launcher.scan_screen(text, debug_log=log, url_due=True, seen_id=None)
    assert seen.state == "error"
    assert seen.error == rex_launcher.pty_keeper._NOT_LOGGED_IN_ERROR
    # Before the URL timeout the same screen is still a starting bridge.
    assert (
        rex_launcher.scan_screen(text, debug_log=log, url_due=False, seen_id=None).state
        == "starting"
    )


# ----- the bridge pid -----------------------------------------------------------------


@pytest.fixture
def sleeper(tmp_path):
    """A live process whose argv carries `--debug-file <tmp>/debug.log`."""
    debug = tmp_path / "debug.log"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "--debug-file", str(debug)]
    )
    try:
        yield proc, debug
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_is_bridge_with_debug_log_matches_only_this_spawns_log(sleeper, tmp_path) -> None:
    proc, debug = sleeper
    assert rex_launcher.is_bridge_with_debug_log(proc.pid, debug) is True
    assert rex_launcher.is_bridge_with_debug_log(proc.pid, tmp_path / "other.log") is False


def test_is_bridge_with_debug_log_is_false_for_a_gone_pid() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass", "--debug-file", "x"])
    proc.wait(timeout=10)
    assert rex_launcher._process_cmdline(proc.pid) is None
    assert rex_launcher.is_bridge_with_debug_log(proc.pid, Path("x")) is False


def test_process_cmdline_is_none_for_a_zombie() -> None:
    import psutil

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.Error:
                pytest.skip("this platform reaped the child before it could be seen")
            time.sleep(0.02)
        assert rex_launcher._process_cmdline(proc.pid) is None
    finally:
        proc.wait(timeout=10)


def test_bridge_pid_returns_the_pid_once_the_tab_runs_this_bridge(monkeypatch, sleeper) -> None:
    proc, debug = sleeper
    client, _ = _client(
        monkeypatch,
        {"com.superlogical.terminal.process": {"child": {"pid": proc.pid}, "last_exit": None}},
    )
    assert client.bridge_pid("s", "b", debug) == proc.pid


def test_bridge_pid_is_none_when_the_program_exited(monkeypatch, tmp_path) -> None:
    client, _ = _client(
        monkeypatch,
        {"com.superlogical.terminal.process": {"child": None, "last_exit": {"exit_code": 1}}},
    )
    assert client.bridge_pid("s", "b", tmp_path / "debug.log") is None


def test_bridge_pid_raises_when_the_tab_never_runs_this_bridge(monkeypatch, sleeper) -> None:
    proc, _ = sleeper
    monkeypatch.setattr(rex_launcher, "_POLL_INTERVAL", 0.01)
    client, server = _client(
        monkeypatch,
        {"com.superlogical.terminal.process": {"child": {"pid": proc.pid}, "last_exit": None}},
    )
    with pytest.raises(RexError, match="did not become this bridge"):
        client.bridge_pid("s", "b", Path("/elsewhere/debug.log"), timeout=0.05)
    assert len(server.calls) >= 2  # it looked again before it gave up


# ----- the client against a canned server ---------------------------------------------


def test_project_session_prefers_the_stored_id_while_the_server_has_it(monkeypatch) -> None:
    sessions = {"sessions": [{"session_id": "s1", "label": "clauster:alpha"}, "junk"]}
    client, server = _client(monkeypatch, {"session.list": sessions})
    assert client.project_session("alpha", "s1") == "s1"
    assert [m for m, _ in server.calls] == ["session.list"]


def test_project_session_falls_back_to_the_label_then_creates(monkeypatch) -> None:
    sessions = {
        "sessions": [
            {"session_id": "other", "label": "clauster"},
            {"session_id": "s2", "label": "clauster:alpha"},
        ]
    }
    client, server = _client(monkeypatch, {"session.list": sessions})
    assert client.project_session("alpha", "gone") == "s2"
    client, server = _client(
        monkeypatch, {"session.list": {"sessions": []}, "session.create": {"session_id": "s3"}}
    )
    assert client.project_session("alpha", None) == "s3"
    assert server.calls[-1] == ("session.create", {"label": "clauster:alpha"})


def test_project_session_fails_closed_when_create_returns_no_id(monkeypatch) -> None:
    client, _ = _client(monkeypatch, {"session.list": {}, "session.create": {}})
    with pytest.raises(RexError, match="no session_id"):
        client.project_session("alpha", None)


def test_open_bridge_tab_starts_the_argv_with_no_shell(monkeypatch, tmp_path) -> None:
    client, server = _client(monkeypatch, {"session.new_window": {"block_ids": ["b1"]}})
    block = client.open_bridge_tab(
        "s1",
        label="alpha",
        argv=["/abs/claude", "--remote-control", "alpha"],
        cwd=tmp_path,
        env={"HOME": "/home/x"},
        idempotency_key="k" * 200,
    )
    assert block == "b1"
    method, params = server.calls[0]
    assert method == "session.new_window"
    assert params["focus"] is False
    assert len(params["idempotency_key"]) == 128
    block_spec = params["layout"]["block"]
    assert block_spec["flavor"] == rex_launcher.TERMINAL_FLAVOR
    options = block_spec["options"]
    assert options["shell"] == "none"
    assert options["command"] == ["/abs/claude", "--remote-control", "alpha"]
    assert options["cwd"] == str(tmp_path)
    assert options["env"] == {"HOME": "/home/x"}
    assert options["exit"] == {"on_completion": False}


def test_open_bridge_tab_closes_a_tab_the_failed_call_made(monkeypatch, tmp_path) -> None:
    # A call that timed out may still have made the tab: the unique label finds it, and it
    # is closed, so no bridge runs with no row. A tab with another label is left alone.
    blocks = {
        "blocks": [
            {"block_id": "mine", "label": "alpha [1234abcd]"},
            {"block_id": "other", "label": "alpha [99999999]"},
        ]
    }
    client, server = _client(
        monkeypatch,
        {"session.new_window": RexError("timed out"), "session.list_blocks": blocks},
    )
    with pytest.raises(RexError, match="timed out"):
        client.open_bridge_tab(
            "s1", label="alpha [1234abcd]", argv=["x"], cwd=tmp_path, env={}, idempotency_key="k"
        )
    assert ("block.close", {"session_id": "s1", "block_id": "mine"}) in server.calls
    assert ("block.close", {"session_id": "s1", "block_id": "other"}) not in server.calls
    assert [m for m, _ in server.calls].count("session.new_window") == 1


def test_open_bridge_tab_failure_survives_a_failed_look(monkeypatch, tmp_path, caplog) -> None:
    client, _ = _client(
        monkeypatch,
        {"session.new_window": RexError("refused"), "session.list_blocks": RexError("down")},
    )
    with pytest.raises(RexError, match="refused"):
        client.open_bridge_tab(
            "s1", label="a", argv=["x"], cwd=tmp_path, env={}, idempotency_key="k"
        )
    assert "could not look for the tab of a failed Rex launch" in caplog.text


def test_open_bridge_tab_fails_closed_with_no_block_id(monkeypatch, tmp_path) -> None:
    client, _ = _client(monkeypatch, {"session.new_window": {"block_ids": []}})
    with pytest.raises(RexError, match="no block id"):
        client.open_bridge_tab(
            "s1", label="a", argv=["x"], cwd=tmp_path, env={}, idempotency_key="k"
        )


def test_check_server_names_an_unreachable_server(monkeypatch) -> None:
    client, _ = _client(monkeypatch, {"server.whoami": RexError("exit 1: no socket")})
    with pytest.raises(RexError, match="Rex server is not reachable: exit 1: no socket"):
        client.check_server()


def test_exit_reason_carries_the_exit_code_and_the_redacted_screen_tail(monkeypatch) -> None:
    token = "session_01ABCDEFGHJKMNPQRSTVWXYZ"
    client, _ = _client(
        monkeypatch,
        {
            "com.superlogical.terminal.process": {"last_exit": {"exit_code": 2}},
            "com.superlogical.terminal.format": {"content": f"boom {token}\n"},
        },
    )
    reason = client.exit_reason("s", "b") or ""
    assert "exit code 2" in reason and "boom" in reason
    assert token not in reason


def test_exit_reason_redacts_a_secret_that_straddles_the_cut() -> None:
    # The screen tail is cut to 1500 characters. A session id that starts before the cut
    # and ends after it must still be masked, so the redaction runs on the whole screen.
    token = "session_01ABCDEFGHJKMNPQRSTVWXYZ"
    screen = "start " + token + " " + "." * 1490
    cut = len(screen) - 1500
    assert screen.index(token) < cut < screen.index(token) + len(token)  # the cut splits it

    class _C(RexClient):
        def block_call(self, method, *_a, **_k):
            if method == "process":
                return {"last_exit": {"exit_code": 1}}
            return {"content": screen}

    reason = _C(binary="rex", env={}).exit_reason("s", "b") or ""
    assert token[-9:] not in reason
    assert "exit code 1" in reason


def test_exit_reason_is_none_with_nothing_to_say_and_the_error_when_rex_fails(
    monkeypatch,
) -> None:
    client, _ = _client(
        monkeypatch,
        {
            "com.superlogical.terminal.process": {"last_exit": None},
            "com.superlogical.terminal.format": {"content": None},
        },
    )
    assert client.exit_reason("s", "b") is None
    client, _ = _client(monkeypatch, {"com.superlogical.terminal.process": RexError("gone")})
    assert client.exit_reason("s", "b") == "gone"


def test_close_tab_calls_block_close(monkeypatch) -> None:
    client, server = _client(monkeypatch, {})
    client.close_tab("s", "b")
    assert server.calls == [("block.close", {"session_id": "s", "block_id": "b"})]


@pytest.mark.parametrize(
    ("results", "closed"),
    [
        # The session and the tab are both there: the bridge was not closed by a person.
        (
            {
                "session.list": {"sessions": [{"session_id": "s"}]},
                "session.list_blocks": {"blocks": [{"block_id": "b"}]},
            },
            False,
        ),
        # The session answers and the tab is gone: a person closed it.
        (
            {
                "session.list": {"sessions": [{"session_id": "s"}]},
                "session.list_blocks": {"blocks": [{"block_id": "other"}]},
            },
            True,
        ),
        # The whole session is gone while the server answers: Rex closes a session with its
        # last tab when its "Closing last tab" setting says so, and a restarted server
        # brings its sessions back, so this was a person too.
        ({"session.list": {"sessions": []}}, True),
        # The server does not answer: Rex cannot say.
        ({"session.list": RexError("no server")}, False),
    ],
)
def test_tab_closed_is_true_only_when_rex_says_the_tab_is_gone(
    monkeypatch, results, closed
) -> None:
    client, _ = _client(monkeypatch, results)
    assert client.tab_closed("s", "b") is closed


def test_await_ready_retries_a_failed_read_then_returns_the_url(monkeypatch) -> None:
    monkeypatch.setattr(rex_launcher, "_POLL_INTERVAL", 0.0)
    reads = iter(
        [
            RexError("busy"),
            {"content": "loading"},
            {"content": f"https://claude.ai/code/{_SESSION} "},
            RexError("busy"),  # a failed read between two that show the id keeps it
            {"content": f"https://claude.ai/code/{_SESSION} "},
        ]
    )

    def _format(_params):
        nxt = next(reads)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    client, _ = _client(monkeypatch, {"com.superlogical.terminal.format": _format})
    far = time.monotonic() + 60
    seen = rex_launcher.await_ready(
        client, "s", "b", bridge_alive=lambda: True, debug_log=None, url_deadline=far, until=far
    )
    assert seen.state == "ready" and seen.session_id == _SESSION


def test_await_ready_reports_an_exited_bridge_and_a_timeout(monkeypatch) -> None:
    monkeypatch.setattr(rex_launcher, "_POLL_INTERVAL", 0.0)
    client, _ = _client(monkeypatch, {"com.superlogical.terminal.format": {"content": "x"}})
    far = time.monotonic() + 60
    seen = rex_launcher.await_ready(
        client, "s", "b", bridge_alive=lambda: False, debug_log=None, url_deadline=far, until=far
    )
    assert seen.state == "exited"
    seen = rex_launcher.await_ready(
        client, "s", "b", bridge_alive=lambda: True, debug_log=None, url_deadline=far, until=0.0
    )
    assert seen.state == "starting"


# ----- resolving and calling the rex tool ---------------------------------------------


def test_resolve_fails_closed_on_windows(monkeypatch) -> None:
    monkeypatch.setattr(rex_launcher.sys, "platform", "win32")
    with pytest.raises(RexError, match="only on Linux and macOS"):
        RexClient.resolve(path=str(FAKE_REX_DIR), env={})


@_POSIX_ONLY  # Windows refuses before the lookup (the win32 test above)
def test_resolve_fails_closed_when_rex_is_missing(tmp_path) -> None:
    with pytest.raises(RexError, match="rex command was not found"):
        RexClient.resolve(path=str(tmp_path), env={})


@_POSIX_ONLY
def test_resolve_finds_rex_on_the_given_path_as_an_absolute_path() -> None:
    client = RexClient.resolve(path=str(FAKE_REX_DIR), env={})
    assert Path(client._binary).is_absolute()
    assert Path(client._binary) == FAKE_REX


def _cli(tmp_path, **env: str) -> tuple[RexClient, Path]:
    log = tmp_path / "rex-calls.jsonl"
    full = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "FAKE_REX_LOG": str(log)}
    full.update(env)
    return RexClient(binary=str(FAKE_REX), env=full), log


@_POSIX_ONLY
def test_call_sends_the_parameters_on_stdin_and_returns_the_json_result(tmp_path) -> None:
    client, log = _cli(tmp_path, FAKE_REX_RESULT='{"session_id": "s1"}')
    params = {
        "label": 'clauster:it\'s "quoted"; $(echo no)',
        "env": {"DB_HOST_VALUE": "a-value-other-users-must-not-read"},
    }
    assert client.call("session.create", params) == {"session_id": "s1"}
    record = json.loads(log.read_text(encoding="utf-8"))
    # A list argv with no parameter in it: the argv of a process is readable by every
    # local user, so the parameters (which can hold the bridge's environment) go on stdin.
    assert record["argv"] == ["api", "call", "session.create", "-"]
    assert record["params"] == params
    assert record["env_home"] == str(tmp_path)  # the call ran with the env it was given
    # And never with autostart: a missing server is an error, not a new hidden server.
    assert record["autostart"] == "0"


@_POSIX_ONLY
def test_call_fails_closed_with_the_redacted_tail_of_the_tools_error(tmp_path) -> None:
    token = "session_01ABCDEFGHJKMNPQRSTVWXYZ"
    client, _ = _cli(tmp_path, FAKE_REX_MODE="fail", FAKE_REX_STDERR=f"no server for {token}")
    with pytest.raises(RexError, match=r"failed \(exit 3\): no server for") as exc:
        client.call("server.whoami", {})
    assert token not in str(exc.value)


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("mode", "match"),
    [("not_json", "not JSON"), ("not_object", "not an object")],
)
def test_call_fails_closed_on_output_it_cannot_read(tmp_path, mode, match) -> None:
    client, _ = _cli(tmp_path, FAKE_REX_MODE=mode)
    with pytest.raises(RexError, match=match):
        client.call("session.list", {})


@_POSIX_ONLY
def test_call_fails_closed_on_a_timeout(tmp_path, monkeypatch) -> None:
    slow, _ = _cli(tmp_path, FAKE_REX_MODE="slow", FAKE_REX_SLOW="5")
    client = RexClient(binary=slow._binary, env=slow._env, timeout=0.3)
    with pytest.raises(RexError, match="could not run"):
        client.call("session.list", {})


def test_call_fails_closed_when_the_binary_cannot_run(tmp_path) -> None:
    client = RexClient(binary=str(tmp_path / "no-such-rex"), env={})
    with pytest.raises(RexError, match="could not run"):
        client.call("server.whoami", {})
