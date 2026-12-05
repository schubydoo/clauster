"""CLI-driven MCP add/remove/edit + enable/disable (#769), over the #766 Foundation.

Three layers, mirroring the module split:

* :mod:`clauster.config_write_mcp_cli` unit tests — every ``claude mcp`` invocation
  is fully STUBBED via an injected ``run`` callable (never the real binary/account):
  exact argv, cwd, and env are asserted, proving a secret rides the child env (or
  never leaves the process at all) and never argv.
* :mod:`clauster.config_write_mcp`'s #769 additions — the approval-list validator/
  read/write, and the secret-safe single-entry merge writers (the CLI-bypass path).
* The gated ``/api/config-write/mcp/*`` routes — exercised through a *fake* `claude`
  binary (``tests/fixtures/fake_claude/claude``'s ``mcp`` subcommand, scripted via
  env vars), never the real CLI, under the autouse HOME-isolation fixture.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clauster import claude_cli
from clauster import config_write as cw
from clauster import config_write_mcp as mcp
from clauster import config_write_mcp_cli as mcp_cli
from clauster.app import create_app
from clauster.claude_json import claude_project_key
from clauster.config import load_config

# The fake `claude` stub is an extensionless POSIX shebang script; Windows CreateProcess
# can't launch it directly ([WinError 193]), so on Windows the tests point at the same-named
# `.cmd` wrapper (`_WIN_STUB_SUFFIX`), which shells it through `python` — the established
# idiom in test_ops.py / test_provisioning.py. The route tests that spawn the real
# `claude mcp` subprocess then run on every platform (the pure-unit tests that inject a fake
# `run=` callable were already cross-platform).
_WIN_STUB_SUFFIX = ".cmd" if sys.platform == "win32" else ""
FAKE_CLAUDE = (
    Path(__file__).resolve().parent / "fixtures" / "fake_claude" / f"claude{_WIN_STUB_SUFFIX}"
)


def _fake_run(rc: int = 0, stdout: str = "", stderr: str = ""):
    """Build a fake subprocess-runner + its call log, for injecting as ``run=``."""
    calls: list[dict] = []

    def run(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": kwargs})
        return subprocess.CompletedProcess(list(argv), rc, stdout=stdout, stderr=stderr)

    return run, calls


# --- record_cli_argv (#958 P6 argv capture) ----------------------------------------


def test_record_cli_argv_noop_without_sink() -> None:
    # No active sink -> no-op, never raises (the CLI runs normally, uncaptured).
    cw.record_cli_argv("mcp", ["add-json", "srv"])


def test_record_cli_argv_captures_and_redacts() -> None:
    sink: list = []
    token = cw.cli_argv_sink.set(sink)
    try:
        cw.record_cli_argv("plugin", ["marketplace", "add", "${MARKET_TOKEN}"])
    finally:
        cw.cli_argv_sink.reset(token)
    assert sink[0][:3] == ["plugin", "marketplace", "add"]
    # A ${…} interpolation is masked in place (defense-in-depth) — never the raw value.
    assert "${MARKET_TOKEN}" not in sink[0][3] and cw.REDACTION_SENTINEL in sink[0][3]


def test_record_cli_argv_masks_json_entry_values() -> None:
    sink: list = []
    token = cw.cli_argv_sink.set(sink)
    try:
        cw.record_cli_argv(
            "mcp",
            [json.dumps({"command": "npx", "args": ["--k", "sk-secret"]}), "{not valid json"],
        )
    finally:
        cw.cli_argv_sink.reset(token)
    m = cw.REDACTION_SENTINEL
    # A JSON entry is recorded shape-only — every value masked, keys/structure kept — so a
    # secret under a benign key (`args`) never leaks.
    assert json.loads(sink[0][1]) == {"command": m, "args": [m, m]}
    assert "sk-secret" not in json.dumps(sink[0])
    # A `{`-leading arg that isn't valid JSON falls back to line redaction (unchanged here).
    assert sink[0][2] == "{not valid json"


# --- entry_needs_direct_write (routing predicate) -----------------------------------


def test_entry_needs_direct_write_detects_secret_keyed_env() -> None:
    assert mcp_cli.entry_needs_direct_write({"command": "x", "env": {"API_TOKEN": "sk-real"}})


def test_entry_needs_direct_write_detects_secretish_header() -> None:
    assert mcp_cli.entry_needs_direct_write(
        {"type": "http", "url": "https://x/mcp", "headers": {"Authorization": "Bearer sk-x"}}
    )


def test_entry_needs_direct_write_false_for_clean_entry() -> None:
    # A stdio entry with no args, and a remote url with only a path (no userinfo/query/
    # fragment), carry nothing that could land a secret on argv -> the CLI path is fine.
    assert not mcp_cli.entry_needs_direct_write({"command": "x"})
    assert not mcp_cli.entry_needs_direct_write(
        {"type": "http", "url": "https://mcp.vendor.com/v1"}
    )


def test_entry_needs_direct_write_true_for_url_query_credential() -> None:
    # F4: a credential in the url QUERY (`?api_key=…`) reaches `add-json` as an ordinary
    # argv token (ps/proc-visible). redact_secrets misses it (no `@`, benign key), so the
    # predicate must route it to the direct writer.
    entry = {"type": "http", "url": "https://mcp.vendor.com/v1?api_key=sk-live-query"}
    assert cw.redact_secrets(entry) == entry  # redaction heuristic misses it
    assert mcp_cli.entry_needs_direct_write(entry)  # but the predicate routes it away


def test_entry_needs_direct_write_true_for_url_userinfo() -> None:
    # A `user:pass@host` url carries a credential in its userinfo.
    assert mcp_cli.entry_needs_direct_write(
        {"type": "http", "url": "https://user:pass@mcp.vendor.com/v1"}
    )


def test_entry_needs_direct_write_true_for_url_fragment_credential() -> None:
    # F4 (fragment case): a credential in the url FRAGMENT (`#api_key=…`) also rides argv,
    # and redact_secrets misses it just like the query case -> route to the direct writer.
    entry = {"type": "http", "url": "https://mcp.vendor.com/v1#api_key=sk-live-frag"}
    assert cw.redact_secrets(entry) == entry  # redaction heuristic misses it (gap is real)
    assert mcp_cli.entry_needs_direct_write(entry)  # but the predicate routes it away


def test_entry_needs_direct_write_true_for_unparseable_url() -> None:
    # A url urlsplit cannot parse (unterminated IPv6 bracket) -> fail closed, keep it off
    # the CLI rather than trust a value we could not inspect.
    assert mcp_cli.entry_needs_direct_write({"type": "http", "url": "http://[::1"})


def test_entry_needs_direct_write_true_for_nonempty_args() -> None:
    # F4 (args case): a token can hide in a stdio args element (`--api-key sk-…`), which
    # add-json serializes into argv. redact_secrets misses it -> route it to the direct
    # writer. (An empty/absent args list stays on the CLI — see the clean-entry test.)
    entry = {"command": "npx", "args": ["--api-key", "sk-live-args"]}
    assert cw.redact_secrets(entry) == entry  # redaction heuristic misses it
    assert mcp_cli.entry_needs_direct_write(entry)


def test_entry_needs_direct_write_false_for_path_only_url_is_conscious_boundary() -> None:
    # SCOPE BOUNDARY: a secret in the url PATH is a KNOWN uncovered residual. Every hosted
    # MCP url has a path, so routing all path-bearing urls off the CLI needs a broader
    # allowlist redesign (follow-up). This asserts the deliberate non-coverage so a future
    # change here is a conscious one, not an accident.
    assert not mcp_cli.entry_needs_direct_write(
        {"type": "http", "url": "https://mcp.vendor.com/mcp/sk-live-inpath/sse"}
    )


def test_entry_needs_direct_write_true_for_interpolation_placeholder() -> None:
    # A `${VAR}` placeholder is secret-SHAPED (conservative masking direction) even
    # though it holds no literal value -- it still gets routed away from the CLI.
    assert mcp_cli.entry_needs_direct_write({"command": "x", "env": {"TOKEN": "${MY_TOKEN}"}})


@pytest.mark.parametrize(
    "entry",
    [
        # HIGH must-fix: a real secret under a BENIGN key — redact_secrets (key-name
        # detection) misses these, so they must still be forced off the CLI argv.
        {"command": "srv", "env": {"DEPLOY_KEY": "AKIAEXAMPLE1234567890"}},
        {"command": "srv", "env": {"GH_PAT": "ghp_exampletokenvalue000"}},
        {"type": "http", "url": "https://x/mcp", "headers": {"X-Custom": "Bearer sk-benignkey"}},
    ],
)
def test_entry_needs_direct_write_true_for_benign_keyed_env_or_headers(entry: dict) -> None:
    # redact_secrets alone would NOT flag these (proving the key-name gap is real),
    # yet the routing predicate must — err toward has-secret on any env/headers value.
    assert cw.redact_secrets(entry) == entry  # key-name detection misses it
    assert mcp_cli.entry_needs_direct_write(entry)  # but the predicate still routes it away


def test_entry_needs_direct_write_false_for_empty_env_and_headers() -> None:
    # An empty (or blank-valued) env/headers block carries no secret -> CLI path is fine.
    assert not mcp_cli.entry_needs_direct_write({"command": "x", "env": {}})
    assert not mcp_cli.entry_needs_direct_write({"command": "x", "env": {"K": ""}})


# --- TASK-449.8: routing of the newly accepted fields ------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        # A headersHelper is a shell command that may print a literal token.
        {"type": "http", "url": "https://x/mcp", "headersHelper": "echo token"},
        {"type": "ws", "url": "wss://x/s", "headersHelper": "/opt/h.sh"},
        # A sentinel means "keep stored"; only the direct writer's merge honors it. The CLI
        # would store the literal "********" (this was already true for a masked url).
        {"type": "http", "url": cw.REDACTION_SENTINEL},
        {"type": "http", "url": "https://x/mcp", "oauth": {"clientId": cw.REDACTION_SENTINEL}},
        {"command": "x", "timeout": 1000, "env": {"K": cw.REDACTION_SENTINEL}},
        # oauth values: a ${VAR} or a credential-bearing metadata URL stays off argv.
        {"type": "http", "url": "https://x/mcp", "oauth": {"clientId": "${CLIENT_ID}"}},
        {
            "type": "http",
            "url": "https://x/mcp",
            "oauth": {"authServerMetadataUrl": "https://a.example.com/meta?key=k"},
        },
        {
            "type": "http",
            "url": "https://x/mcp",
            "oauth": {"authServerMetadataUrl": "https://u:p@a.example.com/meta"},
        },
        # A non-permission value under a secret-shaped tool name keeps the key-name check.
        {"type": "http", "url": "https://x/mcp", "toolPermissions": {"get_token": "sk-x"}},
    ],
)
def test_entry_needs_direct_write_true_for_new_secret_bearing_shapes(entry: dict) -> None:
    assert mcp_cli.entry_needs_direct_write(entry)


@pytest.mark.parametrize(
    "entry",
    [
        # A public OAuth client ID, port, scopes and a plain metadata URL may ride argv
        # (the docs pass --client-id on the command line); the `oauth` key's own `auth`
        # substring must not force the direct writer, which cannot deliver --client-secret.
        {
            "type": "http",
            "url": "https://x/mcp",
            "oauth": {
                "clientId": "my-client",
                "callbackPort": 8080,
                "authServerMetadataUrl": "https://auth.example.com/.well-known/oauth",
                "scopes": "a b",
            },
        },
        {
            "type": "sse",
            "url": "https://x/sse",
            "timeout": 600000,
            "request_timeout_ms": 1000,
            "alwaysLoad": True,
            "bareElicitationCapability": True,
        },
        {"type": "ws", "url": "wss://x/s", "alwaysLoad": False},
        # CLI-parsed fields; a secret-shaped TOOL name must not count as a secret hint.
        {
            "type": "http",
            "url": "https://x/mcp",
            "tools": [{"name": "get_token", "permission_policy": "always_ask"}],
            "toolPermissions": {"get_token": "ask"},
            "displayName": "Nice",
            "discoveryCache": True,
            "role": "comms",
            "oauth": {"clientId": "c", "xaa": True},
        },
    ],
)
def test_entry_needs_direct_write_false_for_non_secret_new_fields(entry: dict) -> None:
    assert not mcp_cli.entry_needs_direct_write(entry)


def test_entry_needs_direct_write_finds_a_sentinel_nested_in_a_list() -> None:
    # The predicate is public and `cli_add_server` calls it BEFORE validating, so it must
    # find a sentinel at any depth, including inside a list under a key it does not know.
    assert mcp_cli.entry_needs_direct_write(
        {"command": "x", "extra": [{"v": cw.REDACTION_SENTINEL}]}
    )
    # A plain value nested in a list does not (under a known key: since TASK-524 an
    # unknown key goes to the direct writer by itself).
    assert not mcp_cli.entry_needs_direct_write(
        {"type": "http", "url": "https://x.example/", "tools": [{"name": "plain"}]}
    )


# --- cli_add_server: argv shape, secret refusal, error classification --------------


def test_cli_add_server_builds_expected_argv(tmp_path: Path) -> None:
    run, calls = _fake_run(rc=0, stdout="Added stdio MCP server srv to project config")
    mcp_cli.cli_add_server(
        str(FAKE_CLAUDE), tmp_path, "srv", {"command": "node"}, "project", run=run
    )
    assert len(calls) == 1
    argv, kwargs = calls[0]["argv"], calls[0]["kwargs"]
    assert Path(argv[0]).name.startswith("claude")
    assert argv[1:] == [
        "mcp",
        "add-json",
        "srv",
        json.dumps({"command": "node"}),
        "--scope",
        "project",
    ]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs.get("shell", False) is False
    assert "MCP_CLIENT_SECRET" not in kwargs["env"]


def test_cli_add_server_client_secret_via_env_never_argv(tmp_path: Path) -> None:
    run, calls = _fake_run(rc=0, stdout="Added http MCP server remote to local config")
    mcp_cli.cli_add_server(
        str(FAKE_CLAUDE),
        tmp_path,
        "remote",
        {"type": "http", "url": "https://x/mcp"},
        "local",
        client_secret="sk-oauth-secret",
        run=run,
    )
    argv, kwargs = calls[0]["argv"], calls[0]["kwargs"]
    assert "sk-oauth-secret" not in argv
    assert "--client-secret" in argv
    assert kwargs["env"]["MCP_CLIENT_SECRET"] == "sk-oauth-secret"


def test_cli_add_server_refuses_entry_with_inline_env(tmp_path: Path) -> None:
    run, calls = _fake_run()
    with pytest.raises(ValueError, match="inline env/headers"):
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "srv",
            {"command": "x", "env": {"API_TOKEN": "sk-real-secret"}},
            "project",
            run=run,
        )
    assert calls == []  # never spawned


def test_cli_add_server_rejects_bad_shape_before_spawn(tmp_path: Path) -> None:
    run, calls = _fake_run()
    with pytest.raises(cw.InvalidCandidateError):
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": 5}, "project", run=run
        )
    # An unknown key (TASK-524) is kept off argv: refused before any spawn too.
    with pytest.raises(ValueError, match="must not reach the CLI argv"):
        mcp_cli.cli_add_server(str(FAKE_CLAUDE), tmp_path, "srv", {"bogus": 1}, "project", run=run)
    assert calls == []


def test_cli_add_server_already_exists_maps_to_server_exists_error(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr="MCP server srv already exists in .mcp.json")
    with pytest.raises(mcp.ServerExistsError):
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "x"}, "project", run=run
        )


def test_cli_add_server_other_failure_maps_to_mcp_cli_error(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr="boom: disk full")
    with pytest.raises(mcp_cli.McpCliError):
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "x"}, "project", run=run
        )


def test_cli_add_server_error_detail_is_redacted(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr="TOKEN: sk-should-not-leak\nother line")
    with pytest.raises(mcp_cli.McpCliError) as exc_info:
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "x"}, "project", run=run
        )
    assert "sk-should-not-leak" not in str(exc_info.value)


# --- cli_remove_server ---------------------------------------------------------------


def test_cli_remove_server_builds_expected_argv(tmp_path: Path) -> None:
    run, calls = _fake_run(rc=0, stdout="Removed MCP server srv from project config")
    mcp_cli.cli_remove_server(str(FAKE_CLAUDE), tmp_path, "srv", "project", run=run)
    assert calls[0]["argv"][1:] == ["mcp", "remove", "srv", "--scope", "project"]


def test_cli_remove_server_not_found_raises_by_default(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr='No MCP server named "srv" in local scope')
    with pytest.raises(mcp.ServerNotFoundError):
        mcp_cli.cli_remove_server(str(FAKE_CLAUDE), tmp_path, "srv", "local", run=run)


def test_cli_remove_server_not_found_ignored_when_requested(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr='No MCP server named "srv" in local scope')
    mcp_cli.cli_remove_server(
        str(FAKE_CLAUDE), tmp_path, "srv", "local", ignore_missing=True, run=run
    )  # no raise


@pytest.mark.parametrize("name", ["--scope", "-e", "-", "a b", "x;y"])
def test_cli_remove_server_refuses_option_like_name_before_spawn(
    tmp_path: Path, name: str
) -> None:
    # A remove validates no entry, so the name check is the only guard before argv.
    run, calls = _fake_run(rc=0)
    with pytest.raises(cw.InvalidCandidateError):
        mcp_cli.cli_remove_server(str(FAKE_CLAUDE), tmp_path, name, "project", run=run)
    assert calls == []


def test_cli_remove_server_still_accepts_a_legacy_dotted_name(tmp_path: Path) -> None:
    # Earlier clauster versions stored dotted names; they must stay removable.
    run, calls = _fake_run(rc=0)
    mcp_cli.cli_remove_server(str(FAKE_CLAUDE), tmp_path, "srv.v2", "project", run=run)
    assert calls[0]["argv"][-4:] == ["remove", "srv.v2", "--scope", "project"]


# --- cli_edit_server: remove (ignore-missing) + re-add -----------------------------


def test_cli_edit_server_calls_remove_then_add(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        if argv[2] == "remove":
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr='No MCP server named "srv" in project scope'
            )
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    mcp_cli.cli_edit_server(
        str(FAKE_CLAUDE), tmp_path, "srv", {"command": "y"}, "project", run=run
    )
    assert len(calls) == 2
    assert calls[0][2] == "remove"
    assert calls[1][2] == "add-json"


def test_cli_edit_server_readd_failure_restores_prior(tmp_path: Path) -> None:
    # MUST-FIX #4: remove succeeds, re-add fails -> the prior definition is restored via
    # the injected `restore` closure (which returns True), and the error says so.
    restored: list[bool] = []

    def run(argv, **_kwargs):
        if argv[2] == "remove":
            return subprocess.CompletedProcess(argv, 0, stdout="removed", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom: re-add failed")

    def restore() -> bool:
        restored.append(True)
        return True  # a real prior existed and was restored

    with pytest.raises(mcp_cli.McpCliError, match="previous definition was restored"):
        mcp_cli.cli_edit_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "srv",
            {"command": "y"},
            "project",
            restore=restore,
            run=run,
        )
    assert restored == [True]  # restore WAS attempted


def test_cli_edit_server_readd_failure_no_prior_says_nothing_to_restore(tmp_path: Path) -> None:
    # GREPTILE P2a: remove succeeds (nothing there), re-add fails, restore reports NO prior
    # (returns False) -> the message must NOT falsely claim a restore; it says no server is
    # present / nothing to restore.
    def run(argv, **_kwargs):
        if argv[2] == "remove":
            return subprocess.CompletedProcess(argv, 0, stdout="removed", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    def restore() -> bool:
        return False  # no prior definition existed

    with pytest.raises(mcp_cli.McpCliError) as exc_info:
        mcp_cli.cli_edit_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "srv",
            {"command": "y"},
            "project",
            restore=restore,
            run=run,
        )
    msg = str(exc_info.value)
    assert "nothing to restore" in msg
    assert "restored" not in msg  # never falsely claim a restoration


def test_cli_edit_server_readd_and_restore_both_fail_surfaces_loss(tmp_path: Path) -> None:
    # remove succeeds, re-add fails, AND restore fails -> the error must explicitly state
    # the server is now missing (loss surfaced loudly, never silent-by-omission).
    def run(argv, **_kwargs):
        if argv[2] == "remove":
            return subprocess.CompletedProcess(argv, 0, stdout="removed", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    def restore() -> bool:
        raise RuntimeError("disk full")

    with pytest.raises(mcp_cli.McpCliError, match="now missing"):
        mcp_cli.cli_edit_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "srv",
            {"command": "y"},
            "project",
            restore=restore,
            run=run,
        )


def test_cli_edit_server_readd_failure_no_restore_surfaces_loss(tmp_path: Path) -> None:
    # remove succeeds, re-add fails, no restore closure given -> loss surfaced loudly.
    def run(argv, **_kwargs):
        if argv[2] == "remove":
            return subprocess.CompletedProcess(argv, 0, stdout="removed", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    with pytest.raises(mcp_cli.McpCliError, match="now missing"):
        mcp_cli.cli_edit_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "y"}, "project", run=run
        )


def test_cli_edit_server_addserver_valueerror_after_remove_triggers_restore(
    tmp_path: Path,
) -> None:
    # GREPTILE P2b: cli_add_server raises ValueError (entry needs the direct writer) — if
    # that fires AFTER the remove succeeded, cli_edit_server must catch it so `restore`
    # still runs (rather than the ValueError escaping and leaving the server deleted).
    restored: list[bool] = []

    # remove exits 0; the re-add never reaches the CLI because entry_needs_direct_write is
    # True -> cli_add_server raises ValueError before spawning.
    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    def restore() -> bool:
        restored.append(True)
        return True

    with pytest.raises(mcp_cli.McpCliError, match="previous definition was restored"):
        mcp_cli.cli_edit_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "srv",
            {"command": "y", "env": {"API_TOKEN": "sk-real"}},  # -> needs direct write
            "project",
            restore=restore,
            run=run,
        )
    assert restored == [True]  # the ValueError was caught and restore ran


# --- cli_reset_project_choices -------------------------------------------------------


def test_cli_reset_project_choices_builds_expected_argv(tmp_path: Path) -> None:
    run, calls = _fake_run(rc=0, stdout="reset")
    mcp_cli.cli_reset_project_choices(str(FAKE_CLAUDE), tmp_path, run=run)
    assert calls[0]["argv"][1:] == ["mcp", "reset-project-choices"]
    assert calls[0]["kwargs"]["cwd"] == str(tmp_path)


def test_cli_reset_project_choices_failure_raises_mcp_cli_error(tmp_path: Path) -> None:
    run, _calls = _fake_run(rc=1, stderr="boom")
    with pytest.raises(mcp_cli.McpCliError):
        mcp_cli.cli_reset_project_choices(str(FAKE_CLAUDE), tmp_path, run=run)


# --- spawn-level failure modes (validate-before-spawn) ------------------------------


def test_resolve_binary_not_found_propagates(tmp_path: Path) -> None:
    with pytest.raises(claude_cli.ClaudeNotFound):
        mcp_cli.cli_add_server(
            "definitely-not-a-real-binary-xyz", tmp_path, "srv", {"command": "x"}, "project"
        )


def test_run_timeout_raises_mcp_cli_error(tmp_path: Path) -> None:
    def run(argv, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    with pytest.raises(mcp_cli.McpCliError):
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "x"}, "project", run=run
        )


def test_run_oserror_raises_redacted_mcp_cli_error(tmp_path: Path) -> None:
    # A spawn OSError (e.g. exec of a non-executable) -> McpCliError, str(exc) redacted.
    def run(argv, **_kwargs):
        raise OSError("TOKEN: sk-should-not-leak")

    with pytest.raises(mcp_cli.McpCliError) as exc_info:
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE), tmp_path, "srv", {"command": "x"}, "project", run=run
        )
    assert "sk-should-not-leak" not in str(exc_info.value)
    assert "failed to run" in str(exc_info.value)


def test_run_timeout_message_never_leaks_argv(tmp_path: Path) -> None:
    # MUST-FIX #2: TimeoutExpired.__str__ embeds the whole command (incl. the entry JSON,
    # which for an OAuth add could carry a secret). The raised message must be built from
    # the verb only, never str(exc). Prove it: a secret-shaped value in the entry (routed
    # here only because we call cli_add_server directly with a client_secret) must not
    # appear in the error text.
    entry = {"type": "http", "url": "https://x/mcp"}

    def run(argv, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=30)

    with pytest.raises(mcp_cli.McpCliError) as exc_info:
        mcp_cli.cli_add_server(
            str(FAKE_CLAUDE),
            tmp_path,
            "remote",
            entry,
            "local",
            client_secret="sk-oauth-should-not-leak",  # noqa: S106 - test literal
            run=run,
        )
    msg = str(exc_info.value)
    assert "sk-oauth-should-not-leak" not in msg
    assert "https://x/mcp" not in msg  # the argv (entry JSON) is not in the message
    assert "add-json" in msg  # but the verb is
    assert "timed out" in msg


# --- MUST-FIX #3: server-name arg-injection validation (at the VALIDATOR level) -----


@pytest.mark.parametrize(
    "name",
    ["--scope", "--client-secret", "-e", "-s", "--transport", "-", "--"],
)
def test_validator_rejects_option_like_server_name(name: str) -> None:
    # A name that looks like a CLI option would be parsed by `claude mcp` as a flag
    # (arg-injection / positional shift, verified live). The structural validator must
    # reject it -> 422, nothing spawned. Tested at the validator (the fake stub ignores
    # argv semantics, so an end-to-end test couldn't prove the parser behavior).
    with pytest.raises(cw.InvalidCandidateError):
        mcp.validate_mcp_servers({name: {"command": "x"}})


@pytest.mark.parametrize(
    "name",
    ["srv", "github", "context-mode", "my_server", "A1", "_x"],
)
def test_validator_accepts_sane_server_names(name: str) -> None:
    mcp.validate_mcp_servers({name: {"command": "x"}})  # no raise


@pytest.mark.parametrize(
    "name",
    ["has space", "semi;colon", "pipe|x", "quote'x", "back`tick", "dollar$x", "slash/x"],
)
def test_validator_rejects_shell_metachar_server_names(name: str) -> None:
    with pytest.raises(cw.InvalidCandidateError):
        mcp.validate_mcp_servers({name: {"command": "x"}})


# --- config_write_mcp #769 additions: approval-list validator ----------------------


def test_validate_approvals_accepts_valid_shapes() -> None:
    mcp.validate_approvals({})
    mcp.validate_approvals({"enabled": []})
    mcp.validate_approvals({"enabled": ["a"], "disabled": ["b"]})


@pytest.mark.parametrize(
    "candidate",
    [
        ["not", "a", "dict"],
        {"enabled": "not-a-list"},
        {"disabled": [1, 2]},
        {"enabled": ["a", "a"]},  # duplicate within one list
        {"disabled": ["b", "b"]},
        {"enabled": ["a"], "disabled": ["a"]},  # self-contradicting overlap
        {"enabled": [""]},  # empty name
        {"bogus": []},  # unknown key
    ],
)
def test_validate_approvals_rejects_bad_shape(candidate: object) -> None:
    with pytest.raises(cw.InvalidCandidateError):
        mcp.validate_approvals(candidate)


# --- config_write_mcp #769 additions: approval read/write --------------------------


def test_project_approvals_round_trip(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    assert mcp.read_project_approvals(cj, project_dir) == {
        "enabled": [],
        "disabled": [],
        "locked": [],
    }
    mcp.write_project_approvals(cj, project_dir, ["a"], ["b"])
    assert mcp.read_project_approvals(cj, project_dir) == {
        "enabled": ["a"],
        "disabled": ["b"],
        "locked": [],
    }


def test_project_approvals_write_preserves_siblings(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    cj.write_text(
        json.dumps(
            {
                "projects": {
                    claude_project_key(project_dir.resolve()): {
                        "hasTrustDialogAccepted": True,
                        "mcpServers": {"x": {"command": "y"}},
                    }
                },
                "misc": 1,
            }
        ),
        encoding="utf-8",
    )
    mcp.write_project_approvals(cj, project_dir, ["a"], [])
    out = json.loads(cj.read_text(encoding="utf-8"))
    entry = out["projects"][claude_project_key(project_dir.resolve())]
    assert entry["hasTrustDialogAccepted"] is True
    assert entry["mcpServers"] == {"x": {"command": "y"}}
    assert entry["enabledMcpjsonServers"] == ["a"]
    assert entry["disabledMcpjsonServers"] == []
    assert out["misc"] == 1


def test_project_approvals_rejects_bad_shape_without_writing(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    with pytest.raises(cw.InvalidCandidateError):
        mcp.write_project_approvals(cj, project_dir, ["a"], ["a"])
    assert not cj.exists()


# --- config_write_mcp #769 additions: secret-safe single-entry merge writers -------


def test_write_project_server_entry_add_merges_with_existing(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"a": {"command": "x"}}}), encoding="utf-8"
    )
    mcp.write_project_server_entry(
        tmp_path, "b", {"command": "y", "env": {"TOKEN": "sk-real"}}, op="add"
    )
    out = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert out["mcpServers"]["a"] == {"command": "x"}
    assert out["mcpServers"]["b"]["env"]["TOKEN"] == "sk-real"


def test_write_project_server_entry_add_conflict_on_existing_name(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"a": {"command": "x"}}}), encoding="utf-8"
    )
    with pytest.raises(mcp.ServerExistsError):
        mcp.write_project_server_entry(tmp_path, "a", {"command": "z"}, op="add")
    out = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert out["mcpServers"]["a"] == {"command": "x"}  # untouched


def test_write_project_server_entry_edit_overwrites_existing_name(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"a": {"command": "x"}}}), encoding="utf-8"
    )
    mcp.write_project_server_entry(tmp_path, "a", {"command": "z"}, op="edit")
    out = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert out["mcpServers"]["a"] == {"command": "z"}


def test_write_user_server_entry_add_conflict(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"mcpServers": {"a": {"command": "x"}}}), encoding="utf-8")
    with pytest.raises(mcp.ServerExistsError):
        mcp.write_user_server_entry(cj, "a", {"command": "z"}, op="add")


def test_write_user_server_entry_add_success(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"mcpServers": {"a": {"command": "x"}}}), encoding="utf-8")
    mcp.write_user_server_entry(cj, "b", {"command": "y", "env": {"TOKEN": "sk-real"}}, op="add")
    out = json.loads(cj.read_text(encoding="utf-8"))
    assert out["mcpServers"]["a"] == {"command": "x"}
    assert out["mcpServers"]["b"]["env"]["TOKEN"] == "sk-real"


def test_write_project_local_server_entry_add_and_edit(tmp_path: Path) -> None:
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    mcp.write_project_local_server_entry(cj, project_dir, "a", {"command": "x"}, op="add")
    with pytest.raises(mcp.ServerExistsError):
        mcp.write_project_local_server_entry(cj, project_dir, "a", {"command": "y"}, op="add")
    mcp.write_project_local_server_entry(cj, project_dir, "a", {"command": "y"}, op="edit")
    assert mcp.read_project_local_servers(cj, project_dir)["a"]["command"] == "y"


# A sibling the CLI accepts but our allowlist does not: lean-ctx writes these two keys.
_CLI_ONLY_SIBLING = {"command": "lean-ctx", "autoApprove": ["ctx_read"], "instructions": "x"}


def _seed_scope(tmp_path: Path, scope: str, servers: dict) -> tuple[Path, Path]:
    """Store ``servers`` in ``scope``; return ``(claude_json, project_dir)``."""
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    if scope == "project":
        (project_dir / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    elif scope == "user":
        cj.write_text(json.dumps({"mcpServers": servers}))
    else:
        cj.write_text(
            json.dumps({"projects": {claude_project_key(project_dir): {"mcpServers": servers}}})
        )
    return cj, project_dir


def _stored_scope(cj: Path, project_dir: Path, scope: str) -> dict:
    """Return the raw (unredacted) stored map for ``scope``."""
    if scope == "project":
        return json.loads((project_dir / ".mcp.json").read_text())["mcpServers"]
    data = json.loads(cj.read_text())
    if scope == "user":
        return data["mcpServers"]
    return data["projects"][claude_project_key(project_dir)]["mcpServers"]


def _write_entry(cj: Path, project_dir: Path, scope: str, name: str, entry: dict, op: str):
    """Call the scope's single-entry direct writer."""
    if scope == "project":
        mcp.write_project_server_entry(project_dir, name, entry, op=op)
    elif scope == "user":
        mcp.write_user_server_entry(cj, name, entry, op=op)
    else:
        mcp.write_project_local_server_entry(cj, project_dir, name, entry, op=op)


