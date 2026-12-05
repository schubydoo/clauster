"""CLI entry (`clauster.__main__:main`) — subcommand dispatch + exit codes.

Drives main([...]) directly; uvicorn.run and getpass are mocked so `run` and
`hash-password` don't block. Exercises the argparse wiring that the ops/* unit
tests don't touch.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from clauster import __main__ as cli
from clauster import auth, ops
from clauster.config import ClausterConfig

# .cmd on Windows: the extensionless stub isn't launchable by subprocess, and
# only Python 3.12+ falls back to PATHEXT to find a sibling claude.cmd — be
# explicit so the version probe also resolves on 3.11.
_WIN_STUB_SUFFIX = ".cmd" if sys.platform == "win32" else ""
FAKE_CLAUDE = (
    Path(__file__).resolve().parent / "fixtures" / "fake_claude" / f"claude{_WIN_STUB_SUFFIX}"
)


def _cfg(write_config, tmp_path, claude_extra: str = "") -> str:
    extra = f"claude:\n  binary: {FAKE_CLAUDE}\n{claude_extra}state_dir: {tmp_path}/.cstate\n"
    return str(write_config(extra))


# ----- top-level --------------------------------------------------------


def test_version_exits_zero(capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["--version"])
    assert ei.value.code == 0
    assert "clauster" in capsys.readouterr().out


def test_help_documents_config_search_order(capsys):
    # `clauster --help` surfaces the auto-discovery order so needing -c isn't a
    # surprise (issue #482); the three locations must appear in search order.
    with pytest.raises(SystemExit) as ei:
        cli.main(["--help"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "$CLAUSTER_CONFIG" in out
    assert "./clauster.yml" in out
    assert "$CLAUSTER_HOME/clauster.yml" in out
    # In search order: env override, then cwd, then CLAUSTER_HOME.
    assert (
        out.index("$CLAUSTER_CONFIG")
        < out.index("./clauster.yml")
        < out.index("$CLAUSTER_HOME/clauster.yml")
    )


# ----- run (default) ----------------------------------------------------


def _stub_server(monkeypatch, on_run=None):
    """Replace ``uvicorn.Server`` so ``_run`` never binds a socket or blocks.

    ``_run`` now builds ``uvicorn.Server(uvicorn.Config(...))`` and calls
    ``server.run()`` (so the #483 restart path can ``should_exit`` it). The fake
    captures the Config kwargs and runs ``on_run(server)`` in place of serving — the
    restart tests use ``on_run`` to flip ``app.state.restart_requested`` mid-"serve".
    Returns the captured-config dict the test can assert on.
    """
    captured: dict = {}

    class _FakeServer:
        def __init__(self, config):
            self.config = config
            captured.update(
                {
                    "app": config.app,
                    "host": config.host,
                    "port": config.port,
                    "log_level": config.log_level,
                    "proxy_headers": config.proxy_headers,
                    # None when no tls is configured; the resolved abs path otherwise.
                    "ssl_certfile": getattr(config, "ssl_certfile", None),
                    "ssl_keyfile": getattr(config, "ssl_keyfile", None),
                }
            )
            self.should_exit = False

        def run(self):
            if on_run is not None:
                on_run(self)

    monkeypatch.setattr(cli.uvicorn, "Server", _FakeServer)
    return captured


def test_run_invokes_uvicorn(write_config, tmp_path, monkeypatch):
    captured = _stub_server(monkeypatch)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    assert captured.get("port") == 7621 and captured.get("proxy_headers") is False
    # No tls configured: uvicorn must NOT receive ssl_certfile/ssl_keyfile.
    assert captured.get("ssl_certfile") is None
    assert captured.get("ssl_keyfile") is None
    assert captured.get("log_level") == "info"  # the default stays INFO (#993)


def test_run_applies_log_level_to_root_logger_and_uvicorn(write_config, tmp_path, monkeypatch):
    # #993: one `log_level` key has to move BOTH levels. Only setting the root logger
    # would leave uvicorn's own loggers pinned at info, since uvicorn levels them from
    # its own `log_level` regardless of `log_config=None`.
    root = logging.getLogger()
    previous = root.level
    uvicorn_error = logging.getLogger("uvicorn.error")
    previous_uvicorn = uvicorn_error.level
    try:
        captured = _stub_server(monkeypatch)
        cfg = write_config(
            f"claude:\n  binary: {FAKE_CLAUDE}\nstate_dir: {tmp_path}/.cstate\nlog_level: debug\n"
        )
        rc = cli.main(["run", "-c", str(cfg)])
        assert rc == 0
        assert captured.get("log_level") == "debug"
        assert root.level == logging.DEBUG
    finally:
        root.handlers[:] = []
        root.setLevel(previous)
        uvicorn_error.setLevel(previous_uvicorn)


def _tls_cert_key(tmp_path):
    """Throwaway cert + key files (filesystem-only validation needs no real TLS).

    The key is chmod 0600 so the (non-fatal) world-readable-key warning stays silent
    by default — tests that assert on the warning set the mode explicitly.
    """
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("CERT", encoding="utf-8")
    key.write_text("KEY", encoding="utf-8")
    if os.name == "posix":
        key.chmod(0o600)
    return cert, key


def test_run_passes_ssl_files_to_uvicorn_when_tls_set(write_config, tmp_path, monkeypatch):
    cert, key = _tls_cert_key(tmp_path)
    extra = f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    captured = _stub_server(monkeypatch)
    # Throwaway files aren't real PEM, so stub the SSL pre-flight parse; the path
    # resolution + uvicorn wiring under test are independent of cert validity.
    monkeypatch.setattr(cli, "_verify_cert_chain", lambda cert, key: None)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 0
    # The resolved absolute cert/key reach uvicorn's Config so it terminates TLS itself.
    assert captured.get("ssl_certfile") == str(cert.resolve())
    assert captured.get("ssl_keyfile") == str(key.resolve())


def test_run_aborts_when_cert_unparseable(write_config, tmp_path, monkeypatch, capsys):
    # Defense-in-depth: a cert/key that exists and is readable but is NOT valid PEM
    # aborts cleanly (exit 2, our message) via the real SSL pre-flight — no raw
    # traceback, no plain-HTTP fallback. No stub here: the parse genuinely fails on
    # the throwaway non-PEM bytes, and the message must not leak key material.
    cert, key = _tls_cert_key(tmp_path)  # "CERT" / "KEY" — not real PEM
    key.write_text("SUPER-SECRET-KEY-BYTES", encoding="utf-8")
    extra = f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    captured = _stub_server(monkeypatch)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "TLS error" in err
    assert "could not be loaded" in err
    # Both cert AND key PATHS are named so a cert/key mismatch is debuggable...
    assert str(cert.resolve()) in err
    assert str(key.resolve()) in err
    assert "SUPER-SECRET-KEY-BYTES" not in err  # ...but key bytes never surface
    assert captured == {}  # server never constructed; no plain-HTTP fallback


def test_run_aborts_when_tls_cert_missing_at_start(write_config, tmp_path, monkeypatch, capsys):
    # Defense-in-depth: a cert that passed load-time validation but is gone by serve
    # time aborts startup (exit 2) — never a silent fall back to plain HTTP. Patch the
    # server-start resolver to simulate the file vanishing between load and serve.
    cert, key = _tls_cert_key(tmp_path)
    extra = f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    captured = _stub_server(monkeypatch)

    def _boom(field, raw):
        raise ValueError(f"tls.{field} does not exist: {raw}")

    monkeypatch.setattr(cli, "resolve_cert_path", _boom)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 2
    assert "TLS error" in capsys.readouterr().err
    # The server was never constructed (no plain-HTTP fallback).
    assert captured == {}


def test_run_self_signed_provision_generates_and_serves(write_config, tmp_path, monkeypatch):
    # provision = self-signed: _run must call the provisioner and hand the generated
    # cert+key to uvicorn. The provisioner is real (cryptography is a core dep), so this
    # exercises the actual generate path (self-signed branch in _tls_files).
    extra = "tls:\n  provision: self-signed\n  hostnames: [localhost]\n"
    captured = _stub_server(monkeypatch)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 0
    # A real cert+key were generated under state_dir/tls/ and reach uvicorn.
    assert captured.get("ssl_certfile", "").endswith("self-signed.crt")
    assert captured.get("ssl_keyfile", "").endswith("self-signed.key")
    assert Path(captured["ssl_certfile"]).is_file()
    assert Path(captured["ssl_keyfile"]).is_file()


def test_run_self_signed_provision_aborts_on_provisioner_error(
    write_config, tmp_path, monkeypatch, capsys
):
    # A RuntimeError from the provisioner (e.g. cryptography missing) must abort cleanly
    # (exit 2, our TLS error message) — never a silent plain-HTTP fallback. Simulate it
    # by stubbing the provisioner to raise.
    extra = "tls:\n  provision: self-signed\n  hostnames: [localhost]\n"
    captured = _stub_server(monkeypatch)

    def _boom(state_dir, hostnames):
        raise RuntimeError("tls.provision = self-signed requires the 'cryptography' package")

    monkeypatch.setattr(cli, "generate_self_signed", _boom)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "TLS error" in err
    assert "cryptography" in err
    # The server was never constructed (no plain-HTTP fallback).
    assert captured == {}


def test_bare_args_default_to_run(write_config, tmp_path, monkeypatch):
    # Backward compat: `clauster -c x` means `run`.
    ran = {}
    _stub_server(monkeypatch, on_run=lambda s: ran.setdefault("yes", True))
    assert cli.main(["-c", _cfg(write_config, tmp_path)]) == 0
    assert ran == {"yes": True}


def test_run_missing_config_launches_setup_wizard(monkeypatch):
    # #978: a missing config is no longer a fatal error — it's first-run, so `run` serves the
    # loopback setup wizard (which writes a config) instead of exiting 2.
    captured = _stub_server(monkeypatch)
    assert cli.main(["run", "-c", "/no/such/clauster.yml"]) == 0
    # The served app is the setup wizard (its state carries the setup-completion flag), bound
    # to loopback — not the main dashboard app.
    assert hasattr(captured["app"].state, "setup_complete")
    assert captured["host"] == "127.0.0.1"


def test_run_missing_config_wizard_non_loopback_binds_and_mints_token(monkeypatch, capsys):
    # #1017: with CLAUSTER_SETUP_HOST set (the Docker case), the wizard binds that non-loopback
    # host so a published port can reach it, and mints a one-time token printed to the log —
    # the token is what keeps the reachable, auth-less wizard from being an open config-writer.
    monkeypatch.setenv("CLAUSTER_SETUP_HOST", "0.0.0.0")
    captured = _stub_server(monkeypatch)
    assert cli.main(["run", "-c", "/no/such/clauster.yml"]) == 0
    assert captured["host"] == "0.0.0.0"  # bound to the opt-in interface, not loopback
    err = capsys.readouterr().err
    assert "?token=" in err  # the operator gets the gated URL from the container log


@pytest.mark.parametrize("bad", ["abc", "", "0", "99999"])
def test_run_missing_config_invalid_env_port_fails_closed(monkeypatch, capsys, bad):
    # #1017 review: CLAUSTER_PORT is reapplied verbatim over the written config on re-exec, so a
    # set-but-invalid value must fail the wizard UP FRONT — not "complete" setup into a config the
    # restart then refuses to load. An empty captured dict proves no server was ever constructed.
    monkeypatch.setenv("CLAUSTER_PORT", bad)
    captured = _stub_server(monkeypatch)
    assert cli.main(["run", "-c", "/no/such/clauster.yml"]) == 2
    assert "CLAUSTER_PORT" in capsys.readouterr().err
    assert captured == {}  # never served a wizard whose result couldn't boot


def test_run_missing_config_unbindable_env_host_fails_closed(monkeypatch, capsys):
    # #1017 review: an unbindable CLAUSTER_HOST loads fine (any string validates) but fails at the
    # re-exec's bind, so refuse it up front instead of completing setup into an unbindable config.
    monkeypatch.setenv("CLAUSTER_HOST", "clauster.invalid")
    captured = _stub_server(monkeypatch)
    assert cli.main(["run", "-c", "/no/such/clauster.yml"]) == 2
    assert "CLAUSTER_HOST" in capsys.readouterr().err
    assert captured == {}


def test_run_invalid_existing_config_exits_2(write_config, monkeypatch):
    # #978: only a MISSING config triggers first-run. A config file that EXISTS but is invalid
    # must ERROR (exit 2), never wizard-over-and-overwrite it. A nonexistent projects_root
    # fails ClausterConfig validation (a ValueError) — the branch distinct from FileNotFoundError.
    _stub_server(monkeypatch)
    bad = str(write_config("projects_root: /no/such/clauster-projects-dir\n"))
    assert cli.main(["run", "-c", bad]) == 2


def _deny_open_of(cfg: Path):
    """Return a ``Path.open`` replacement that denies *cfg* and delegates every other path."""
    real_open = Path.open

    def deny(self, *args, **kwargs):
        try:
            same = Path(self).resolve() == cfg.resolve()
        except OSError:
            same = os.fspath(self) == os.fspath(cfg)
        if same:
            raise PermissionError(13, "Permission denied", os.fspath(cfg))
        return real_open(self, *args, **kwargs)

    return deny


def test_run_unreadable_existing_config_exits_2(write_config, tmp_path, monkeypatch, capsys):
    # #1439: a config that EXISTS but cannot be read (a root-owned 0600 file under a service
    # user raising PermissionError) is a broken config to report, not a missing one for the
    # wizard. `run` must exit 2 with `clauster: config error:`, never fall through to the setup
    # wizard and offer to overwrite a file the operator merely cannot read — the
    # FileNotFoundError->wizard arm precedes the OSError arm, so a genuinely absent file still
    # wizards (test above). The read is monkeypatched, not a file mode: 0600 is a no-op on the
    # Windows CI leg this must also cover.
    _stub_server(monkeypatch)
    cfg = Path(_cfg(write_config, tmp_path))
    monkeypatch.setattr(Path, "open", _deny_open_of(cfg))
    assert cli.main(["run", "-c", str(cfg)]) == 2
    assert "config error" in capsys.readouterr().err


def test_load_or_exit_unreadable_config_exits_2(write_config, tmp_path, monkeypatch, capsys):
    # #1439: the shared loader for the non-`run` verbs (deps/backup/restore/migrate/...) widened
    # its catch to OSError, so an unreadable existing config exits 2 with `clauster: config
    # error:` like a missing or malformed one — the CLI counterpart of the doctor row — rather
    # than tracebacking. Same monkeypatched read as the route/doctor tests (mode-independent).
    cfg = Path(_cfg(write_config, tmp_path))
    monkeypatch.setattr(Path, "open", _deny_open_of(cfg))
    with pytest.raises(SystemExit) as ei:
        cli._load_or_exit(str(cfg))
    assert ei.value.code == 2
    assert "config error" in capsys.readouterr().err


def test_run_claude_not_found_exits_2(write_config, tmp_path, monkeypatch):
    _stub_server(monkeypatch)
    # point the binary at something that won't resolve
    bad = str(
        write_config(f"claude:\n  binary: definitely-not-claude\nstate_dir: {tmp_path}/.s\n")
    )
    assert cli.main(["run", "-c", bad]) == 2


# ----- hash-password ----------------------------------------------------


def test_hash_password_ok(monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: "hunter2")
    assert cli.main(["hash-password"]) == 0
    assert capsys.readouterr().out.strip().startswith("$argon2")


def test_hash_password_mismatch_exits_2(monkeypatch):
    answers = iter(["a", "b"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: next(answers))
    assert cli.main(["hash-password"]) == 2


def test_hash_password_empty_exits_2(monkeypatch):
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: "")
    assert cli.main(["hash-password"]) == 2


# ----- hash-token (#360) ------------------------------------------------


def test_hash_token_prints_raw_to_stdout_and_hash_to_stderr(capsys):
    assert cli.main(["hash-token"]) == 0
    captured = capsys.readouterr()
    # The raw token (and only it) is on stdout so `hash-token | client` is clean.
    raw = captured.out.strip()
    assert raw.startswith("clauster_pat_")
    assert raw not in captured.err  # raw secret is never echoed into the guidance
    # The hash to paste into the config goes to stderr, and round-trips with the raw.
    assert "api_token_hash:" in captured.err
    assert auth.hash_token(raw) in captured.err
    assert auth.verify_token(raw, auth.hash_token(raw)) is True


# ----- hash-metrics-token (#473) ----------------------------------------


def test_hash_metrics_token_prints_raw_to_stdout_and_hash_to_stderr(capsys):
    assert cli.main(["hash-metrics-token"]) == 0
    captured = capsys.readouterr()
    # The raw token (and only it) is on stdout so the command can be piped cleanly.
    raw = captured.out.strip()
    assert raw.startswith("clauster_pat_")
    assert raw not in captured.err  # raw secret is never echoed into the guidance
    # The hash to paste into observability goes to stderr, and round-trips with the raw.
    assert "metrics_token_hash:" in captured.err
    assert auth.hash_token(raw) in captured.err
    assert auth.verify_token(raw, auth.hash_token(raw)) is True


# ----- api-token: named public-API bearer tokens (#302) -----------------


def test_api_token_issue_prints_raw_once_and_lists_the_label(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "--label", "ci", "-c", cfg]) == 0
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert raw.startswith("clauster_pat_")
    assert raw not in captured.err  # raw secret is never echoed into the guidance
    assert "issued 'ci'" in captured.err

    assert cli.main(["api-token", "list", "-c", cfg]) == 0
    out = capsys.readouterr().out
    assert "ci" in out
    assert "never" in out  # not used yet
    assert raw not in out  # the secret itself is never listed


def test_api_token_issue_duplicate_label_exits_2(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "--label", "ci", "-c", cfg]) == 0
    capsys.readouterr()
    assert cli.main(["api-token", "issue", "--label", "ci", "-c", cfg]) == 2
    assert "already exists" in capsys.readouterr().err


def test_api_token_list_empty_says_so(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "list", "-c", cfg]) == 0
    assert "no named tokens" in capsys.readouterr().err


def test_api_token_list_notes_legacy_hash_when_configured(write_config, tmp_path, capsys):
    _raw, token_hash = auth.mint_token()
    cfg = _cfg(write_config, tmp_path, f"auth:\n  api_token_hash: {token_hash}\n")
    assert cli.main(["api-token", "list", "-c", cfg]) == 0
    assert "legacy auth.api_token_hash" in capsys.readouterr().err


def test_api_token_rotate_replaces_the_secret(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    cli.main(["api-token", "issue", "--label", "ci", "-c", cfg])
    raw1 = capsys.readouterr().out.strip()

    assert cli.main(["api-token", "rotate", "ci", "-c", cfg]) == 0
    captured = capsys.readouterr()
    raw2 = captured.out.strip()
    assert raw2.startswith("clauster_pat_")
    assert raw2 != raw1
    assert "rotated 'ci'" in captured.err


def test_api_token_rotate_unknown_label_exits_2(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "rotate", "ghost", "-c", cfg]) == 2
    assert "no token labeled 'ghost'" in capsys.readouterr().err


def test_api_token_revoke_removes_the_label(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    cli.main(["api-token", "issue", "--label", "ci", "-c", cfg])
    capsys.readouterr()

    assert cli.main(["api-token", "revoke", "ci", "-c", cfg]) == 0
    assert "revoked 'ci'" in capsys.readouterr().err

    assert cli.main(["api-token", "list", "-c", cfg]) == 0
    assert "no named tokens" in capsys.readouterr().err


def test_api_token_revoke_unknown_label_exits_2(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "revoke", "ghost", "-c", cfg]) == 2
    assert "no token labeled 'ghost'" in capsys.readouterr().err


def test_api_token_issue_accepts_positional_label(write_config, tmp_path, capsys):
    # #958 P7: the label works as a positional too, matching rotate/revoke.
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "ci", "-c", cfg]) == 0
    assert "issued 'ci'" in capsys.readouterr().err


def test_api_token_revoke_accepts_label_flag(write_config, tmp_path, capsys):
    # #958 P7 / DF-14: `revoke --label X` used to error; now it works, matching issue.
    cfg = _cfg(write_config, tmp_path)
    cli.main(["api-token", "issue", "ci", "-c", cfg])
    capsys.readouterr()
    assert cli.main(["api-token", "revoke", "--label", "ci", "-c", cfg]) == 0
    assert "revoked 'ci'" in capsys.readouterr().err


def test_api_token_rotate_accepts_label_flag(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    cli.main(["api-token", "issue", "ci", "-c", cfg])
    capsys.readouterr()
    assert cli.main(["api-token", "rotate", "--label", "ci", "-c", cfg]) == 0
    assert "rotated 'ci'" in capsys.readouterr().err


def test_api_token_issue_missing_label_exits_2(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "-c", cfg]) == 2
    assert "a label is required" in capsys.readouterr().err


def test_api_token_conflicting_label_forms_exits_2(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "foo", "--label", "bar", "-c", cfg]) == 2
    assert "not both" in capsys.readouterr().err


def test_api_token_matching_label_forms_ok(write_config, tmp_path, capsys):
    # Giving both forms with the SAME value is harmless (not a conflict).
    cfg = _cfg(write_config, tmp_path)
    assert cli.main(["api-token", "issue", "ci", "--label", "ci", "-c", cfg]) == 0
    assert "issued 'ci'" in capsys.readouterr().err


def test_api_token_no_verb_prints_help_exits_2(capsys):
    assert cli.main(["api-token"]) == 2


def test_api_token_issue_oserror_exits_1(write_config, tmp_path, capsys, monkeypatch):
    from clauster.db.stores import ApiTokenStore

    cfg = _cfg(write_config, tmp_path)
    monkeypatch.setattr(
        ApiTokenStore, "issue", lambda self, label: (_ for _ in ()).throw(OSError("boom"))
    )
    assert cli.main(["api-token", "issue", "--label", "ci", "-c", cfg]) == 1
    assert "api-token issue failed" in capsys.readouterr().err


def test_api_token_rotate_oserror_exits_1(write_config, tmp_path, capsys, monkeypatch):
    from clauster.db.stores import ApiTokenStore

    cfg = _cfg(write_config, tmp_path)
    monkeypatch.setattr(
        ApiTokenStore, "rotate", lambda self, label: (_ for _ in ()).throw(OSError("boom"))
    )
    assert cli.main(["api-token", "rotate", "ci", "-c", cfg]) == 1
    assert "api-token rotate failed" in capsys.readouterr().err


def test_api_token_revoke_oserror_exits_1(write_config, tmp_path, capsys, monkeypatch):
    from clauster.db.stores import ApiTokenStore

    cfg = _cfg(write_config, tmp_path)
    monkeypatch.setattr(
        ApiTokenStore, "revoke", lambda self, label: (_ for _ in ()).throw(OSError("boom"))
    )
    assert cli.main(["api-token", "revoke", "ci", "-c", cfg]) == 1
    assert "api-token revoke failed" in capsys.readouterr().err


# ----- doctor -----------------------------------------------------------


@pytest.fixture
def _port_free(monkeypatch):
    # `_cfg` keeps the default port, which a real server on this host may hold. Report it
    # free, so these tests never send a request to that server.
    monkeypatch.setattr(ops, "_check_port", lambda host, port: ops.Check("port", ops.OK, "free"))


def test_doctor_ok_exit_0(write_config, tmp_path, _port_free):
    assert cli.main(["doctor", "-c", _cfg(write_config, tmp_path)]) == 0


def test_doctor_failure_exit_1(write_config, tmp_path, _port_free):
    assert (
        cli.main(["doctor", "-c", _cfg(write_config, tmp_path, '  min_version: "9.9.9"\n')]) == 1
    )


def _capture_doctor(monkeypatch, ok: bool = True) -> list:
    seen: list = []

    def _fake(config_path, *, token):
        seen.append(token)
        return ops.DoctorReport(
            [ops.Check("bundle", ops.OK if ok else ops.FAIL, "files present")],
            ok,
            "showing the results of the running server on port 1",
        )

    monkeypatch.setattr(ops, "run_cli_doctor", _fake)
    return seen


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        ([], None, None),
        ([], "from-env", "from-env"),
        (["--token", "from-flag"], "from-env", "from-flag"),
        (["--token", "  padded  "], None, "padded"),
        (["--token", "   "], None, None),
    ],
)
def test_doctor_token_comes_from_the_flag_or_the_variable(monkeypatch, argv, env, expected):
    if env is None:
        monkeypatch.delenv("CLAUSTER_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("CLAUSTER_API_TOKEN", env)
    seen = _capture_doctor(monkeypatch)
    assert cli.main(["doctor", *argv]) == 0
    assert seen == [expected]


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_doctor_prints_whose_results_first(monkeypatch, capsys, ok, code):
    _capture_doctor(monkeypatch, ok=ok)
    assert cli.main(["doctor", "--token", "t0k"]) == code
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0] == "clauster: showing the results of the running server on port 1"
    assert "bundle" in lines[1]
    assert "t0k" not in err


# ----- backup / restore / migrate --------------------------------------


def test_backup_then_restore(write_config, tmp_path, capsys):
    cfg = _cfg(write_config, tmp_path)
    Path(f"{tmp_path}/.cstate").mkdir(parents=True, exist_ok=True)
    (Path(f"{tmp_path}/.cstate") / "state.json").write_text('{"schema_version":1,"instances":{}}')
    outdir = tmp_path / "bk"
    outdir.mkdir()
    assert cli.main(["backup", "-c", cfg, "-o", str(outdir)]) == 0
    archive = capsys.readouterr().out.strip().splitlines()[-1]
    assert Path(archive).is_file()
    assert cli.main(["restore", archive, "--state-dir", str(tmp_path / "restored")]) == 0
    assert (tmp_path / "restored" / "state.json").is_file()


def test_restore_missing_backup_exit_2(tmp_path):
    assert (
        cli.main(
            [
                "restore",
                str(tmp_path / "nope.tar.gz"),
                "--state-dir",
                str(tmp_path / "r"),
            ]
        )
        == 2
    )


def test_migrate_exit_0(write_config, tmp_path):
    cfg = _cfg(write_config, tmp_path)
    sd = Path(f"{tmp_path}/.cstate")
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "state.json").write_text(json.dumps({"schema_version": 0, "instances": {}}))
    assert cli.main(["migrate", "-c", cfg]) == 0
    assert json.loads((sd / "state.json").read_text())["schema_version"] == 1


def test_migrate_corrupt_exit_1_without_writing(write_config, tmp_path, capsys):
    # Exit 0 with "0 instance record(s)" is indistinguishable from a genuinely empty
    # migrate, and this command rewrites what it reads. A corrupt file must exit
    # non-zero, say why, and leave the file alone.
    cfg = _cfg(write_config, tmp_path)
    sd = Path(f"{tmp_path}/.cstate")
    sd.mkdir(parents=True, exist_ok=True)
    payload = "[" * 100_000
    (sd / "state.json").write_text(payload, encoding="utf-8")

    assert cli.main(["migrate", "-c", cfg]) == 1

    assert "refusing to rewrite state.json" in capsys.readouterr().err
    assert (sd / "state.json").read_text(encoding="utf-8") == payload


def test_backup_failure_exit_1(write_config, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "clauster.ops.make_backup",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert cli.main(["backup", "-c", _cfg(write_config, tmp_path)]) == 1


def test_run_warns_on_insecure_cookie(write_config, tmp_path, monkeypatch, capsys):
    from clauster import auth

    pw = auth.hash_password(auth.make_hasher(), "pw")
    extra = f'auth:\n  enabled: true\n  password_required: true\n  password_hash: "{pw}"\n'
    cfg = _cfg(write_config, tmp_path, extra)
    _stub_server(monkeypatch)
    assert cli.main(["run", "-c", cfg]) == 0
    err = capsys.readouterr().err
    assert "WARNING" in err and "Secure" in err


def test_run_quiets_cookie_warning_under_tls(write_config, tmp_path, monkeypatch, capsys):
    # With native TLS the connection is https, so the cookie ships Secure under
    # cookie_secure: auto — the plain-http warning must NOT fire.
    from clauster import auth

    cert, key = _tls_cert_key(tmp_path)
    pw = auth.hash_password(auth.make_hasher(), "pw")
    extra = (
        f'auth:\n  enabled: true\n  password_required: true\n  password_hash: "{pw}"\n'
        f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    )
    cfg = _cfg(write_config, tmp_path, extra)
    captured = _stub_server(monkeypatch)
    monkeypatch.setattr(cli, "_verify_cert_chain", lambda cert, key: None)
    assert cli.main(["run", "-c", cfg]) == 0
    err = capsys.readouterr().err
    assert "WARNING" not in err
    # And the banner advertises https rather than http.
    assert f"https://127.0.0.1:{7621}" in err
    assert captured.get("ssl_certfile") == str(cert.resolve())


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_run_warns_on_world_readable_key(write_config, tmp_path, monkeypatch, capsys):
    # Non-fatal hygiene nudge: an over-permissive (group/other-accessible) private key
    # warns but STILL serves (rc 0, server constructed) — never aborts startup.
    cert, key = _tls_cert_key(tmp_path)
    key.chmod(0o644)  # group + other readable
    extra = f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    captured = _stub_server(monkeypatch)
    monkeypatch.setattr(cli, "_verify_cert_chain", lambda cert, key: None)
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)])
    assert rc == 0  # non-fatal: it warns but serves
    err = capsys.readouterr().err
    assert "WARNING" in err and "group/other-accessible" in err
    assert captured.get("ssl_certfile") == str(cert.resolve())  # server still wired up


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_run_silent_for_owner_only_key(write_config, tmp_path, monkeypatch, capsys):
    # A 0600 key is the correct posture — no warning.
    cert, key = _tls_cert_key(tmp_path)
    key.chmod(0o600)  # owner-only
    extra = f"tls:\n  cert_file: {cert}\n  key_file: {key}\n"
    _stub_server(monkeypatch)
    monkeypatch.setattr(cli, "_verify_cert_chain", lambda cert, key: None)
    assert cli.main(["run", "-c", _cfg(write_config, tmp_path, extra)]) == 0
    assert "group/other-accessible" not in capsys.readouterr().err


def test_key_perms_warning_skipped_on_non_posix(tmp_path, monkeypatch, capsys):
    # On Windows (os.name != "posix") the mode-bit check is skipped entirely — even a
    # would-be over-permissive key produces no warning, since the bits don't apply.
    key = tmp_path / "key.pem"
    key.write_text("KEY", encoding="utf-8")
    monkeypatch.setattr(cli.os, "name", "nt")
    cli._warn_if_key_world_readable(key)
    assert capsys.readouterr().err == ""


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode-bit check path")
def test_key_perms_warning_silent_when_stat_raises_oserror(capsys):
    # The key was just resolved+readable, so a stat() OSError here means a racey unlink.
    # The hygiene check must return silently (no warning, no raise), never fail-closed.
    # _warn_if_key_world_readable only calls key.stat(), so a stand-in whose .stat()
    # raises drives the real try/except without touching the filesystem.
    class _RaceyKey:
        def stat(self):
            raise OSError("simulated: key vanished between resolve and stat")

    cli._warn_if_key_world_readable(_RaceyKey())
    assert capsys.readouterr().err == ""


def test_reexec_argv_frozen_drops_duplicate_binary_path(monkeypatch):
    # #1014: a PyInstaller one-file build has sys.executable == sys.argv[0] == the
    # binary path, so re-execing with both ([BIN, BIN, "run", ...]) hands argparse a
    # stray positional and aborts the restart. When frozen, argv[0] is dropped.
    monkeypatch.setattr(cli.deps, "is_frozen", lambda: True)
    monkeypatch.setattr(cli.sys, "executable", "/opt/clauster/clauster")
    monkeypatch.setattr(cli.sys, "argv", ["/opt/clauster/clauster", "run", "-c", "cfg.yml"])
    assert cli._reexec_argv() == ["/opt/clauster/clauster", "run", "-c", "cfg.yml"]


def test_reexec_argv_source_keeps_interpreter_and_script(monkeypatch):
    # A source/venv run has a distinct interpreter and script path; both are kept so
    # os.execv re-invokes `python <script> run …` correctly.
    monkeypatch.setattr(cli.deps, "is_frozen", lambda: False)
    monkeypatch.setattr(cli.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(cli.sys, "argv", ["/venv/bin/clauster", "run", "-c", "cfg.yml"])
    assert cli._reexec_argv() == [
        "/usr/bin/python3",
        "/venv/bin/clauster",
        "run",
        "-c",
        "cfg.yml",
    ]


def test_run_reexecs_when_restart_requested(write_config, tmp_path, monkeypatch):
    # #483: when the in-app restart endpoint flips app.state.restart_requested during
    # serve(), _run re-execs in place exactly once after the server returns.
    calls = []
    monkeypatch.setattr(cli, "_reexec", lambda: calls.append(1))

    def _request_restart(server):
        server.config.app.state.restart_requested = True

    _stub_server(monkeypatch, on_run=_request_restart)
    assert cli.main(["run", "-c", _cfg(write_config, tmp_path)]) == 0
    assert calls == [1]


def test_run_does_not_reexec_on_normal_shutdown(write_config, tmp_path, monkeypatch):
    # A plain shutdown (no restart request) must NOT re-exec — it exits cleanly.
    calls = []
    monkeypatch.setattr(cli, "_reexec", lambda: calls.append(1))
    _stub_server(monkeypatch)  # on_run is a no-op: restart_requested stays False
    assert cli.main(["run", "-c", _cfg(write_config, tmp_path)]) == 0
    assert calls == []


# ----- install-service --------------------------------------------------


@pytest.mark.parametrize(
    "kind,marker",
    [
        ("systemd", "[Service]"),
        ("launchd", "<plist"),
        ("windows", "add --name Clauster"),
    ],
)
def test_install_service(kind, marker, capsys):
    assert cli.main(["install-service", kind, "-c", "/etc/clauster/clauster.yml"]) == 0
    assert marker in capsys.readouterr().out


def test_install_service_windows_warns_when_shawl_missing(monkeypatch, capsys):
    # install-service windows warns upfront if Shawl isn't installed (managed dir or PATH) — not
    # fatal, the script still prints (they can `clauster deps install shawl`, then run it).
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)  # shawl not on PATH
    assert cli.main(["install-service", "windows", "-c", "/etc/clauster/clauster.yml"]) == 0
    err = capsys.readouterr().err
    assert "Shawl" in err and "clauster deps install shawl" in err


def test_install_service_windows_no_warn_when_shawl_present(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/shawl")
    assert cli.main(["install-service", "windows", "-c", "/etc/clauster/clauster.yml"]) == 0
    assert "isn't installed" not in capsys.readouterr().err


def test_install_service_bad_kind_exits_2():
    with pytest.raises(SystemExit) as ei:  # argparse choices -> exit 2
        cli.main(["install-service", "upstart"])
    assert ei.value.code == 2


def test_recap_hook_subcommand_dispatches(monkeypatch):
    # The hidden frozen-binary entry point dispatches to the recap hook and exits 0
    # (and isn't rewritten to `run` by the bare-args shim).
    called = {"ran": False}
    monkeypatch.setattr(
        "clauster.hooks.resume_recap.main", lambda: called.__setitem__("ran", True)
    )
    assert cli.main(["__recap-hook__"]) == 0
    assert called["ran"] is True


def test_main_releases_the_bundle_dll_directory_before_any_dispatch(monkeypatch):
    # TASK-505: every form of the binary, the hidden ones too, resets the DLL directory its
    # children would inherit, and does so before the subcommand runs.
    order: list[str] = []
    monkeypatch.setattr(
        cli.procutil, "release_bundle_dll_directory", lambda: order.append("release")
    )
    monkeypatch.setattr("clauster.hooks.resume_recap.main", lambda: order.append("recap"))
    assert cli.main(["__recap-hook__"]) == 0
    assert order == ["release", "recap"]


def test_recap_hook_subcommand_swallows_errors(monkeypatch):
    # A hook must never break the session it serves: an error in the recap still exits 0.
    def boom():
        raise RuntimeError("simulated recap failure")

    monkeypatch.setattr("clauster.hooks.resume_recap.main", boom)
    assert cli.main(["__recap-hook__"]) == 0


def test_pty_keeper_subcommand_forwards_to_keeper_main(monkeypatch):
    # The frozen-binary keeper entry point hands argv[1:] to pty_keeper.main and returns
    # its rc verbatim (and isn't rewritten to `run` by the bare-args shim).
    seen: dict[str, list[str]] = {}

    def fake_keeper_main(argv):
        seen["argv"] = argv
        return 7

    monkeypatch.setattr(cli.pty_keeper, "main", fake_keeper_main)
    rc = cli.main(["__pty-keeper__", "--sidecar", "/s.json", "--", "claude", "--rc", "p"])
    assert rc == 7
    assert seen["argv"] == ["--sidecar", "/s.json", "--", "claude", "--rc", "p"]


def test_stream_keeper_subcommand_forwards_to_keeper_main(monkeypatch):
    # TASK-611: the frozen binary runs the stream keeper as `<exe> __stream-keeper__ …`.
    seen: dict[str, list[str]] = {}

    def fake_keeper_main(argv):
        seen["argv"] = argv
        return 8

    monkeypatch.setattr(cli.stream_keeper, "main", fake_keeper_main)
    rc = cli.main(["__stream-keeper__", "--dir", "/d", "--", "/bin/claude", "-p"])
    assert rc == 8
    assert seen["argv"] == ["--dir", "/d", "--", "/bin/claude", "-p"]


def test_install_service_write_to_path(tmp_path, capsys):
    dest = tmp_path / "clauster.service"
    rc = cli.main(
        ["install-service", "systemd", "-c", "/etc/clauster/clauster.yml", "--write", str(dest)]
    )
    assert rc == 0
    assert "[Service]" in dest.read_text(encoding="utf-8")
    assert "KillMode=process" in dest.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert str(dest) in err and "daemon-reload" in err  # confirms write + next-step hint


def test_install_service_write_unwritable_returns_1(tmp_path, capsys, monkeypatch):
    # A write the process can't perform fails closed with a hint, not a traceback.
    def boom(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "write_text", boom)
    rc = cli.main(["install-service", "systemd", "--write", str(tmp_path / "x.service")])
    assert rc == 1
    assert "sudo" in capsys.readouterr().err.lower()


def test_install_service_write_non_permission_oserror_returns_1(tmp_path, capsys, monkeypatch):
    # A non-PermissionError write failure (e.g. ENOSPC) also fails closed with the
    # error line, but WITHOUT the privilege hint (that's PermissionError-specific).
    def boom(self, *a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_text", boom)
    rc = cli.main(["install-service", "systemd", "--write", str(tmp_path / "x.service")])
    assert rc == 1
    err = capsys.readouterr().err
    assert "could not write" in err.lower()
    assert "privileges" not in err.lower()  # the sudo hint is PermissionError-only


def test_install_service_write_prints_launchd_next_step(tmp_path, capsys):
    # launchd --write writes the plist + prints the launchctl next-step (systemd covered above;
    # windows --write registers directly, covered separately below).
    dest = tmp_path / "clauster.launchd"
    rc = cli.main(
        ["install-service", "launchd", "-c", "/etc/clauster/clauster.yml", "--write", str(dest)]
    )
    assert rc == 0
    assert "<plist" in dest.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert str(dest) in err and "launchctl load" in err


def _fake_run(calls, *, returncode=0, stderr=""):
    def run(argv, **kwargs):
        calls.append(argv)
        return types.SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    return run


def test_install_service_windows_write_registers_service(monkeypatch, capsys):
    # --write on Windows runs the registration commands directly (shawl add + sc), no .bat.
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)
    calls: list[list[str]] = []
    monkeypatch.setattr(cli.subprocess, "run", _fake_run(calls))
    rc = cli.main(["install-service", "windows", "-c", "/etc/clauster/clauster.yml", "--write"])
    assert rc == 0
    assert any("add" in c and "Clauster" in c for c in calls)  # shawl add
    assert ["sc", "start", "Clauster"] in calls
    assert "registered and started" in capsys.readouterr().err.lower()


def test_install_service_windows_write_needs_shawl(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: False)
    rc = cli.main(["install-service", "windows", "--write"])
    assert rc == 1
    assert "clauster deps install shawl" in capsys.readouterr().err


def test_install_service_windows_write_surfaces_sc_failure(monkeypatch, capsys):
    # A non-zero sc/shawl exit (e.g. not elevated → access denied) fails closed with an
    # elevation hint + non-zero return — never a partial-then-"done".
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)
    monkeypatch.setattr(
        cli.subprocess, "run", _fake_run([], returncode=5, stderr="Access is denied")
    )
    rc = cli.main(["install-service", "windows", "--write"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Access is denied" in err and "elevat" in err.lower()


def test_install_service_write_without_path_uses_default(tmp_path, monkeypatch, capsys):
    dest = tmp_path / "clauster.service"
    monkeypatch.setattr(cli.ops, "default_service_path", lambda _kind: dest)
    rc = cli.main(["install-service", "systemd", "--write"])
    assert rc == 0
    assert dest.is_file()
    assert "KillMode=process" in dest.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert str(dest) in err and "daemon-reload" in err


# ----- process title (instance_name) ------------------------------------


def test_process_title_none_without_instance_name(projects_root):
    assert cli._process_title(ClausterConfig(projects_root=projects_root)) is None


def test_process_title_formats_instance_name(projects_root):
    cfg = ClausterConfig(projects_root=projects_root, instance_name="dev")
    assert cli._process_title(cfg) == "clauster[dev]"


def test_set_process_title_calls_setproctitle(projects_root, monkeypatch):
    seen: list[str] = []
    fake = type("S", (), {"setproctitle": staticmethod(lambda t: seen.append(t))})
    monkeypatch.setattr(cli, "_setproctitle", fake)
    cli._set_process_title(ClausterConfig(projects_root=projects_root, instance_name="dev"))
    assert seen == ["clauster[dev]"]


def test_set_process_title_noop_without_name(projects_root, monkeypatch):
    seen: list[str] = []
    fake = type("S", (), {"setproctitle": staticmethod(lambda t: seen.append(t))})
    monkeypatch.setattr(cli, "_setproctitle", fake)
    cli._set_process_title(ClausterConfig(projects_root=projects_root))
    assert seen == []


def test_set_process_title_swallows_runtime_error(projects_root, monkeypatch):
    # The retitle is cosmetic: a setproctitle() that throws at runtime (restricted
    # env / platform quirk / permissions) must never crash `clauster run`.
    def boom(_title):
        raise RuntimeError("no can do")

    fake = type("S", (), {"setproctitle": staticmethod(boom)})
    monkeypatch.setattr(cli, "_setproctitle", fake)
    cli._set_process_title(ClausterConfig(projects_root=projects_root, instance_name="dev"))


def test_import_without_setproctitle_degrades_to_noop(projects_root, monkeypatch):
    # setproctitle is a hard dep, but the import guard degrades to None on an exotic
    # platform where the wheel is missing. Force `import setproctitle` to raise by
    # poisoning sys.modules, reload, and assert the fallback fired AND that a retitle
    # with a real title still no-ops instead of crashing — then reload to restore.
    import importlib

    monkeypatch.setitem(sys.modules, "setproctitle", None)
    try:
        importlib.reload(cli)
        # A title WOULD be produced (instance_name set), so this exercises the lazy
        # import failing and the `module is not None` guard, not the empty-title path.
        cli._set_process_title(ClausterConfig(projects_root=projects_root, instance_name="dev"))
        assert cli._setproctitle is None
    finally:
        monkeypatch.undo()
        importlib.reload(cli)


def test_importing_the_cli_and_keeper_does_not_import_setproctitle():
    # TASK-503: on macOS `import setproctitle` alone rewrites the process's argv into one
    # space-joined string, and the frozen pty keeper is dispatched from clauster.__main__.
    # A rewritten keeper argv fails `procutil.is_keeper_cmdline`, so the runner could not
    # adopt, reattach or stop it. A fresh interpreter, so earlier imports cannot hide it.
    code = (
        "import sys, clauster.__main__, clauster.pty_keeper; print('setproctitle' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    )
    assert result.stdout.strip() == "False", result.stderr


def test_load_setproctitle_imports_once_and_only_when_asked(monkeypatch):
    monkeypatch.setattr(cli, "_setproctitle", cli._SETPROCTITLE_UNLOADED)
    first = cli._load_setproctitle()
    assert first is sys.modules["setproctitle"]
    assert cli._load_setproctitle() is first


def test_set_process_title_without_a_title_does_not_load_setproctitle(projects_root, monkeypatch):
    monkeypatch.setattr(cli, "_setproctitle", cli._SETPROCTITLE_UNLOADED)
    cli._set_process_title(ClausterConfig(projects_root=projects_root))
    assert cli._setproctitle is cli._SETPROCTITLE_UNLOADED


def test_api_token_list_db_error_exits_1_not_empty(write_config, tmp_path, capsys, monkeypatch):
    """A DB failure during `api-token list` exits 1 loudly (Greptile P1 on #805).

    The store now raises OSError instead of degrading to [] — the CLI must relay
    that as a command error, never print "no named tokens" with a success exit.
    """
    from clauster.db.stores import ApiTokenStore

    cfg = _cfg(write_config, tmp_path)

    def _boom(self):
        raise OSError("api-token list failed: database is locked")

    monkeypatch.setattr(ApiTokenStore, "list_all", _boom)
    assert cli.main(["api-token", "list", "-c", cfg]) == 1
    captured = capsys.readouterr()
    assert "api-token list failed" in captured.err
    assert "no named tokens" not in captured.err  # the false-empty message must not appear


def test_api_token_verbs_report_db_bootstrap_failure_cleanly(
    write_config, tmp_path, capsys, monkeypatch
):
    """Persistence() failing (migration/unreadable DB) exits with a clean CLI error.

    Greptile P2 on #805: the fail-closed bootstrap raises MigrationError BEFORE any
    verb-level error handling — every api-token verb must surface a command error
    via _open_persistence_or_exit, not an uncaught traceback.
    """
    from clauster.db.bootstrap import MigrationError

    cfg = _cfg(write_config, tmp_path)

    def _boom(state_dir):
        raise MigrationError("schema could not be brought to head")

    monkeypatch.setattr(cli, "Persistence", _boom)
    for verb in (
        ["api-token", "issue", "--label", "x", "-c", cfg],
        ["api-token", "list", "-c", cfg],
        ["api-token", "rotate", "x", "-c", cfg],
        ["api-token", "revoke", "x", "-c", cfg],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli.main(verb)
        assert exc_info.value.code == 1
        assert "could not open the database" in capsys.readouterr().err


# ----- audited coverage gaps (2026-07 audit) -----------------------------


def test_restore_nonempty_dest_without_force_exit_1(write_config, tmp_path, capsys):
    # __main__.py 353-355: `clauster restore` into a non-empty state dir without
    # --force must refuse with exit 1 and say why — never overwrite live state.
    cfg = _cfg(write_config, tmp_path)
    state = Path(f"{tmp_path}/.cstate")
    state.mkdir(parents=True, exist_ok=True)
    (state / "state.json").write_text('{"schema_version":1,"instances":{}}')
    outdir = tmp_path / "bk"
    outdir.mkdir()
    assert cli.main(["backup", "-c", cfg, "-o", str(outdir)]) == 0
    archive = capsys.readouterr().out.strip().splitlines()[-1]

    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "live.json").write_text("precious")
    rc = cli.main(["restore", archive, "--state-dir", str(dest)])
    assert rc == 1
    assert "not empty" in capsys.readouterr().err
    assert (dest / "live.json").read_text() == "precious"  # nothing was touched


def test_restore_unsafe_archive_exit_1(tmp_path, capsys):
    # __main__.py 356-358: a path-traversal member surfaces as an explicit refusal
    # (exit 1 + "refused unsafe backup"), the CLI face of the tar traversal guard.
    import io
    import tarfile

    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo("../evil.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    rc = cli.main(["restore", str(bad), "--state-dir", str(tmp_path / "st")])
    assert rc == 1
    assert "refused unsafe backup" in capsys.readouterr().err
    assert not (tmp_path / "evil.txt").exists()


def test_run_version_probe_generic_failure_exit_2(write_config, tmp_path, monkeypatch, capsys):
    # __main__.py 861-863: a non-ClaudeNotFound probe failure (hung/broken binary)
    # aborts run with exit 2 and a clear message — fail closed before serving.
    monkeypatch.setattr(
        "clauster.__main__.claude_cli.claude_version",
        lambda b: (_ for _ in ()).throw(RuntimeError("probe wedged")),
    )
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path)])
    assert rc == 2
    assert "could not probe claude version" in capsys.readouterr().err


def _auth_config(projects_root) -> ClausterConfig:
    config = ClausterConfig(projects_root=projects_root)
    config.auth.enabled = True
    config.auth.password_required = True
    config.auth.password_hash = "$argon2id$fake"
    return config


def test_cookie_warning_silent_when_secure_always(projects_root, capsys):
    # __main__.py 719-720: cookie_secure "always" forces the Secure flag regardless
    # of scheme, so the plain-http warning must stay silent.
    config = _auth_config(projects_root)
    config.auth.cookie_secure = "always"
    cli._warn_if_cookie_insecure(config)
    assert "WARNING" not in capsys.readouterr().err


def test_cookie_warning_silent_behind_tls_reverse_proxy(projects_root, capsys):
    # __main__.py 724-725: a configured reverse proxy is expected to terminate TLS
    # (Secure ships via X-Forwarded-Proto), so the warning must stay silent.
    config = _auth_config(projects_root)
    config.auth.reverse_proxy.enabled = True
    cli._warn_if_cookie_insecure(config)
    assert "WARNING" not in capsys.readouterr().err


# ----- deps: optional-extras lifecycle (#904 slice 2a) ------------------


def test_deps_list_runs_and_prints_table(write_config, tmp_path, capsys):
    rc = cli.main(["deps", "list", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "EXTRA" in out and "DIST" in out
    assert "apprise" in out  # the notify extra's dist always appears in the listing


def test_deps_install_delegates_to_deps_module(write_config, tmp_path, monkeypatch):
    calls = {}

    def _stub(extra, state_dir, *, assume_yes):
        calls.update(extra=extra, state_dir=str(state_dir), assume_yes=assume_yes)
        return 0

    monkeypatch.setattr(cli.deps, "install_extra", _stub)
    rc = cli.main(["deps", "install", "notify", "-c", _cfg(write_config, tmp_path), "--yes"])
    assert rc == 0
    assert calls["extra"] == "notify"
    assert calls["assume_yes"] is True
    assert calls["state_dir"].endswith(".cstate")  # resolved from config, not a literal


def test_deps_uninstall_delegates_to_deps_module(write_config, tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        cli.deps, "uninstall_extra", lambda extra, state_dir: calls.update(extra=extra) or 0
    )
    rc = cli.main(["deps", "uninstall", "notify", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    assert calls["extra"] == "notify"


def test_deps_no_subcommand_prints_help_and_returns_2(capsys):
    rc = cli.main(["deps"])
    assert rc == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_deps_install_rejects_unknown_extra(write_config, tmp_path):
    # argparse `choices` rejects an unknown extra before any handler runs (exit 2).
    with pytest.raises(SystemExit) as ei:
        cli.main(["deps", "install", "bogus", "-c", _cfg(write_config, tmp_path)])
    assert ei.value.code == 2


def test_run_puts_side_installed_extras_on_sys_path(write_config, tmp_path, monkeypatch):
    # `run` must add <state_dir>/deps to sys.path (frozen-only, inside deps.add_...) BEFORE
    # create_app imports anything that needs an extra. Assert the wiring calls it once.
    _stub_server(monkeypatch)
    seen = []
    monkeypatch.setattr(cli.deps, "add_deps_dir_to_sys_path", lambda sd: seen.append(str(sd)))
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    assert len(seen) == 1 and seen[0].endswith(".cstate")


def test_run_applies_the_external_pyte_path_shim(write_config, tmp_path, monkeypatch):
    # #1310: the CLAUSTER_PYTE_PATH shim must run at serve startup, not only from doctor and
    # the lazy import — otherwise the availability probe can't see an env-provided pyte and
    # the disabled Live-terminal control prevents the lazy import that would have fixed it.
    _stub_server(monkeypatch)
    seen = []
    monkeypatch.setattr(cli.pty_screen, "_maybe_add_external_pyte_path", lambda: seen.append(True))
    rc = cli.main(["run", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    assert len(seen) == 1


def test_deps_list_reports_installed_but_not_loaded(write_config, tmp_path, capsys):
    # A dist present in <state_dir>/deps but not importable shows "installed …; restart to load".
    cfg = _cfg(write_config, tmp_path)
    info = tmp_path / ".cstate" / "deps" / "apprise-1.9.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: apprise\nVersion: 1.9.0\n", encoding="utf-8"
    )
    rc = cli.main(["deps", "list", "-c", cfg])
    assert rc == 0
    out = capsys.readouterr().out
    assert "installed" in out and "1.9.0" in out and "restart to load" in out


def test_deps_install_routes_binary_to_binary_dep(write_config, tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        cli.deps,
        "install_binary_dep",
        lambda key, state_dir, *, assume_yes: calls.update(key=key, yes=assume_yes) or 0,
    )
    rc = cli.main(["deps", "install", "shawl", "-c", _cfg(write_config, tmp_path), "--yes"])
    assert rc == 0
    assert calls == {"key": "shawl", "yes": True}


def test_deps_uninstall_routes_binary_to_binary_dep(write_config, tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        cli.deps, "uninstall_binary_dep", lambda key, state_dir: calls.update(key=key) or 0
    )
    rc = cli.main(["deps", "uninstall", "shawl", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0 and calls["key"] == "shawl"


def test_deps_list_marks_an_off_platform_extra_na(write_config, tmp_path, capsys, monkeypatch):
    # A platform-scoped extra that doesn't apply here renders "n/a (other platform)" —
    # forced via applies() so every OS leg exercises the arm its own platform never takes.
    monkeypatch.setattr(cli.deps, "applies", lambda entry: False)
    rc = cli.main(["deps", "list", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "n/a" in out and "(other platform)" in out


def test_deps_list_marks_an_off_platform_binary_na(write_config, tmp_path, capsys, monkeypatch):
    # resolve_binary_dep returns None for another platform/arch; the row must say so.
    monkeypatch.setattr(cli.deps, "resolve_binary_dep", lambda key: None)
    rc = cli.main(["deps", "list", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    assert "(other platform/arch)" in capsys.readouterr().out


def test_deps_list_includes_shawl_binary(write_config, tmp_path, capsys):
    rc = cli.main(["deps", "list", "-c", _cfg(write_config, tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "shawl" in out and "(binary)" in out


def test_deps_list_shawl_status_on_win32(write_config, tmp_path, monkeypatch, capsys):
    # On Windows the shawl binary row flips missing → installed once it's in the managed bin dir.
    monkeypatch.setattr(cli.deps.sys, "platform", "win32")
    # deps list now resolves the same way doctor does (#1013), which includes a PATH lookup;
    # stub it to a miss so the managed-dir transition is what this test exercises (and so the
    # simulated-win32 platform doesn't drive real shutil.which into a Windows-only _winapi call).
    monkeypatch.setattr("shutil.which", lambda name: None)
    cfg = _cfg(write_config, tmp_path)
    cli.main(["deps", "list", "-c", cfg])
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("shawl"))
    assert "missing" in line
    exe = cli.deps.managed_bin_dir(f"{tmp_path}/.cstate") / "shawl.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    cli.main(["deps", "list", "-c", cfg])
    line2 = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("shawl"))
    assert "installed" in line2


def test_deps_list_claustrum_on_path_shows_installed(write_config, tmp_path, monkeypatch, capsys):
    # #1013 Bug 2: deps list must agree with doctor — a claustrum resolvable on PATH (or via a
    # configured binary) reads as "installed" with its resolved path, not a false "missing".
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/local/bin/claustrum" if "claustrum" in name else None
    )
    cli.main(["deps", "list", "-c", _cfg(write_config, tmp_path)])
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("claustrum"))
    assert "installed" in line
    assert "/usr/local/bin/claustrum" in line


def test_shawl_available_true_via_managed_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.deps.sys, "platform", "win32")  # shawl only resolves on win32
    exe = cli.deps.managed_bin_dir(tmp_path) / "shawl.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    assert cli._shawl_available(str(tmp_path)) is True


def test_install_service_windows_write_rejects_bad_path(monkeypatch, capsys):
    # An illegal `"` in a path makes windows_service_commands raise → surfaced as exit 2.
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)

    def _boom(**_k):
        raise ValueError("path contains an illegal double-quote: 'C:\\\\a\"b'")

    monkeypatch.setattr(cli.ops, "windows_service_commands", _boom)
    rc = cli.main(["install-service", "windows", "--write"])
    assert rc == 2
    assert "double-quote" in capsys.readouterr().err


def test_install_service_windows_write_handles_spawn_error(monkeypatch, capsys):
    # If shawl.exe can't be launched (FileNotFoundError from subprocess), fail closed, not crash.
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)

    def _boom(argv, **_k):
        raise FileNotFoundError("shawl.exe")

    monkeypatch.setattr(cli.subprocess, "run", _boom)
    rc = cli.main(["install-service", "windows", "--write"])
    assert rc == 1
    assert "could not run" in capsys.readouterr().err


def test_install_service_windows_write_rolls_back_partial(monkeypatch, capsys):
    # shawl add succeeds but sc config fails → the created service is rolled back (sc delete) so a
    # retry isn't blocked by "already exists".
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)
    calls: list[list[str]] = []

    def run(argv, **_k):
        calls.append(argv)
        rc = 1 if argv[:2] == ["sc", "config"] else 0  # add ok, config fails, delete ok
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="boom")

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert cli.main(["install-service", "windows", "--write"]) == 1
    assert ["sc", "delete", "Clauster"] in calls
    assert "rolled back" in capsys.readouterr().err


def test_install_service_windows_write_rollback_delete_failure_is_surfaced(monkeypatch, capsys):
    # If the rollback delete ALSO fails (still not elevated), say so + tell them to remove it.
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)

    def run(argv, **_k):
        rc = 0 if argv[1:2] == ["add"] else 1  # only `<shawl> add` succeeds; config + delete fail
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="Access is denied")

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert cli.main(["install-service", "windows", "--write"]) == 1
    assert "could not roll back" in capsys.readouterr().err


def test_install_service_windows_write_rollback_spawn_error_is_surfaced(monkeypatch, capsys):
    # If the rollback `sc delete` itself can't even launch (OSError), the helper must not raise —
    # surface the manual-cleanup step instead of a traceback escaping an already-failing path.
    monkeypatch.setattr(cli, "_shawl_available", lambda _sd: True)

    def run(argv, **_k):
        if argv == ["sc", "delete", "Clauster"]:
            raise FileNotFoundError("sc")  # rollback spawn fails
        rc = 1 if argv[:2] == ["sc", "config"] else 0  # add ok, config fails → triggers rollback
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="boom")

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert cli.main(["install-service", "windows", "--write"]) == 1
    assert "could not roll back" in capsys.readouterr().err


def test_load_or_exit_rejects_malformed_yaml_cleanly(tmp_path, capsys):
    # `yaml.YAMLError` is NOT a subclass of `ValueError`, so a syntactically broken config
    # escaped the catch as a raw parser traceback — out of EVERY CLI verb, since they all
    # route through here. A stray tab or unclosed quote is the likeliest first-run mistake,
    # so it has to be one line and exit 2 like the other two failure shapes.
    bad = tmp_path / "clauster.yml"
    bad.write_text('server:\n  host: "unclosed\n   - broken: [\n')

    with pytest.raises(SystemExit) as excinfo:
        cli._load_or_exit(str(bad))

    assert excinfo.value.code == 2
    assert "config error" in capsys.readouterr().err


def _malformed_cfg(tmp_path):
    """A clauster.yml that EXISTS but does not parse (the commonest first-run mistake)."""
    bad = tmp_path / "clauster.yml"
    bad.write_text('server:\n  host: "unclosed\n   - broken: [\n')
    return str(bad)


def test_run_verb_reports_malformed_yaml_instead_of_tracebacking(tmp_path, capsys):
    # Review catch: `run` is the DEFAULT verb and the one a first-run user types, and it
    # does NOT route through `_load_or_exit` — it calls load_config itself. So the fix that
    # only widened `_load_or_exit` missed the exact scenario the finding is about.
    rc = cli.main(["run", "-c", _malformed_cfg(tmp_path)])

    assert rc == 2
    assert "config error" in capsys.readouterr().err


def test_run_does_not_offer_the_setup_wizard_for_a_malformed_config(tmp_path, monkeypatch):
    # The YAMLError arm must sit with ValueError, NOT with FileNotFoundError: a config that
    # exists but does not parse is a broken config to report, not a missing one to replace.
    # Routing it to the wizard would offer to overwrite a file the operator merely typo'd.
    monkeypatch.setattr(
        cli, "_run_setup_wizard", lambda *a, **k: pytest.fail("wizard offered for a typo")
    )
    assert cli.main(["run", "-c", _malformed_cfg(tmp_path)]) == 2


def test_install_service_still_renders_with_a_malformed_config(tmp_path, capsys):
    # This site documents "install-service must still render without a fully-valid config,
    # so a load failure falls back to a bare `shawl` on PATH rather than erroring" — a
    # promise that was false for the commonest way a config is invalid.
    rc = cli.main(["install-service", "windows", "-c", _malformed_cfg(tmp_path)])

    assert rc == 0
    assert capsys.readouterr().out.strip()  # a unit was actually rendered