@pytest.mark.parametrize("scope", ["project", "user", "local"])
def test_entry_writer_ignores_a_sibling_with_cli_only_keys(tmp_path: Path, scope: str) -> None:
    # Editing one server must not 422 on an untouched sibling that carries keys the CLI
    # accepts but the allowlist does not ("server 'lean-ctx' has unknown keys"). The
    # sibling is kept byte-for-byte, and its secret-shaped env survives unmasked.
    lean = {**_CLI_ONLY_SIBLING, "env": {"API_TOKEN": "sk-real"}}
    cj, project_dir = _seed_scope(
        tmp_path, scope, {"lean-ctx": lean, "gh": {"command": "old", "env": {"T": "sk-gh"}}}
    )
    # Same command and args (a masked env is bound to them), a new timeout.
    edited = {"command": "old", "timeout": 5000, "env": {"T": cw.REDACTION_SENTINEL}}
    _write_entry(cj, project_dir, scope, "gh", edited, "edit")
    stored = _stored_scope(cj, project_dir, scope)
    assert stored["lean-ctx"] == lean
    assert stored["gh"] == {"command": "old", "timeout": 5000, "env": {"T": "sk-gh"}}


@pytest.mark.parametrize("scope", ["project", "user", "local"])
def test_entry_writer_warns_about_unknown_keys_on_the_edited_entry(
    tmp_path: Path, scope: str
) -> None:
    # TASK-524: a key outside the known list saves as typed, with one warning per key.
    cj, project_dir = _seed_scope(tmp_path, scope, {"gh": {"command": "old"}})
    with cw.collect_value_warnings() as warnings:
        _write_entry(cj, project_dir, scope, "gh", dict(_CLI_ONLY_SIBLING), "edit")
    assert _stored_scope(cj, project_dir, scope) == {"gh": _CLI_ONLY_SIBLING}
    assert [w.split(" is not")[0] for w in warnings] == [
        "stdio server 'gh' key 'autoApprove'",
        "stdio server 'gh' key 'instructions'",
    ]


@pytest.mark.parametrize("scope", ["project", "user", "local"])
def test_entry_writer_validate_false_restores_a_stored_entry_verbatim(
    tmp_path: Path, scope: str
) -> None:
    # The edit-rollback writes back the on-disk snapshot, CLI-only keys included.
    cj, project_dir = _seed_scope(tmp_path, scope, {})
    prior = dict(_CLI_ONLY_SIBLING)
    if scope == "project":
        mcp.write_project_server_entry(project_dir, "lean-ctx", prior, op="edit", validate=False)
    elif scope == "user":
        mcp.write_user_server_entry(cj, "lean-ctx", prior, op="edit", validate=False)
    else:
        mcp.write_project_local_server_entry(
            cj, project_dir, "lean-ctx", prior, op="edit", validate=False
        )
    assert _stored_scope(cj, project_dir, scope) == {"lean-ctx": prior}


def test_direct_writer_matches_cli_file_state_for_env_entry(tmp_path: Path) -> None:
    # MUST-FIX #1 confirmation: the direct writer yields the same stored mcpServers entry
    # the real `claude mcp add-json` produces for an env-bearing (non-OAuth) server, so
    # routing it away from the CLI loses nothing. (The live CLI adds a cosmetic "args": []
    # for stdio; the stored env/command are identical, which is what matters.)
    entry = {"command": "/bin/echo", "env": {"DEPLOY_KEY": "AKIAEXAMPLE"}}
    mcp.write_project_server_entry(tmp_path, "srv", entry, op="add")
    stored = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["srv"]
    assert stored["command"] == "/bin/echo"
    assert stored["env"] == {"DEPLOY_KEY": "AKIAEXAMPLE"}


def test_snapshot_server_entry_returns_unredacted_by_scope(tmp_path: Path) -> None:
    # snapshot_server_entry is the edit-rollback reader: it must return the UNREDACTED
    # stored entry (the rollback writes it back verbatim) for each scope, and None absent.
    cj = tmp_path / "claude.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    # project scope
    mcp.write_project_server_entry(
        project_dir, "p", {"command": "x", "env": {"API_TOKEN": "sk-real"}}, op="add"
    )
    snap = mcp.snapshot_server_entry("project", "p", claude_json=cj, project_dir=project_dir)
    assert snap["env"]["API_TOKEN"] == "sk-real"  # unredacted
    # user + local scope
    mcp.write_user_server_entry(cj, "u", {"command": "x", "env": {"TOKEN": "sk-u"}}, op="add")
    mcp.write_project_local_server_entry(
        cj, project_dir, "l", {"command": "x", "env": {"TOKEN": "sk-l"}}, op="add"
    )
    assert (
        mcp.snapshot_server_entry("user", "u", claude_json=cj, project_dir=project_dir)["env"][
            "TOKEN"
        ]
        == "sk-u"
    )
    assert (
        mcp.snapshot_server_entry("local", "l", claude_json=cj, project_dir=project_dir)["env"][
            "TOKEN"
        ]
        == "sk-l"
    )
    # absent name -> None, in every scope
    assert (
        mcp.snapshot_server_entry("project", "absent", claude_json=cj, project_dir=project_dir)
        is None
    )
    assert (
        mcp.snapshot_server_entry("user", "absent", claude_json=cj, project_dir=project_dir)
        is None
    )
    assert (
        mcp.snapshot_server_entry("local", "absent", claude_json=cj, project_dir=project_dir)
        is None
    )


def test_snapshot_server_entry_missing_files_are_none(tmp_path: Path) -> None:
    cj = tmp_path / "absent.json"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    assert (
        mcp.snapshot_server_entry("project", "x", claude_json=cj, project_dir=project_dir) is None
    )
    assert mcp.snapshot_server_entry("user", "x", claude_json=cj, project_dir=project_dir) is None
    assert mcp.snapshot_server_entry("local", "x", claude_json=cj, project_dir=project_dir) is None


# --- gated routes (full FastAPI lifespan, fake `claude` binary) --------------------


def _client(write_config, tmp_path: Path, extra: str) -> TestClient:
    cfg = write_config(f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {tmp_path}/.s\n{extra}")
    return TestClient(create_app(load_config(cfg)))


_ON = "config_write:\n  enabled: true\n  allow_user_scope: true\n"
_PROJECT_ONLY = "config_write:\n  enabled: true\n"


def test_route_server_add_project_scope_via_cli(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDOUT", "Added stdio MCP server srv to project config")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {"command": "node"},
            },
        )
        assert resp.status_code == 200
    record = json.loads(argv_file.read_text())
    assert record["argv"] == [
        "add-json",
        "srv",
        json.dumps({"command": "node"}),
        "--scope",
        "project",
    ]
    assert record["cwd"] == str((projects_root / "alpha").resolve())
    assert record["has_client_secret_env"] is False


def test_route_server_add_audits_redacted_argv(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # #958 P6: a CLI-driven add records the redacted `claude mcp add-json …` argv it ran in
    # the shared config_audit.log. Proves (1) the argv sink set by the route propagates into
    # the worker-thread `_run` across asyncio.to_thread (the reason it's a contextvar), and
    # (2) the serialized entry is recorded SHAPE-ONLY — every value masked, keys kept — so a
    # secret the key/line heuristics miss never lands in the durable audit log, even though
    # the real CLI still receives it. The entry here hides its secret in the url PATH — the
    # F4-uncovered residual that DOES still reach the live CLI argv (see the
    # entry_needs_direct_write boundary) — exactly the case where the audit's shape-only
    # masking is the log's last line of defense.
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDOUT", "Added http MCP server srv to project config")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {
                    "type": "http",
                    "url": "https://mcp.vendor.com/mcp/sk-live-SHOULD-NOT-LEAK/sse",
                },
            },
        )
        assert resp.status_code == 200
    raw = (tmp_path / ".s" / "config_audit.log").read_text(encoding="utf-8")
    entry = next(e for e in map(json.loads, raw.splitlines()) if e["surface"] == "mcp")
    m = cw.REDACTION_SENTINEL
    assert entry["argv"] == [
        [
            "mcp",
            "add-json",
            "srv",
            json.dumps({"type": m, "url": m}),
            "--scope",
            "project",
        ]
    ]
    assert "sk-live-SHOULD-NOT-LEAK" not in raw  # the secret never lands in the audit log
    assert "files" in entry  # the changed-file fingerprints ride alongside (see test_config_audit)


def test_route_server_add_conflict_is_409(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MCP_EXIT_CODE", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDERR", "MCP server srv already exists in .mcp.json")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {"command": "node"},
            },
        )
        assert resp.status_code == 409


def test_route_server_remove_not_found_is_404(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MCP_EXIT_CODE", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDERR", 'No MCP server named "srv" in project scope')
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 404


def test_route_server_add_with_secret_bypasses_cli(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # If the CLI were ever invoked it would write argv_file -- assert it never is.
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {"command": "node", "env": {"API_TOKEN": "sk-live-real"}},
            },
        )
        assert resp.status_code == 200
    assert not argv_file.exists()  # CLI never spawned for a secret-bearing entry
    on_disk = json.loads((projects_root / "alpha" / ".mcp.json").read_text(encoding="utf-8"))
    assert on_disk["mcpServers"]["srv"]["env"]["API_TOKEN"] == "sk-live-real"


def test_route_server_edit_project_scope_reaches_cli_add(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("FAKE_CLAUDE_MCP_EXIT_CODE", "0")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "edit",
                "name": "srv",
                "entry": {"command": "node2"},
            },
        )
        assert resp.status_code == 200
    # remove (ignored) then add-json both ran; the recorded file reflects the last
    # (add-json) call reaching the CLI.
    record = json.loads(argv_file.read_text())
    assert record["argv"][0] == "add-json"
    assert record["argv"][1] == "srv"


def test_route_server_edit_rollback_restores_a_prior_with_cli_only_keys(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # The CLI edit removes the server, then its re-add fails. The rollback writes back the
    # on-disk snapshot, which carries keys the allowlist rejects (lean-ctx writes them). That
    # stored data must be restored, not refused, or the server is simply gone.
    mcp_json = projects_root / "alpha" / ".mcp.json"
    prior = dict(_CLI_ONLY_SIBLING)
    mcp_json.write_text(json.dumps({"mcpServers": {"lean-ctx": prior}}))
    restored: list[bool] = []

    def _fake_edit(_binary, _cwd, name, _entry, _scope, *, client_secret, restore):
        data = json.loads(mcp_json.read_text())
        del data["mcpServers"][name]  # the CLI remove succeeded
        mcp_json.write_text(json.dumps(data))
        restored.append(restore())  # ...and the re-add failed
        raise mcp_cli.McpCliError("re-add failed; the previous definition was restored")

    monkeypatch.setattr(mcp_cli, "cli_edit_server", _fake_edit)
    with _client(write_config, tmp_path, _ON) as c:
        c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "edit",
                "name": "lean-ctx",
                "entry": {"command": "lean-ctx2"},
            },
        )
    assert restored == [True]
    assert json.loads(mcp_json.read_text())["mcpServers"]["lean-ctx"] == prior


def test_route_server_remote_client_secret_via_env(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "local",
                "project": "alpha",
                "confirm": "alpha (local)",
                "op": "add",
                "name": "remote",
                "entry": {"type": "http", "url": "https://x/mcp"},
                "client_secret": "sk-oauth-secret",  # noqa: S106 - test literal, not real
            },
        )
        assert resp.status_code == 200
    record = json.loads(argv_file.read_text())
    assert "sk-oauth-secret" not in record["argv"]
    assert "--client-secret" in record["argv"]
    assert record["has_client_secret_env"] is True


def test_route_server_remove_success(write_config, tmp_path, projects_root, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDOUT", "Removed MCP server srv from project config")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "scope": "project",
            "name": "srv",
            "op": "remove",
            "project": "alpha",
            "ok": True,
            "warnings": [],
        }


def test_route_server_remove_option_like_name_is_422(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "--scope",
            },
        )
    assert resp.status_code == 422
    assert not argv_file.exists()  # `claude mcp remove` never spawned


def test_route_server_remove_name_is_checked_before_the_cli_helper(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # The route's own check, not only cli_remove_server's: the helper is never reached.
    called: list[str] = []
    monkeypatch.setattr(mcp_cli, "cli_remove_server", lambda *a, **k: called.append("x"))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "-e",
            },
        )
    assert resp.status_code == 422
    assert called == []


def test_route_server_bad_scope_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "bogus",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 422


def test_route_server_missing_name_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "",
            },
        )
        assert resp.status_code == 422


def test_route_server_user_scope_add_with_secret_bypasses_cli(
    write_config, tmp_path, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "user",
                "confirm": cw.USER_SCOPE_TOKEN,
                "op": "add",
                "name": "u",
                "entry": {"command": "node", "env": {"API_TOKEN": "sk-live-real"}},
            },
        )
        assert resp.status_code == 200
    assert not argv_file.exists()  # CLI never spawned for a secret-bearing entry
    isolated = Path(os.environ["HOME"]) / ".claude.json"
    out = json.loads(isolated.read_text(encoding="utf-8"))
    assert out["mcpServers"]["u"]["env"]["API_TOKEN"] == "sk-live-real"


def test_route_server_local_scope_add_with_secret_bypasses_cli(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "local",
                "project": "alpha",
                "confirm": "alpha (local)",
                "op": "add",
                "name": "l",
                "entry": {"command": "node", "env": {"API_TOKEN": "sk-live-real"}},
            },
        )
        assert resp.status_code == 200
    assert not argv_file.exists()  # CLI never spawned for a secret-bearing entry
    isolated = Path(os.environ["HOME"]) / ".claude.json"
    out = json.loads(isolated.read_text(encoding="utf-8"))
    resolved_project = claude_project_key((projects_root / "alpha").resolve())
    assert (
        out["projects"][resolved_project]["mcpServers"]["l"]["env"]["API_TOKEN"] == "sk-live-real"
    )


@pytest.mark.parametrize(
    "entry",
    [
        # MUST-FIX #1: real secrets under BENIGN keys (redact_secrets misses these) must
        # still route to the direct writer and NEVER appear in the fake_claude argv capture.
        {"command": "node", "env": {"DEPLOY_KEY": "AKIAEXAMPLE1234567890"}},
        {"command": "node", "env": {"GH_PAT": "ghp_exampletokenvalue000"}},
        {"type": "http", "url": "https://x/mcp", "headers": {"X-Custom": "Bearer sk-benign"}},
        # F4: a secret in the url QUERY, url FRAGMENT, or a stdio args element likewise
        # evades redact_secrets and must never reach `claude mcp add-json`'s argv.
        {"type": "http", "url": "https://mcp.vendor.com/v1?api_key=sk-live-query"},
        {"type": "http", "url": "https://mcp.vendor.com/v1#api_key=sk-live-frag"},
        {"command": "node", "args": ["--api-key", "sk-live-args"]},
    ],
)
def test_route_server_benign_keyed_secret_never_reaches_cli_argv(
    write_config, tmp_path, projects_root, monkeypatch, entry
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": entry,
            },
        )
        assert resp.status_code == 200
    assert not argv_file.exists()  # CLI never spawned -> no secret in any argv
    on_disk = json.loads((projects_root / "alpha" / ".mcp.json").read_text(encoding="utf-8"))
    assert on_disk["mcpServers"]["srv"] == entry  # written verbatim by the direct writer


def test_route_server_option_like_name_is_422(write_config, tmp_path, projects_root) -> None:
    # MUST-FIX #3 at the route: an option-like server name is rejected (422), never spawned.
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "--scope",
                "entry": {"command": "x"},
            },
        )
        assert resp.status_code == 422


def test_route_server_edit_readd_failure_restores_and_500s(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # MUST-FIX #4 end-to-end: seed a prior server, then drive an edit whose CLI re-add
    # fails after the remove. The prior definition must be restored on disk, and the
    # request surfaces the failure (not a silent 200).
    (projects_root / "alpha" / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"srv": {"command": "OLD", "env": {"API_TOKEN": "sk-prior"}}}}),
        encoding="utf-8",
    )
    # remove exits 0, add-json exits 1 -> re-add fails after a successful remove.
    monkeypatch.setenv("FAKE_CLAUDE_MCP_REMOVE_EXIT_CODE", "0")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ADDJSON_EXIT_CODE", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDERR", "boom: re-add failed")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "edit",
                "name": "srv",
                "entry": {"command": "NEW"},
            },
        )
        assert resp.status_code == 400  # McpCliError -> 400, not a silent success
        assert "restored" in resp.json()["detail"]
    # The prior definition (incl. its real secret) was restored verbatim on disk.
    on_disk = json.loads((projects_root / "alpha" / ".mcp.json").read_text(encoding="utf-8"))
    assert on_disk["mcpServers"]["srv"] == {"command": "OLD", "env": {"API_TOKEN": "sk-prior"}}


def test_route_server_edit_readd_failure_no_prior_still_400s(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # Edit of a name with NO prior definition whose CLI re-add fails: the restore closure
    # reports no prior (returns False), so the request surfaces the failure (400) with a
    # message that does NOT falsely claim a restoration (GREPTILE P2a).
    monkeypatch.setenv("FAKE_CLAUDE_MCP_REMOVE_EXIT_CODE", "0")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ADDJSON_EXIT_CODE", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDERR", "boom: re-add failed")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "edit",
                "name": "srv",
                "entry": {"command": "NEW"},
            },
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "nothing to restore" in detail
        assert "restored" not in detail


def test_route_server_404_when_disabled(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path, "") as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 404


def test_route_server_confirm_mismatch_is_400(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "WRONG",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 400


def test_route_server_confirm_runs_before_op_validation(
    write_config, tmp_path, projects_root
) -> None:
    # Confirm is the first semantic gate -- a bad confirm short-circuits BEFORE the
    # op/name/entry shape checks, mirroring the whole-map PUT route's ordering.
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "WRONG",
                "op": "bogus-op",
                "name": "",
            },
        )
        assert resp.status_code == 400


def test_route_server_bad_op_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "bogus",
                "name": "srv",
            },
        )
        assert resp.status_code == 422


def test_route_server_missing_entry_for_add_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
            },
        )
        assert resp.status_code == 422


def test_route_server_bad_entry_shape_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {"bogus": 1},
            },
        )
        assert resp.status_code == 422


def test_route_server_bad_client_secret_type_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": {"command": "x"},
                "client_secret": 123,
            },
        )
        assert resp.status_code == 422


@pytest.mark.parametrize(
    "entry",
    [
        # Each of these must bypass the CLI, which is the only path that can deliver an
        # OAuth client-secret (via MCP_CLIENT_SECRET in the child env).
        {"type": "http", "url": "https://mcp.example.com/v1?tenant=acme"},
        {"type": "http", "url": "https://mcp.example.com/v1#frag"},
        {"command": "x", "args": ["--flag"]},
        {"command": "x", "env": {"TOKEN": "sk-live"}},
    ],
)
def test_route_server_client_secret_with_direct_write_entry_is_422(
    write_config, tmp_path, projects_root, entry
) -> None:
    # A client_secret is only deliverable through the CLI. An entry that must be kept off
    # argv takes the direct writer, which has nowhere to put it — so the route must REFUSE
    # rather than write the entry and silently drop the secret (the operator would believe
    # it was stored and only find out when the server fails to authenticate).
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "alpha",
                "confirm": "alpha",
                "op": "add",
                "name": "srv",
                "entry": entry,
                "client_secret": "sk-oauth-secret",  # noqa: S106 - test literal
            },
        )
        assert resp.status_code == 422
        assert "client_secret" in resp.json()["detail"]
    # and nothing was written for that name
    cfg = (
        json.loads((projects_root / "alpha" / ".mcp.json").read_text())
        if (projects_root / "alpha" / ".mcp.json").exists()
        else {"mcpServers": {}}
    )
    assert "srv" not in cfg.get("mcpServers", {})


def test_route_server_user_scope_404_when_user_off(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={"scope": "user", "confirm": cw.USER_SCOPE_TOKEN, "op": "remove", "name": "srv"},
        )
        assert resp.status_code == 404


def test_route_server_path_escape_is_400(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "../escape",
                "confirm": "../escape",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 400


def test_route_server_missing_project_dir_is_404(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "project",
                "project": "noexist",
                "confirm": "noexist",
                "op": "remove",
                "name": "srv",
            },
        )
        assert resp.status_code == 404


def test_route_server_user_scope_add_via_cli(write_config, tmp_path, monkeypatch) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDOUT", "Added stdio MCP server u to user config")
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={
                "scope": "user",
                "confirm": cw.USER_SCOPE_TOKEN,
                "op": "add",
                "name": "u",
                "entry": {"command": "node"},
            },
        )
        assert resp.status_code == 200
        assert "project" not in resp.json()
    record = json.loads(argv_file.read_text())
    assert record["argv"][:2] == ["add-json", "u"]
    assert record["argv"][-2:] == ["--scope", "user"]


# --- approvals routes (project scope only) -----------------------------------------


def test_route_approvals_read_write_round_trip(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        read0 = c.get("/api/config-write/mcp/approvals?project=alpha")
        assert read0.status_code == 200
        assert read0.json() == {"project": "alpha", "enabled": [], "disabled": [], "locked": []}
        wr = c.put(
            "/api/config-write/mcp/approvals",
            json={"project": "alpha", "confirm": "alpha", "enabled": ["a"], "disabled": ["b"]},
        )
        assert wr.status_code == 200
        read1 = c.get("/api/config-write/mcp/approvals?project=alpha")
        assert read1.json() == {
            "project": "alpha",
            "enabled": ["a"],
            "disabled": ["b"],
            "locked": [],
        }


def test_route_approvals_404_when_disabled(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path, "") as c:
        assert c.get("/api/config-write/mcp/approvals?project=alpha").status_code == 404
        resp = c.put(
            "/api/config-write/mcp/approvals",
            json={"project": "alpha", "confirm": "alpha", "enabled": [], "disabled": []},
        )
        assert resp.status_code == 404


def test_route_approvals_confirm_mismatch_is_400(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.put(
            "/api/config-write/mcp/approvals",
            json={"project": "alpha", "confirm": "WRONG", "enabled": [], "disabled": []},
        )
        assert resp.status_code == 400


def test_route_approvals_bad_shape_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.put(
            "/api/config-write/mcp/approvals",
            json={"project": "alpha", "confirm": "alpha", "enabled": ["a"], "disabled": ["a"]},
        )
        assert resp.status_code == 422


def test_route_approvals_missing_lists_is_422(write_config, tmp_path, projects_root) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.put(
            "/api/config-write/mcp/approvals", json={"project": "alpha", "confirm": "alpha"}
        )
        assert resp.status_code == 422


def test_route_approvals_read_missing_project_is_422(
    write_config, tmp_path, projects_root
) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        assert c.get("/api/config-write/mcp/approvals?project=").status_code == 422


@pytest.mark.parametrize(
    "raw",
    [b"{not json", b"\xff\xfe not utf-8", b"[1, 2]"],
    ids=["malformed-json", "non-utf8", "non-object"],
)
def test_route_approvals_read_corrupt_claude_json_is_422(
    write_config, tmp_path, projects_root, raw: bytes
) -> None:
    # Issue 1528: a hand-corrupted ~/.claude.json (the approvals store) makes
    # read_project_approvals raise InvalidCandidateError. The GET route must map it to a
    # clean 422 like every sibling config-write read, never let it escape as a 500.
    (Path(os.environ["HOME"]) / ".claude.json").write_bytes(raw)
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.get("/api/config-write/mcp/approvals?project=alpha")
        assert resp.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "/api/config-write/mcp/approvals?project=alpha",
        "/api/config-write/mcp?scope=local&project=alpha",
    ],
    ids=["approvals", "local-servers"],
)
def test_route_read_unreadable_claude_json_is_400(
    write_config, tmp_path, projects_root, url: str
) -> None:
    # Issue 1528 follow-up: a ~/.claude.json that exists but cannot be read (here a
    # directory at the path, which fails read_bytes on every OS) makes read_nested_subtree
    # raise a typed ConfigWriteError -> 400, never an OSError that escapes as a 500. The
    # detail names only the file, never its absolute path.
    (Path(os.environ["HOME"]) / ".claude.json").mkdir()
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.get(url)
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail == "cannot read .claude.json: it is unreadable"


def test_route_approvals_read_corrupt_settings_file_still_200(
    write_config, tmp_path, projects_root
) -> None:
    # The boundary of the 1528 guard: a malformed SETTINGS file is deliberately ignored by
    # the display read (it contributes no approvals), so the route stays a 200 rather than
    # failing the whole panel. Only the ~/.claude.json store is fatal (422, above).
    settings = projects_root / "alpha" / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{not json", encoding="utf-8")
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.get("/api/config-write/mcp/approvals?project=alpha")
        assert resp.status_code == 200
        assert resp.json() == {"project": "alpha", "enabled": [], "disabled": [], "locked": []}


# --- reset-project-choices route ----------------------------------------------------


def test_route_reset_project_choices_success(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDOUT", "reset done")
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "alpha", "confirm": "alpha"},
        )
        assert resp.status_code == 200
    record = json.loads(argv_file.read_text())
    assert record["argv"] == ["reset-project-choices"]
    assert record["cwd"] == str((projects_root / "alpha").resolve())


def test_route_reset_project_choices_404_when_disabled(write_config, tmp_path) -> None:
    with _client(write_config, tmp_path, "") as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "alpha", "confirm": "alpha"},
        )
        assert resp.status_code == 404


def test_route_reset_project_choices_confirm_mismatch_is_400(
    write_config, tmp_path, projects_root
) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "alpha", "confirm": "WRONG"},
        )
        assert resp.status_code == 400


def test_route_reset_project_choices_cli_failure_is_400(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MCP_EXIT_CODE", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MCP_STDERR", "boom")
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "alpha", "confirm": "alpha"},
        )
        assert resp.status_code == 400


def test_route_reset_project_choices_missing_project_dir_is_404(
    write_config, tmp_path, projects_root
) -> None:
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "noexist", "confirm": "noexist"},
        )
        assert resp.status_code == 404


# --- TASK-449.8: OAuth client secret + masked edits through the route ---------------


def _post_server(c: TestClient, **body) -> object:
    return c.post(
        "/api/config-write/mcp/server",
        json={"scope": "project", "project": "alpha", "confirm": "alpha", **body},
    )


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "node"},
        {"type": "ws", "url": "wss://x.example.com/s"},
    ],
)
def test_route_server_client_secret_only_for_http_or_sse(
    write_config, tmp_path, projects_root, monkeypatch, entry
) -> None:
    # The docs: the OAuth client flags "only apply to HTTP and SSE transports", and ws has
    # no OAuth at all. Refuse instead of spawning with a secret that would be ignored.
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = _post_server(
            c,
            op="add",
            name="srv",
            entry=entry,
            client_secret="fake-4498",  # noqa: S106
        )
    assert resp.status_code == 422
    assert "http or sse" in resp.json()["detail"]
    assert not argv_file.exists()


def test_route_server_oauth_client_with_secret_reaches_cli(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # The documented pre-configured-OAuth add: an `oauth` object in the JSON plus
    # --client-secret, the secret riding MCP_CLIENT_SECRET in the child env. The `oauth`
    # key must not push the entry onto the direct writer (which would 422 the secret).
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    entry = {
        "type": "http",
        "url": "https://mcp.example.com/mcp",
        "oauth": {"clientId": "my-client", "callbackPort": 8080, "scopes": "a b"},
        "timeout": 600000,
        "alwaysLoad": True,
    }
    with _client(write_config, tmp_path, _ON) as c:
        resp = _post_server(
            c,
            op="add",
            name="srv",
            entry=entry,
            client_secret="fake-4498",  # noqa: S106
        )
    assert resp.status_code == 200, resp.text
    record = json.loads(argv_file.read_text())
    assert record["argv"][:3] == ["add-json", "srv", json.dumps(entry)]
    assert "--client-secret" in record["argv"]
    assert "fake-4498" not in json.dumps(record["argv"])
    assert record["has_client_secret_env"] is True


def test_route_server_edit_with_masked_value_keeps_stored_and_skips_cli(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    # The edit dialog sends back the display copy. A masked field arrives as the sentinel,
    # which only the direct writer's merge turns back into the stored value; via the CLI it
    # would be stored as the literal "********". Covers the pre-existing masked-url case and
    # the new masked headersHelper/oauth fields.
    stored = {
        "type": "http",
        "url": "https://user:pw-4498@mcp.example.com/mcp",
        "headersHelper": "print-token-4498",
        "oauth": {"clientId": "client-4498", "callbackPort": 8080},
    }
    mcp_json = projects_root / "alpha" / ".mcp.json"
    mcp_json.write_text(json.dumps({"mcpServers": {"srv": stored}}), encoding="utf-8")
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        shown = c.get(
            "/api/config-write/mcp", params={"scope": "project", "project": "alpha"}
        ).json()["servers"]["srv"]
        assert "4498" not in json.dumps(shown)
        edited = {**shown, "timeout": 120000}
        resp = _post_server(c, op="edit", name="srv", entry=edited)
    assert resp.status_code == 200, resp.text
    assert not argv_file.exists()  # no `claude mcp` spawn carried a sentinel
    on_disk = json.loads(mcp_json.read_text(encoding="utf-8"))["mcpServers"]["srv"]
    assert on_disk == {**stored, "timeout": 120000}


# --- TASK-583: no `claude mcp` spawn over a ~/.claude.json the CLI would rewrite ---------

# Each literal is one the reader refuses: a number the CLI's JSON.parse reads as Infinity or
# NaN, and the real CLI saved such a value back as `null` (seen in the 1.6 sandbox for `1e400`).
# The 400-digit integer is exact in Python but past the double range in JavaScript.
_UNWRITABLE_NUMBERS = ["1e400", "-1e400", "Infinity", "NaN", "1" + "0" * 400]

_SCOPE_BODIES = {
    "user": {"scope": "user", "confirm": cw.USER_SCOPE_TOKEN},
    "local": {"scope": "local", "project": "alpha", "confirm": "alpha (local)"},
    "project": {"scope": "project", "project": "alpha", "confirm": "alpha"},
}


def _seed_claude_json(literal: str) -> tuple[Path, bytes]:
    # write_bytes, not write_text: byte-identical must hold on Windows too (no CRLF).
    claude_json = Path(os.environ["HOME"]) / ".claude.json"
    raw = b'{\n  "x": ' + literal.encode() + b',\n  "mcpServers": {"srv": {"command": "a"}}\n}\n'
    claude_json.write_bytes(raw)
    return claude_json, raw


@pytest.mark.parametrize("literal", _UNWRITABLE_NUMBERS)
@pytest.mark.parametrize("scope", ["user", "local", "project"])
@pytest.mark.parametrize("op", ["add", "edit", "remove"])
def test_route_server_cli_op_refuses_a_claude_json_it_would_rewrite(
    write_config, tmp_path, projects_root, monkeypatch, literal, scope, op
) -> None:
    claude_json, raw = _seed_claude_json(literal)
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    body = {**_SCOPE_BODIES[scope], "op": op, "name": "srv"}
    if op != "remove":
        body["entry"] = {"command": "node"}  # a clean entry: the CLI path, not the direct one
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post("/api/config-write/mcp/server", json=body)
    assert resp.status_code == 422, resp.text
    assert "Clauster did not change it" in resp.json()["detail"]
    assert not argv_file.exists()  # `claude mcp` never spawned
    assert claude_json.read_bytes() == raw


def test_route_reset_project_choices_refuses_a_claude_json_it_would_rewrite(
    write_config, tmp_path, projects_root, monkeypatch
) -> None:
    claude_json, raw = _seed_claude_json("1e400")
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _PROJECT_ONLY) as c:
        resp = c.post(
            "/api/config-write/mcp/reset-project-choices",
            json={"project": "alpha", "confirm": "alpha"},
        )
    assert resp.status_code == 422, resp.text
    assert not argv_file.exists()
    assert claude_json.read_bytes() == raw


@pytest.mark.parametrize("route", ["server", "reset"])
def test_route_cli_op_over_an_unreadable_claude_json_is_400(
    write_config, tmp_path, projects_root, monkeypatch, route
) -> None:
    # A directory at the path fails the read on every OS (IsADirectoryError on POSIX,
    # PermissionError on Windows): a typed 400 naming only the file, never a 500.
    (Path(os.environ["HOME"]) / ".claude.json").mkdir()
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        if route == "server":
            body = {
                **_SCOPE_BODIES["project"],
                "op": "add",
                "name": "n",
                "entry": {"command": "x"},
            }
            resp = c.post("/api/config-write/mcp/server", json=body)
        else:
            resp = c.post(
                "/api/config-write/mcp/reset-project-choices",
                json={"project": "alpha", "confirm": "alpha"},
            )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "cannot read .claude.json: it is unreadable"
    assert not argv_file.exists()


def test_route_server_user_add_with_a_finite_claude_json_reaches_the_cli(
    write_config, tmp_path, monkeypatch
) -> None:
    # The control: the same file with a number Clauster can write back is not refused.
    _seed_claude_json("1e300")
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_MCP_ARGV_FILE", str(argv_file))
    with _client(write_config, tmp_path, _ON) as c:
        resp = c.post(
            "/api/config-write/mcp/server",
            json={**_SCOPE_BODIES["user"], "op": "add", "name": "new", "entry": {"command": "x"}},
        )
    assert resp.status_code == 200, resp.text
    assert json.loads(argv_file.read_text())["argv"][:2] == ["add-json", "new"]
