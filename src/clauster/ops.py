"""Operational CLIs: doctor / backup / restore / migrate / install-service (spec §"v0.2").

Kept separate from ``__main__`` so the logic is unit-testable without argparse. None
of these spawn bridges; they inspect config + manage state_dir. The only network use is
doctor's loopback requests to the server that holds the configured port.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import logging
import ntpath
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Final, Literal, TypedDict
from xml.sax.saxutils import escape as _xml_escape

import psutil
import yaml
from pydantic import ValidationError

from . import (
    atomicio,
    bridge_scope,
    claude_cli,
    config_write_mcp,
    deps,
    environments,
    procutil,
    pty_screen,
    stream_keeper,
    task_limits,
    tls_provision,
)
from .config import ClausterConfig, FixedDetailYamlError, _missing_enforced_auth, load_config
from .config_editor import _friendly_validation_message
from .config_write import _yaml_error_where
from .discovery import PROBE_TIMEOUT_SECONDS, Project, dir_state, discover_projects
from .state import CURRENT_SCHEMA, CorruptStateFile, StateStore

_log = logging.getLogger("clauster.ops")

# ----- doctor -----------------------------------------------------------

# Ops-local diagnostic vocabulary; not promoted to models/config (it's doctor-local).
CheckStatus = Literal["ok", "warn", "fail"]

OK: CheckStatus = "ok"
WARN: CheckStatus = "warn"
FAIL: CheckStatus = "fail"


@dataclass
class Check:
    """One doctor diagnostic result: a named check, its status, and a detail line."""

    name: str
    status: CheckStatus
    detail: str


# A comparable version: an optional ``v``, dotted ASCII-digit segments, then semver's optional
# ``-pre.release`` and ``+build`` suffixes. See :func:`_parse_version` for the segment count.
_VERSION_RE = re.compile(
    r"v?(?P<core>[0-9]+(?:\.[0-9]+)*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)

_PreKey = tuple[int, tuple[tuple[int, int, str], ...]]
_ParsedVersion = tuple[tuple[int, ...], _PreKey]


def _parse_version(v: str, *, floor: bool) -> _ParsedVersion | None:
    """Return ``(core ints, pre-release sort key)`` for a version token, or ``None``.

    ``None`` means the token is not version-shaped — a git SHA, ``claustrum-dev``, an empty
    string — and so cannot be compared at all. The pre-release key follows semver precedence:
    a release sorts above any of its pre-releases, numeric identifiers compare as numbers and
    sort below alphanumeric ones, and a shorter identifier list sorts first.

    ``floor`` says which side the token is. A floor is operator-written config, so a single
    segment (``2`` meaning 2.0.0) is accepted. A *reported* version must have at least
    MAJOR.MINOR: an all-digit short SHA like ``1234567`` from ``--version`` is otherwise a
    valid integer that clears any floor (#1304).
    """
    m = _VERSION_RE.fullmatch(v)
    if m is None or (not floor and "." not in m["core"]):
        return None
    core = tuple(int(p) for p in m["core"].split("."))
    if m["pre"] is None:
        return core, (1, ())
    idents = tuple((0, int(i), "") if i.isdigit() else (1, 0, i) for i in m["pre"].split("."))
    return core, (0, idents)


def _parsed_ge(have: _ParsedVersion, want: _ParsedVersion) -> bool:
    """Return whether parsed ``have`` is at or above parsed ``want``.

    Cores compare numerically with a missing part read as 0 (``2.1`` == ``2.1.0``), and a
    pre-release ranks below its release.
    """
    (a_core, a_pre), (b_core, b_pre) = have, want
    n = max(len(a_core), len(b_core))
    a_core += (0,) * (n - len(a_core))
    b_core += (0,) * (n - len(b_core))
    return (a_core, a_pre) >= (b_core, b_pre)


def _version_ge(have: str, want: str) -> bool:
    """Return whether reported version ``have`` is at or above floor ``want`` (2.1.156 >= 2.1.145).

    A token that is not version-shaped on either side answers ``False``: "cannot confirm",
    never a pass (#1304). It used to scavenge the digits out of every segment, so a bare commit
    SHA became one enormous integer that cleared any floor. A caller that must tell "too old"
    from "unparseable" parses with :func:`_parse_version` and compares with :func:`_parsed_ge`.
    """
    a, b = _parse_version(have, floor=False), _parse_version(want, floor=True)
    return a is not None and b is not None and _parsed_ge(a, b)


def run_doctor(
    config_path: str | None = None, *, check_port: bool = True
) -> tuple[list[Check], bool]:
    """Return (checks, ok). ok is False if any check FAILed. Resilient to a broken config.

    ``check_port`` gates the listen-port availability probe. It's a meaningful
    *pre-launch* check for the ``clauster doctor`` CLI (is the port free to bind?),
    but a guaranteed false positive when the **running server** calls this for the
    dashboard preflight panel — the port is in use *by that very server*, so it would
    always warn "already in use (Clauster already running?)". The server passes
    ``check_port=False`` to omit it (the port isn't a bridge prerequisite anyway —
    bridges don't bind it).
    """
    checks: list[Check] = []

    try:
        config: ClausterConfig | None = load_config(config_path)
        checks.append(Check("config", OK, f"loaded {config.source_path}"))
    except FileNotFoundError as exc:
        # Clauster's own message, built from the search order — it names candidate paths
        # and never opens a file, so nothing from the document can be in it.
        checks.append(Check("config", FAIL, f"no config found: {exc}"))
        config = None
    except OSError as exc:
        # A config file that EXISTS but cannot be READ — the common case is a root-owned
        # 0600 file under a service user raising ``PermissionError``. ``load_config`` filters
        # candidates with ``is_file()`` and then opens the found path OUTSIDE its parse ``try``
        # (config.py), so this OSError arrives here raw. Without this arm it propagated out of
        # ``run_doctor`` and ``/api/doctor`` answered 500 on the one panel whose whole job is
        # diagnosing a bad config (#1439). Fail closed with the error class and the path; no
        # file CONTENTS can be present, because the read never completed. ``FileNotFoundError``
        # is a subclass and is handled above, so this catches only the remaining OSErrors.
        #
        # A ``PermissionError`` on the opened file carries its ``filename``; a read error
        # raised INSIDE the ``with`` carries none, and the search order leaves ``config_path``
        # None — so the last fallback is a description of the file, not a bare string a reader
        # could mistake for a real path.
        path = exc.filename or config_path or "the config file found by the search order"
        checks.append(Check("config", FAIL, f"config unreadable: {type(exc).__name__} on {path}"))
        config = None
    except ValidationError as exc:
        # Must precede the ``ValueError`` arm: pydantic's ``ValidationError`` IS a
        # ``ValueError``, so the broad arm below would swallow it.
        #
        # ``str(exc)`` embeds ``input_value=`` — and for a missing-field error that value
        # is the WHOLE parsed config mapping, not just the offending field. `/api/doctor`
        # returns ``Check.detail`` verbatim, so the raw message put `auth.token` in the
        # browser (#1395). The shared renderer keeps field path + reason and drops
        # ``input_value=`` entirely, then masks a value a *validator* quoted back — but only
        # under a secret-shaped field path. A validator that quotes a PATH under an ordinary
        # key (``projects_root does not exist: /srv/x``) is left readable on purpose: that
        # path is the diagnosis, and it is the documented behaviour of this row.
        detail = _friendly_validation_message(exc)
        checks.append(Check("config", FAIL, f"invalid config: {detail}"))
        config = None
    except FixedDetailYamlError as exc:
        # Clauster's own parse verdicts, which carry no position to report. Printing the
        # message is safe *by construction*, not by inspection: `FixedDetailYamlError`
        # takes no constructor arguments, so its text can only ever be the class's own
        # `DETAIL` literal. That is worth more to an operator than the bare class name
        # `_yaml_error_where` would otherwise fall back to.
        checks.append(Check("config", FAIL, f"config is not valid YAML: {exc}"))
        config = None
    except yaml.YAMLError as exc:
        # Both YAML arms sit ABOVE the `ValueError` one. Not needed today — `yaml.YAMLError`
        # is not a `ValueError` — but `FixedDetailYamlError` invites new members, and one
        # declared `class X(FixedDetailYamlError, ValueError)` (a plausible move for CLI
        # back-compat) would otherwise be routed silently to the wrong arm and rendered
        # "invalid config:". Ordering costs nothing and removes the trap.
        #
        # Without a YAML arm at all, `clauster doctor` — the one command whose whole job is
        # diagnosing a broken config — tracebacked on the most common way to break one.
        #
        # Positions only, never ``str(exc)``: PyYAML re-emits the offending source line in
        # its message, so a malformed ``token:`` line handed the token straight to
        # `/api/doctor` (#1395). Same helper and same reasoning as the skills-frontmatter
        # seam (#1369); ``line_offset`` stays 0 because we parse the whole file, so
        # PyYAML's line numbers are already the file's, and ``block_name`` says "file"
        # because `load_config` reads with ``newline=""`` — the character offset a
        # `ReaderError` reports really is an offset into the file, CRLF included.
        where = _yaml_error_where(exc, block_name="file")
        checks.append(Check("config", FAIL, f"config is not valid YAML{where}"))
        config = None
    except ValueError as exc:
        # What is left is a root that is not a mapping, an unreadable ``*_FILE`` env
        # override, or a non-UTF-8 file. The first two are Clauster's own text; the third is
        # Python's ``UnicodeDecodeError``, whose ``str`` names a codec, a byte and an offset.
        # None of them carries file content.
        #
        # That is true *only* because ``load_config`` re-raises PyYAML's constructor escapes
        # as :class:`UnconstructableYamlValueError` — a `!!int "<token>"` tag made
        # ``safe_load`` itself raise a plain ``ValueError`` carrying the scalar, which landed
        # here and which the line-anchored redactor could not reach (the value sits mid-prose
        # after ``base 10:``, with no key to anchor on).
        #
        # Print ``str(exc)`` directly — there is no config value on this arm to redact. Every
        # shape reachable here opens with prose and carries at most a file path or an env-var
        # name, never a value: the two ``load_config`` messages above and ``_read_secret_file``'s
        # own (which raises ``from None`` so the secret file's bytes never enter the message).
        # The one shape that once did carry a value — a ``!!int "<token>"`` scalar landing
        # mid-prose after ``base 10:`` — is now re-raised as `UnconstructableYamlValueError` and
        # caught by the YAML arm above, so it never reaches here.
        #
        # This used to wrap ``str(exc)`` in `redact_secret_lines` as a net (#1472). That helper
        # runs three masks per line: a KEY-anchored ``<secret-ish key>: value`` rule, plus a
        # ``${...}`` mask and a ``scheme://user@host`` mask anywhere in the line. No message on
        # this arm carries a ``key: value`` token, and its only free text is a filesystem path or
        # an env-var name — operator configuration, never a runtime secret, and a local path holds
        # no ``scheme://user@host`` — so none of the three masks protected a secret here. A new
        # message on this path must likewise carry no config value; do not add one and lean on a
        # redactor that cannot reach a value sitting mid-prose.
        checks.append(Check("config", FAIL, f"invalid config: {exc}"))
        config = None

    if config is None:
        return checks, all(c.status != FAIL for c in checks)

    # claude binary + version
    try:
        version = claude_cli.claude_version(config.claude.binary)
        floor = config.claude.min_version
        have_v = _parse_version(version, floor=False)
        floor_v = _parse_version(floor, floor=True)
        if have_v is None or floor_v is None:
            # Unparseable on either side is "cannot confirm", which for this hard floor is a
            # FAIL — never the "< required" line below (it would claim an ordering) and never
            # an OK (a bare SHA used to parse into a huge integer and pass, #1304). Name the
            # side that failed: the fixes differ (reinstall claude vs. edit clauster.yml).
            bad = []
            if have_v is None:
                bad.append(
                    f"`claude --version` reported {version!r}, which is not a dotted numeric "
                    f"version — reinstall claude via the installer"
                )
            if floor_v is None:
                bad.append(
                    f"min_version {floor!r} is not a numeric version — set "
                    f"claude.min_version to a version such as 2.1.145"
                )
            checks.append(Check("claude", FAIL, "cannot compare: " + "; ".join(bad)))
        elif _parsed_ge(have_v, floor_v):
            checks.append(Check("claude", OK, f"{version} (>= {config.claude.min_version})"))
        else:
            checks.append(
                Check(
                    "claude",
                    FAIL,
                    f"{version} < required {config.claude.min_version} — run "
                    f"`claude update` (or reinstall via the installer) "
                    f"to reach >= {config.claude.min_version}",
                )
            )
    except claude_cli.ClaudeNotFound as exc:
        checks.append(Check("claude", FAIL, str(exc)))
    except Exception as exc:  # noqa: BLE001 - surface any probe failure
        checks.append(Check("claude", FAIL, f"version probe failed: {exc}"))

    # claude logged in — a spawned bridge inherits the operator's `claude` login, so a
    # present-but-logged-out CLI starts a bridge that can't authenticate.
    checks.append(_check_claude_login())

    # projects_root (config validation already requires it exists+readable, but surface it)
    # Bounded (TASK-602): a hung mount gives a FAIL row, never a doctor that hangs.
    pr = config.projects_root
    pr_state = dir_state(pr)
    if pr_state is None:
        checks.append(
            Check(
                "projects_root",
                FAIL,
                f"{pr} did not answer within {PROBE_TIMEOUT_SECONDS:.1f}s (a hung mount?)",
            )
        )
    else:
        checks.append(Check("projects_root", OK if pr_state[0] else FAIL, str(pr)))

    # state_dir writable
    checks.append(_check_state_dir_writable(config.state_dir))

    # git (needed for create --git-init and clone)
    if shutil.which("git"):
        checks.append(Check("git", OK, shutil.which("git") or "git"))
    else:
        checks.append(
            Check("git", WARN, "git not on PATH — create --git-init / clone unavailable")
        )

    # auth sanity
    checks.append(_check_auth(config))

    # workspace trust — per-repo since Claude Code 2.1.232 (#1224): a parent grant no
    # longer covers nested git repos, so report how many discovered projects are trusted
    # rather than the now-misleading projects_root state.
    # A projects_root that does not answer raises TimeoutError (an OSError) here, after
    # at most one bound, or at once when the row above already found it hung (TASK-602).
    try:
        projects: list[Project] | None = discover_projects(pr, claude_cli_json())
    except OSError as exc:
        projects = None
        checks.append(Check("workspace-trust", WARN, f"projects not scanned: {exc}"))
    else:
        trusted_n = sum(1 for p in projects if p.trust_state.value == "trusted")
        total = len(projects)
        checks.append(
            Check(
                "workspace-trust",
                OK if trusted_n == total else WARN,
                f"{trusted_n}/{total} discovered projects trusted"
                if total
                else "no projects discovered",
            )
        )

    # long-lived processes still carrying an old binary's PyInstaller env (#1708). Without
    # the project list the standard bridges cannot be found, so the row says so instead of
    # an OK that did not look at them.
    if projects is None:
        checks.append(Check("bundle-env", WARN, "not checked: the projects were not scanned"))
    else:
        checks.append(_check_bundle_env(config, projects))

    # port (warn-only; see the ``check_port`` paragraph in the docstring)
    if check_port:
        port = _check_port(config.host, config.port)
        # #1663: something holds the port, so ask it for its own health verdict. A CLI
        # run cannot see inside the running server (a frozen binary's unpacked files,
        # for one), but the server reports that through /healthz.
        cert_file = _server_cert_file(config)
        server = None
        if port.status == WARN:
            server = _check_running_server(config.port, cert_file=cert_file)
        if (
            server is not None
            and server.status == OK
            and (cert_file is not None or _listener_owner_refusal(config.port) is None)
        ):
            # TASK-507: a port held by this deployment's own healthy server is the
            # expected state, not a warning. The proof is the pinned certificate, or
            # without TLS a listener this same user owns. Any other holder keeps the WARN.
            port = Check("port", OK, f"{config.port} in use by the running Clauster server")
        checks.append(port)
        if server is not None:
            checks.append(server)

    # source-checkout freshness (only for editable/from-source installs)
    fresh = _check_repo_freshness()
    if fresh is not None:
        checks.append(fresh)

    # systemd cgroup-reap guard (only when an installed Clauster unit is loaded)
    killmode = _check_systemd_killmode()
    if killmode is not None:
        checks.append(killmode)

    # the service task limit, its use, and forks it refused (only for a loaded unit)
    service_tasks = _check_service_tasks(state_dir=config.state_dir)
    if service_tasks is not None:
        checks.append(service_tasks)

    # per-bridge task limit (only when configured)
    task_limit = _check_bridge_task_limit(config)
    if task_limit is not None:
        checks.append(task_limit)

    # nvm toolchain reachability (only when an nvm install is present)
    node_tc = _check_node_toolchain(config)
    if node_tc is not None:
        checks.append(node_tc)

    # optional-extras presence (#904): OK when importable, WARN when missing. Never FAIL —
    # extras are optional and a FAIL would flip doctor's exit code for a dormant feature.
    # Put any side-installed extras on sys.path first (frozen-only, idempotent with `_run`) so the
    # probes reflect what the server will actually import — otherwise doctor reports a side-load as
    # "unavailable" even though the frozen binary loads it on the next start. Cover BOTH documented
    # side-load paths: the managed <state_dir>/deps dir (#933) and pyte's CLAUSTER_PYTE_PATH env
    # var (#702), so `find_spec("pyte")` sees the env-var copy too instead of a false WARN (#1193).
    deps.add_deps_dir_to_sys_path(config.state_dir)
    pty_screen._maybe_add_external_pyte_path()
    checks.extend(_check_extras(config))
    hosted = _check_hosted_transport(config)
    if hosted is not None:
        checks.append(hosted)
    deprecation = config.claustrum_deprecation
    if deprecation is not None:  # TASK-611.5: WARN, so a working claustrum setup still passes
        checks.append(Check("claustrum-deprecated", WARN, deprecation))
    checks.extend(_check_binary_deps(config))

    return checks, all(c.status != FAIL for c in checks)


#: Optional extras whose warning is only relevant when their feature is actually going to run —
#: skip the doctor/preflight line otherwise, so the operator isn't nagged about a dep they don't
#: need (#1016; mirrors _BINARY_DEP_GATES for binaries). Only ``apprise`` is here: runtime imports
#: it ONLY when notifications are enabled AND a url is configured (``notify.py`` — no url means
#: nothing is ever sent, so nothing to install for). ``pyte``/``pywinpty`` are deliberately NOT
#: gated: pyte also reassembles the bridge connect-URL (``pty_keeper``) and pywinpty IS the Windows
#: ConPTY interactive backend, so both matter beyond the opt-in live view and a missing one is
#: worth surfacing regardless of ``claude.pty_screen_enabled``.
_EXTRA_DEP_GATES: dict[str, Callable[[ClausterConfig], bool]] = {
    "apprise": lambda config: config.notifications.enabled and bool(config.notifications.urls),
}


def _check_extras(config: ClausterConfig) -> list[Check]:
    """Report each optional extra's presence (#904): OK if importable, else WARN.

    Extras are optional capabilities the default install / signed binary may not
    bundle (``pyte``/``pywinpty`` for the live terminal + Windows ConPTY keeper,
    ``apprise`` for notifications). Detection is a side-effect-free
    :func:`clauster.deps.probe` (never imports the module). Off-platform entries
    (a win32-only extra on a POSIX host) are skipped — the capability can't run
    there, so its absence isn't worth reporting. An extra whose feature won't run is
    skipped too via ``_EXTRA_DEP_GATES`` (#1016) — today just ``apprise`` when
    notifications aren't enabled-with-a-url — so the panel isn't cluttered with a nag
    for a dep that would never be imported. WARN, never FAIL: a missing extra only
    leaves its feature dormant,
    and a FAIL would wrongly flip doctor's exit code. The detail names the capability
    and the environment-correct install hint.
    """
    checks: list[Check] = []
    for entry in deps.EXTRAS:
        if not deps.applies(entry):
            continue
        gate = _EXTRA_DEP_GATES.get(entry.key)
        if gate is not None and not gate(config):
            continue
        if deps.probe(entry):
            checks.append(Check(f"extra:{entry.key}", OK, f"{entry.capability_label} available"))
        else:
            checks.append(
                Check(
                    f"extra:{entry.key}",
                    WARN,
                    f"{entry.capability_label} unavailable — {deps.install_hint(entry)}",
                )
            )
    return checks


def _check_hosted_transport(config: ClausterConfig) -> Check | None:
    """Report the transport that runs hosted sessions, or ``None`` when the channel is off.

    TASK-611.4. With the stream keeper selected the row says that claustrum is not needed,
    and the claustrum binary row is skipped (its gate is :attr:`ClausterConfig.uses_claustrum`).
    The stream keeper needs POSIX: on Windows the row is a FAIL, because every hosted spawn
    is refused there and nothing falls back to claustrum. With claustrum selected the row
    only names it, and the ``binary:claustrum`` row reports the binary itself. The channel is
    off unless ``hosted.enabled`` (or, unset, ``claustrum.enabled``) turns it on (TASK-611.5).
    """
    if not config.hosted_enabled:
        return None
    if config.hosted_transport == "stream-keeper":
        if not stream_keeper.is_supported():
            return Check(
                "hosted-transport",
                FAIL,
                "hosted.transport is stream-keeper, which needs Linux or macOS; hosted "
                "sessions are refused on this host. Remove hosted.transport here to use "
                "the Windows default (claustrum).",
            )
        # claustrum.enabled still decides while hosted.enabled is unset (TASK-611.5).
        if not config.claustrum.enabled:
            ignored = ""
        elif config.hosted.enabled is None:
            ignored = (
                " (claustrum.enabled turns them on, and the rest of the claustrum section is "
                "ignored. Use hosted.enabled instead.)"
            )
        else:
            ignored = " (the claustrum section is ignored)"
        return Check(
            "hosted-transport",
            OK,
            f"stream keeper: hosted sessions run without claustrum{ignored}",
        )
    default = " (the Windows default)" if config.hosted.transport is None else ""
    return Check("hosted-transport", OK, f"claustrum daemon{default} (see binary:claustrum)")


#: Managed binaries only relevant when a capability is switched on — skip their doctor line
#: unless the gate is true, so an operator not using that feature isn't nagged to install it.
#: (Shawl has no gate: it's needed for the Windows service install, which is always a valid path.)
_BINARY_DEP_GATES: dict[str, Callable[[ClausterConfig], bool]] = {
    # Not with the stream keeper selected: claustrum is then not used (TASK-611.4).
    "claustrum": lambda config: config.uses_claustrum,
}

#: Binary deps whose resolution honors an operator-configured path, mapped to
#: ``config -> (configured_value, default_value)``. Deps absent here have no configurable
#: path and fall back to the managed dir / bare-key ``PATH`` lookup (#1013).
_BINARY_DEP_CONFIGURED: dict[str, Callable[[ClausterConfig], tuple[str, str]]] = {
    "claustrum": lambda config: (
        config.claustrum.binary,
        type(config.claustrum).model_fields["binary"].default,
    ),
}


def resolve_configured_binary(key: str, config: ClausterConfig) -> str | None:
    """Resolve the path binary dep ``key`` will actually be spawned from, or ``None`` (#1013).

    Honors an operator-configured path (e.g. ``claustrum.binary``, the documented
    minimal-PATH workaround) via the shared :func:`deps.resolve_effective_binary`
    precedence, so ``doctor``, the session-start preflight, and ``deps list`` all agree
    with the daemon instead of disagreeing by construction. A dep with no configurable
    path falls back to the managed ``<state_dir>/deps/bin`` install, then a bare-key
    ``PATH`` lookup. Read-only.
    """
    wiring = _BINARY_DEP_CONFIGURED.get(key)
    if wiring is not None:
        configured, default = wiring(config)
        return deps.resolve_effective_binary(key, configured, default, config.state_dir)
    managed = deps.installed_binary_path(key, config.state_dir)
    if managed is not None:
        return str(managed)
    return shutil.which(key)


# Every Go binary carries a self-describing build-info blob the linker writes: a 32-byte
# header (a 14-byte magic, the pointer size, a flags byte, then padding) followed — since Go
# 1.18, signalled by flag bit 0x2 — by two varint-length-prefixed strings, the toolchain
# version and the module table. The table is wrapped in a 16-byte sentinel on each side and
# holds tab-separated ``path`` / ``mod`` / ``dep`` / ``build`` lines. We locate the blob by
# scanning for the magic rather than walking ELF/Mach-O/PE section tables, which keeps the
# reader short and format-agnostic (#1087). The pre-1.18 pointer-addressed layout needs the
# section tables to translate addresses and is deliberately not supported: it reads as "no
# answer", never as a wrong answer.
_GO_BUILDINFO_MAGIC = b"\xff Go buildinf:"
_GO_BUILDINFO_FLAGS_OFFSET = 15
_GO_BUILDINFO_INLINE_STRINGS = 0x2
_GO_BUILDINFO_STRINGS_OFFSET = 32
_GO_BUILDINFO_MOD_SENTINEL = 16
_GO_BUILDINFO_SCAN_CHUNK = 1 << 20
_GO_BUILDINFO_MAX_BLOB = 1 << 20


def _read_uvarint(blob: bytes, pos: int) -> tuple[int, int]:
    """Decode the Go varint at ``pos``; return ``(value, next position)``.

    Raises ``IndexError`` past the end of ``blob`` and ``ValueError`` on a varint too long to
    be a real length — both signal a malformed blob and are the caller's to turn into "no
    answer" rather than a crash.
    """
    value = shift = 0
    while True:
        byte = blob[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift >= 64:
            raise ValueError("buildinfo varint too long")


def _read_go_string(blob: bytes, pos: int) -> tuple[bytes, int]:
    """Read one varint-length-prefixed buildinfo string; return ``(bytes, next position)``."""
    length, pos = _read_uvarint(blob, pos)
    end = pos + length
    if end > len(blob):
        raise ValueError("buildinfo string truncated")
    return blob[pos:end], end


def _find_go_buildinfo(fh: BinaryIO) -> bytes | None:
    """Return the buildinfo blob from an open binary, or ``None`` if the magic isn't present.

    Scans in bounded chunks (carrying a magic-sized overlap so a straddling match is still
    found) so a large executable never has to be held in memory, then re-reads a capped window
    starting at the magic — enough for the toolchain string and the whole module table.
    """
    overlap = len(_GO_BUILDINFO_MAGIC) - 1
    carry = b""
    chunk_start = 0
    while True:
        chunk = fh.read(_GO_BUILDINFO_SCAN_CHUNK)
        if not chunk:
            return None
        window = carry + chunk
        found = window.find(_GO_BUILDINFO_MAGIC)
        if found >= 0:
            fh.seek(chunk_start - len(carry) + found)
            return fh.read(_GO_BUILDINFO_MAX_BLOB)
        chunk_start += len(chunk)
        carry = window[-overlap:]


def _go_main_module(binary: str) -> tuple[str, str] | None:
    """Return ``(module path, version)`` from ``binary``'s embedded Go buildinfo, else ``None``.

    ``None`` for anything we cannot read *definitively*: a non-Go or unreadable file, a
    non-regular file (a device or FIFO an operator-configured path could point at — we must
    not block doctor on a read that never returns), the pre-1.18 pointer-addressed layout, or
    a blob whose framing doesn't hold up. Degrading to "unknown" is the whole contract here:
    doctor's caller already has a visible advisory for the unknown case.
    """
    path = Path(binary)
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            blob = _find_go_buildinfo(fh)
        if blob is None or len(blob) <= _GO_BUILDINFO_STRINGS_OFFSET:
            return None
        flags = blob[_GO_BUILDINFO_FLAGS_OFFSET]
        if flags & _GO_BUILDINFO_INLINE_STRINGS != _GO_BUILDINFO_INLINE_STRINGS:
            return None
        _toolchain, pos = _read_go_string(blob, _GO_BUILDINFO_STRINGS_OFFSET)
        table, _pos = _read_go_string(blob, pos)
        # Go's own validity test for "the module table is present": long enough to hold both
        # sentinels plus content, and a newline immediately before the closing sentinel.
        sentinels = 2 * _GO_BUILDINFO_MOD_SENTINEL
        if len(table) < sentinels + 1 or table[-_GO_BUILDINFO_MOD_SENTINEL - 1] != 0x0A:
            return None
        body = table[_GO_BUILDINFO_MOD_SENTINEL:-_GO_BUILDINFO_MOD_SENTINEL].decode()
    except (OSError, ValueError, IndexError):
        return None
    for line in body.splitlines():
        fields = line.split("\t")
        if fields[0] == "mod" and len(fields) >= 3:
            return fields[1], fields[2]
    return None


def _claustrum_embedded_version(binary: str) -> str | None:
    """Return claustrum's module version from its Go buildinfo, or ``None`` (#1087).

    ``go install github.com/schubydoo/claustrum@latest`` skips the release ldflags, so the
    binary keeps its ``claustrum-dev`` sentinel and ``--version`` structurally cannot report
    which release it is — but Go embeds the module version regardless. Read that instead of
    shrugging.

    Two guards keep a fallback from turning into a confident wrong answer: the main module's
    last path segment must be ``claustrum`` (so a mis-configured ``claustrum.binary`` pointing
    at some other Go program reports unknown, not that program's version), and the version must
    be a plain **release** ``vX.Y.Z`` — nothing else. A source build records ``(devel)``, and a
    commit build records a *pseudo-version* (``v1.9.0-0.<timestamp>-<hash>`` denotes a commit
    **before** the v1.9.0 release). Neither names a release, so neither is an answer; both fall
    back to the honest advisory.
    """
    main = _go_main_module(binary)
    if main is None:
        return None
    module, version = main
    if module.rsplit("/", 1)[-1] != "claustrum":
        return None
    parts = version[1:].split(".") if version.startswith("v") else []
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return version


def _claustrum_version(binary: str) -> str:
    """Return the version token from ``<binary> --version`` (e.g. ``v1.7.1`` / ``claustrum-dev``).

    Output is ``claustrum <version> (built <date>)``; an unstamped local build reports
    ``claustrum claustrum-dev (built unknown)``, so a non-semver value is tolerated. A bare
    ``<version> …`` form is handled too. Raised subprocess/OS errors are the caller's to turn
    into an advisory WARN (doctor must not crash on a daemon that mis-speaks ``--version``).
    """
    proc = subprocess.run(
        [binary, "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        env=procutil.child_env(),
        check=True,
    )
    parts = proc.stdout.strip().split()
    if not parts:
        return ""
    # "claustrum <version> (built <date>)" -> the version is the second token; tolerate a
    # bare "<version> ..." (no leading program name) too.
    return parts[1] if parts[0] == "claustrum" and len(parts) >= 2 else parts[0]


def _check_claustrum_version(resolved: str) -> Check:
    """Advisory version check for a resolved claustrum binary (#1013 Bug 3-4).

    Reports the detected version and WARNs — never FAILs — when it can't be confirmed at or
    above the pinned floor. A ``--version`` probe that errors is itself a WARN, not a doctor
    failure. This is deliberately advisory: an older or unstamped daemon may work fine, and a
    hard floor would flag the common ``go install …@latest`` / local dev build.

    When ``--version`` can't confirm the floor — the unstamped ``claustrum-dev`` sentinel every
    ``go install`` build carries, an unparseable token such as a bare commit SHA (#1304), or a
    probe that failed — the embedded Go module version is consulted (#1087). That turns
    "unstamped/dev **or** older build" from one indistinguishable shrug into a definite
    statement of which release is installed. If it too yields nothing, the original advisory
    stands.
    """
    floor = deps.claustrum_pinned_version()
    version, probe_error = "", ""
    try:
        version = _claustrum_version(resolved)
    except (OSError, subprocess.SubprocessError) as exc:
        probe_error = str(exc)
    if version and _version_ge(version, floor):
        return Check("binary:claustrum", OK, f"claustrum {version} available (>= {floor})")
    embedded = _claustrum_embedded_version(resolved)
    if embedded is not None:
        stamp = version or "nothing"
        if _version_ge(embedded, floor):
            return Check(
                "binary:claustrum",
                OK,
                f"claustrum {embedded} available (>= {floor}) — module version read from Go "
                f"buildinfo (`--version` reports {stamp})",
            )
        return Check(
            "binary:claustrum",
            WARN,
            f"claustrum {embedded} < required {floor} (module version read from Go buildinfo; "
            f"`--version` reports {stamp}) — install the signed release binary from "
            f"github.com/schubydoo/claustrum/releases, or "
            f"`go install github.com/schubydoo/claustrum@latest`",
        )
    if probe_error:
        return Check(
            "binary:claustrum", WARN, f"claustrum available but `--version` failed: {probe_error}"
        )
    return Check(
        "binary:claustrum",
        WARN,
        f"claustrum {version or 'unknown'} available — could not confirm >= {floor} "
        f"(unstamped/dev or older build; Direct Sessions may be incompatible)",
    )


def _managed_shadow_check(
    key: str, label: str, config: ClausterConfig, resolved: str
) -> Check | None:
    """WARN when a managed ``deps/bin`` install is shadowed by a different resolved binary (#1013).

    If ``key`` was installed via ``clauster deps install`` but a PATH/configured binary wins
    resolution, the managed copy never runs — surface that (Bug 5) rather than silently running
    an unexpected version. ``None`` when there's no managed install or it IS the resolved one.

    Compares file *identity* (``Path.samefile`` — inode/device), not path spelling, so a symlink
    or an alternate spelling of the same executable doesn't raise a false shadow warning. If a
    path can't be stat'd (a racing removal), we can't confirm a shadow, so we stay silent rather
    than nag about a possibly-valid install.
    """
    managed = deps.installed_binary_path(key, config.state_dir)
    if managed is None:
        return None
    try:
        if managed.samefile(resolved):
            return None
    except OSError:
        return None
    return Check(
        f"binary:{key}:shadow",
        WARN,
        f"managed {label} at {managed} is shadowed by {resolved} — remove one so the "
        f"expected version runs",
    )


def _check_binary_deps(config: ClausterConfig) -> list[Check]:
    """Report each managed binary dependency (#904 slice 2b): OK if present, else WARN.

    Shawl (the Windows service wrapper ``install-service`` uses) and claustrum (the Direct
    Session daemon). Off-platform/arch entries are skipped via :func:`deps.applies`, and a
    gated binary (claustrum, only when ``config.uses_claustrum``) is skipped when its feature is
    off so a non-user isn't nagged. "Present" is resolved by :func:`resolve_configured_binary`
    — the same precedence the daemon spawns with, so a configured ``claustrum.binary`` (the
    documented minimal-PATH workaround) counts as present instead of a false "unavailable"
    (#1013) — covering the managed ``<state_dir>/deps/bin`` dir, ``PATH``, and an operator
    override. For claustrum the check also reports the detected version against an advisory
    floor (Bug 3-4), and any managed-vs-resolved shadowing is surfaced (Bug 5). WARN, never FAIL
    — a missing/old binary only leaves a dormant feature and must not flip doctor's exit code.
    """
    checks: list[Check] = []
    for dep in deps.BINARY_DEPS:
        if not deps.applies(dep):
            continue
        gate = _BINARY_DEP_GATES.get(dep.key)
        if gate is not None and not gate(config):
            continue
        resolved = resolve_configured_binary(dep.key, config)
        if resolved is None:
            checks.append(
                Check(
                    f"binary:{dep.key}",
                    WARN,
                    f"{dep.label} unavailable — clauster deps install {dep.key}",
                )
            )
            continue
        if dep.key == "claustrum":
            checks.append(_check_claustrum_version(resolved))
        else:
            checks.append(Check(f"binary:{dep.key}", OK, f"{dep.label} available"))
        shadow = _managed_shadow_check(dep.key, dep.label, config, resolved)
        if shadow is not None:
            checks.append(shadow)
    return checks


def project_preflight_checks(project: Project, claude_json: Path | None = None) -> list[Check]:
    """Per-project spawn-readiness checks (trust + git + MCP approvals), doctor-shaped.

    Complements the system-wide ``run_doctor`` panel with preconditions specific to
    *one* project's bridge launch: workspace **trust** (a standard spawn raises
    ``NotTrusted`` without it), whether the directory is a **git repo** (required
    for the ``worktree`` spawn mode), and — when ``claude_json`` is given — whether
    the project's committed ``.mcp.json`` has servers still awaiting **approval**
    (#837: an interactive/pty launch blocks invisibly at ``claude``'s "N new MCP
    servers found — enable?" startup gate, which the read-only live-terminal view
    cannot answer). All three are advisory (``WARN``, never ``FAIL``) — each is
    resolvable from the UI (trust-on-start; pick a non-worktree mode; the
    Server-approvals panel) — so the panel informs without blocking. Pure/read-only:
    derives from the already-discovered ``Project`` plus one MCP-approval lookup (no
    extra subprocess); ``claude_json`` is optional so existing callers/tests that
    only care about trust+git keep working unchanged.
    """
    trusted = project.trust_state.value == "trusted"
    checks = [
        Check(
            "trust",
            OK if trusted else WARN,
            "workspace trusted"
            if trusted
            else f"directory is {project.trust_state.value} — Trust before starting "
            "(or use trust-on-start)",
        ),
        Check(
            "git",
            OK if project.is_git_repo else WARN,
            "git repository"
            if project.is_git_repo
            else "not a git repository — the worktree spawn mode is unavailable",
        ),
    ]
    if claude_json is not None:
        unapproved = config_write_mcp.unapproved_mcp_servers(claude_json, project.path)
        if unapproved:
            plural = "s" if len(unapproved) != 1 else ""
            checks.append(
                Check(
                    "mcp-approval",
                    WARN,
                    f"{len(unapproved)} MCP server{plural} need approval "
                    f"({', '.join(sorted(unapproved))}) — resolve in Server approvals "
                    "before launching an interactive session, or it will hang at "
                    "claude's approval prompt",
                )
            )
    return checks


def _check_repo_freshness(repo: Path | None = None) -> Check | None:
    """Report whether a from-source checkout is behind its upstream.

    If Clauster runs from a git checkout (editable / from-source install), this tells
    the operator whether to ``git pull`` + restart. Returns None for non-git installs
    (PyPI/Docker) — there's nothing to upgrade in place. Read-only and offline: it
    compares against the last-fetched upstream ref, never the network, so doctor stays
    fast and works without connectivity.
    """
    repo = repo or Path(__file__).resolve().parents[2]  # src/clauster/ops.py -> repo root
    if not (repo / ".git").exists():
        return None  # installed package, not a source checkout
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--left-right", "--count", "@{upstream}...HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            env=procutil.child_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("version", WARN, f"source checkout; git freshness check failed: {exc}")
    if out.returncode != 0:
        # No upstream tracking (detached HEAD, local-only branch) — not an error.
        return Check("version", OK, "source checkout (no upstream tracking configured)")
    try:
        behind, ahead = (int(n) for n in out.stdout.split())
    except ValueError:
        return Check("version", OK, "source checkout")
    if behind:
        plural = "s" if behind != 1 else ""
        return Check(
            "version",
            WARN,
            f"{behind} commit{plural} behind upstream (as of last fetch) — "
            "git pull && restart to upgrade",
        )
    suffix = f" (+{ahead} local)" if ahead else ""
    return Check("version", OK, f"up to date with upstream{suffix}")


def _check_systemd_killmode(unit: str = "clauster.service") -> Check | None:
    """Warn when an installed systemd unit would reap live pty bridges on restart.

    A pty (true-resume) bridge is a detached child living in Clauster's service
    cgroup. With systemd's default ``KillMode=control-group``, a ``systemctl
    restart``/``stop`` kills the whole cgroup — taking live bridges down with the
    service, even though Clauster's own shutdown leaves them running and
    :meth:`SessionRunner.rediscover` would otherwise reattach them on startup.
    ``KillMode=process`` signals only the main process, so the bridges survive.

    Asks systemd directly (``systemctl show``) so the answer reflects the loaded
    unit, not a guessed file path. Returns None when there's nothing to advise on:
    no ``systemctl`` (non-systemd host — macOS/Windows/Docker) or no loaded Clauster
    unit under the conventional ``clauster.service`` name.
    """
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return None  # not a systemd host — nothing to advise
    try:
        out = subprocess.run(
            [systemctl, "show", unit, "--property=LoadState,KillMode"],
            capture_output=True,
            text=True,
            timeout=5,
            env=procutil.child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None  # systemctl present but unusable (no manager, container) — stay quiet
    if out.returncode != 0:
        return None
    props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded":
        return None  # no installed Clauster unit to advise on
    kill_mode = props.get("KillMode", "control-group")
    if kill_mode in ("process", "none"):
        return Check("systemd", OK, f"{unit}: KillMode={kill_mode} (bridges survive a restart)")
    return Check(
        "systemd",
        WARN,
        f"{unit}: KillMode={kill_mode} reaps live pty bridges on a restart. To fix, install a "
        "KillMode=process unit and reload: `sudo clauster install-service systemd --write` then "
        f"`sudo systemctl daemon-reload && sudo systemctl restart {unit}` — that one restart "
        "still reaps the current pty bridges, but later restarts won't.",
    )


def _refusals_since_baseline(state_dir: Path, cgroup: Path, total: int) -> tuple[int, str | None]:
    """Return the refusals after the stored baseline of ``cgroup``, and the baseline time.

    Clauster stores the baseline at a clean stop (see :func:`task_limits.finish_baselines`).

    Without a usable baseline, or with a counter below it, every refusal counts as new and the
    time is ``None``. A failure to read the baseline thus shows a warning, never hides one.
    """
    base = task_limits.baseline_for(state_dir, cgroup)
    if base is None or total < base.count:
        return total, None
    return total - base.count, base.taken_at.strftime("%Y-%m-%d %H:%M %Z").strip()


def _check_service_tasks(unit: str = "clauster.service", *, state_dir: Path) -> Check | None:
    """Report the service task limit, its current use, and the forks that it refused.

    A WARN and never a FAIL, because a refused fork can be long past. The kernel keeps the
    count until the cgroup is recreated, usually at a reboot. Only refusals after the baseline
    that Clauster stored at its last clean stop warn; the text still gives the total and the
    time of the baseline. Returns None when there is no loaded unit to report on.
    """
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return None
    try:
        out = subprocess.run(
            [systemctl, "show", unit, "--property=LoadState,ControlGroup,TasksCurrent,TasksMax"],
            capture_output=True,
            text=True,
            timeout=5,
            env=procutil.child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded":
        return None
    current = props.get("TasksCurrent", "")
    used = current if current.isdigit() and int(current) < 2**63 else "unknown"
    limit = props.get("TasksMax", "")
    cap = limit if limit.isdigit() and int(limit) < 2**63 else "no limit"
    usage = f"{unit}: {used} tasks, limit {cap}"
    cgroup = task_limits.cgroup_path(props.get("ControlGroup", ""))
    refused = task_limits.refused_forks(cgroup) if cgroup is not None else None
    if refused and cgroup is not None:
        new, since = _refusals_since_baseline(state_dir, cgroup, refused)
        if since is None:
            return Check(
                "service tasks",
                WARN,
                f"{usage}; the limit refused {refused} process or thread starts. The count "
                "stays until the cgroup is recreated, usually at a reboot, so it can be old.",
            )
        return Check(
            "service tasks",
            WARN if new else OK,
            f"{usage}; the limit refused {new} process or thread starts after the baseline "
            f"of {since}, {refused} in total",
        )
    if refused == 0:
        return Check("service tasks", OK, f"{usage}; no refused process or thread starts")
    return Check("service tasks", OK, usage)


def _check_bridge_task_limit(config: ClausterConfig) -> Check | None:
    """Report whether a configured per-bridge task limit can take effect on this host.

    A WARN and never a FAIL: bridges still start, but without the containment the operator
    asked for, and the check says so. Returns None when no limit is configured.
    """
    limit = config.instance_defaults.bridge_task_limit
    if limit is None:
        return None
    try:
        problem = bridge_scope.binary_problem(claude_cli.resolve_binary(config.claude.binary))
    except claude_cli.ClaudeNotFound:
        problem = None  # the `claude` check reports this; no bridge can start at all
    if problem is not None:
        return Check(
            "bridge task limit",
            WARN,
            f"bridge_task_limit is {limit}, but bridges start with NO limit: {problem}",
        )
    support = bridge_scope.probe_scope_support()
    if support.available:
        refused = task_limits.bridge_slice_refused()
        if refused:
            new, since = _refusals_since_baseline(
                config.state_dir, task_limits.bridge_slice(), refused
            )
            scoped = f"new bridges start in scopes, limit {limit} tasks; bridge scopes refused"
            if since is None:
                return Check(
                    "bridge task limit",
                    WARN,
                    f"{scoped} {refused} process or thread starts since "
                    f"{bridge_scope.BRIDGE_SLICE} started",
                )
            return Check(
                "bridge task limit",
                WARN if new else OK,
                f"{scoped} {new} process or thread starts after the baseline of {since}, "
                f"{refused} since {bridge_scope.BRIDGE_SLICE} started",
            )
        return Check("bridge task limit", OK, f"new bridges start in scopes, limit {limit} tasks")
    return Check(
        "bridge task limit",
        WARN,
        f"bridge_task_limit is {limit}, but bridges start with NO limit: {support.detail}",
    )


def claude_cli_json() -> Path:
    """Return the path to the user's ``~/.claude.json``."""
    return Path("~/.claude.json").expanduser()


def _check_state_dir_writable(state_dir: Path) -> Check:
    """Check that the state dir — or its nearest existing ancestor — is writable."""
    # Read-only diagnostic: NEVER create the tree (that would mask a misconfigured
    # path). Probe an existing dir; otherwise check the nearest existing ancestor.
    sd = state_dir.expanduser()
    if sd.exists():
        try:
            probe = sd / ".doctor-write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return Check("state_dir", OK, f"{sd} (writable)")
        except OSError as exc:
            return Check("state_dir", FAIL, f"{sd} not writable: {exc}")
    ancestor = sd
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if os.access(ancestor, os.W_OK):
        return Check("state_dir", OK, f"{sd} (absent; creatable under {ancestor})")
    return Check("state_dir", FAIL, f"{sd} can't be created: {ancestor} not writable")


def _check_claude_login(creds_path: Path | None = None) -> Check:
    """Check that the ``claude`` CLI actually has usable credentials.

    A spawned bridge inherits the operator's ``claude`` login; without it the bridge
    starts but can't authenticate (the dogfood "bridge runs but is dead" failure mode).
    The other checks confirm the binary is present and new enough — this confirms it's
    logged in. WARN, never FAIL: an ``ANTHROPIC_API_KEY`` in the environment is a valid
    alternative, and a missing/expired token is recoverable with ``claude`` (not a broken
    install). Reads only the credentials file's presence + token field — never the token.
    """
    creds = (creds_path or environments.CREDENTIALS_PATH).expanduser()
    has_token = False
    state = "missing"  # missing | present | bad_json
    bad_json = ""
    try:
        data = json.loads(creds.read_text(encoding="utf-8"))
        # Valid JSON that isn't an object (null, a number, a list) must not crash doctor.
        oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
        oauth = oauth if isinstance(oauth, dict) else {}
        has_token = bool(oauth.get("accessToken"))
        state = "present"
    except (FileNotFoundError, OSError):
        state = "missing"  # no credentials file yet
    except (ValueError, RecursionError) as exc:
        # A non-UTF-8 creds file (UnicodeDecodeError, a ValueError) is as unusable
        # as invalid JSON — report it the same way instead of crashing doctor. So are
        # a >4300-digit int literal (a bare ValueError) and deeply-nested JSON
        # (RecursionError, which is not a ValueError).
        state, bad_json = "bad_json", str(exc)

    if has_token:
        return Check("claude-login", OK, "logged in (claude credentials present)")
    if os.environ.get("ANTHROPIC_API_KEY"):
        return Check("claude-login", OK, "ANTHROPIC_API_KEY set in environment")
    if state == "bad_json":
        return Check("claude-login", WARN, f"{creds} is not valid JSON: {bad_json}")
    if state == "present":
        return Check(
            "claude-login", WARN, f"logged out (no access token in {creds}) — re-run `claude`"
        )
    return Check(
        "claude-login",
        WARN,
        f"not logged in ({creds} missing) — run `claude` to authenticate; "
        "bridges inherit the operator's login",
    )


def _check_auth(config: ClausterConfig) -> Check:
    """Check the auth block for the inconsistencies the config validator would reject."""
    a = config.auth
    if a.password_required and not a.password_hash:
        return Check("auth", FAIL, "password_required but no password_hash set")
    # Same "is auth actually enforced?" rule the config validator uses, so doctor never
    # calls a config consistent that the validator would refuse to start.
    if _missing_enforced_auth(config.host, a):
        if a.allow_unauthenticated_network:
            return Check("auth", WARN, "bound non-loopback with auth explicitly disabled")
        return Check("auth", FAIL, f"non-loopback host {config.host} without enforced auth")
    return Check("auth", OK, "configuration consistent")


def _check_node_toolchain(config: ClausterConfig) -> Check | None:
    """Flag when an nvm toolchain won't reach spawned bridges.

    Returns ``None`` (no panel row) when nvm isn't installed — not every deployment
    uses it, so a non-nvm host stays quiet. When nvm *is* present: ``WARN`` if
    ``claude.node_from_nvm`` is off, since `node`/`npx` and nvm-global CLIs (e.g.
    ``agent-browser``) then reach only `bash -c` spawns that source ``BASH_ENV``,
    not the dash/``execvp``/MCP/subagent spawns that bypass it; ``WARN`` if it is on
    but nvm's ``default`` alias doesn't resolve (nothing to append onto ``PATH``);
    else ``OK`` with the resolved bin dir. POSIX-only — nvm is a bash function.
    """
    if sys.platform == "win32":
        return None
    nvm_dir = Path(os.environ.get("NVM_DIR") or "~/.nvm").expanduser()
    if not (nvm_dir / "nvm.sh").is_file():
        return None
    if not config.claude.node_from_nvm:
        return Check(
            "node-toolchain",
            WARN,
            "nvm is installed but claude.node_from_nvm is off — node/npx and nvm-global "
            "CLIs (e.g. agent-browser) may be missing from bridge spawns that bypass "
            "BASH_ENV; set claude.node_from_nvm: true",
        )
    bin_dir = procutil.cached_nvm_default_node_bin_dir()
    if bin_dir is None:
        return Check(
            "node-toolchain",
            WARN,
            "claude.node_from_nvm is on but nvm's `default` node did not resolve — "
            "set it with `nvm alias default <version>`",
        )
    return Check("node-toolchain", OK, f"nvm default node on bridge PATH ({bin_dir})")


_BUNDLE_ENV_HINT = "restart it to drop the old binary's environment"


#: ``_proc_environ`` results that are not an environment. A GONE process exited after it was
#: listed, so it hands nothing to anyone and is left out of the counts. An UNREADABLE one is
#: still running (or cannot be told apart from running) but its environment was not read, so
#: it is reported: counting it as clean would claim a check that never happened.
_ENV_GONE: Final = "gone"
_ENV_UNREADABLE: Final = "unreadable"
_EnvironRead = dict[str, str] | Literal["gone", "unreadable"]


def _proc_environ(pid: int, proc_root: Path = Path("/proc")) -> _EnvironRead:
    """Return the environment ``pid`` started with, or why it could not be read.

    Reads ``/proc/<pid>/environ`` for a process of THIS user only. ``_ENV_GONE`` when the
    pid no longer exists (``FileNotFoundError`` / ``ProcessLookupError``, the kernel's
    answer for an exited process). ``_ENV_UNREADABLE`` for another user's process, a
    permission or other read error, or an empty environ (a process exiting as a zombie
    reads empty; a bridge never runs with an empty environment). The values are returned
    for the caller to classify and are never reported.
    """
    proc_dir = proc_root / str(pid)
    try:
        if proc_dir.stat().st_uid != os.getuid():
            return _ENV_UNREADABLE
        raw = (proc_dir / "environ").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return _ENV_GONE
    except (OSError, ValueError):
        return _ENV_UNREADABLE
    if not raw:
        return _ENV_UNREADABLE
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        name, sep, value = item.partition(b"=")
        if sep:
            env[name.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _carries_bundle_env(env: dict[str, str]) -> bool:
    """Whether ``env`` holds a standalone binary's PyInstaller runtime state (issue 1708).

    Any ``_PYI_*`` name, or an ``LD_LIBRARY_PATH`` entry that is a ``_MEI…`` unpack dir.
    """
    if any(name.startswith(procutil.PYI_ENV_PREFIX) for name in env):
        return True
    entries = env.get("LD_LIBRARY_PATH", "").split(":")
    return any(PurePosixPath(e).name.startswith("_MEI") for e in entries if e)


def _bundle_env_suspects(config: ClausterConfig, projects: list[Project]) -> list[tuple[str, int]]:
    """Return ``(label, pid)`` for each live process Clauster tracks that hands out an env.

    Standard bridges (from their bridge pointer), pty bridges (from the keeper sidecars),
    background agents (from Claude Code's roster), and the claustrum daemon (by its
    ``-socket`` argument), which every hosted session inherits its environment from. Each
    pid must pass the identity gate its owner uses, so a recycled pid is not reported. A
    pty KEEPER is deliberately not listed: a current keeper in the binary always carries a
    bundle runtime, its own one-file instance's or (Windows) the server's
    (``procutil.keeper_launch_env``), and what reaches the session is its bridge's
    environment.
    """
    from . import pointers, pty_keeper, supervisor  # local: keeps ops' import graph as it was

    found: list[tuple[str, int]] = []
    for project in projects:
        ptr = pointers.pointer_for_project(project.path)
        if ptr is not None and procutil.is_live_standard_bridge(ptr.pid, ptr.proc_start):
            found.append((f"bridge for {project.name}", ptr.pid))
    for keeper in pty_keeper.iter_keepers((config.state_dir / "logs").expanduser()):
        bridge_pid = keeper.bridge_pid
        if not keeper.alive or bridge_pid is None:
            continue
        info = pty_keeper._read_sidecar(keeper.sidecar)
        start, ticks, boot = (
            info.get("bridge_proc_start"),
            info.get("bridge_start_ticks"),
            info.get("boot_id"),
        )
        if procutil.is_live_bridge(
            bridge_pid,
            start if isinstance(start, (int, float)) and not isinstance(start, bool) else None,
            start_ticks=ticks if isinstance(ticks, int) and not isinstance(ticks, bool) else None,
            boot_id=boot if isinstance(boot, str) else None,
        ):
            found.append((f"pty bridge for {keeper.project or 'an unknown project'}", bridge_pid))
    for worker_id, worker in supervisor.load_roster_workers().items():
        if not supervisor.valid_job_id(worker_id):  # a Claude-owned file: show only safe ids
            continue
        pid = worker.get("pid") if isinstance(worker, dict) else None
        if isinstance(pid, int) and supervisor.worker_alive(pid, worker.get("procStart")):
            found.append((f"background agent {worker_id}", pid))
    if config.uses_claustrum:
        found.extend(("claustrum daemon", pid) for pid in _claustrum_daemon_pids(config))
    return found


def _claustrum_daemon_pids(config: ClausterConfig) -> list[int]:
    """Return the pids of this deployment's claustrum daemon (``-serve -socket <its sock>``)."""
    from .claustrum_client import ClaustrumError
    from .claustrum_daemon import ClaustrumDaemon  # local: avoid a module-level cycle

    try:
        sock = str(ClaustrumDaemon(config).socket_path)
    except ClaustrumError:
        return []  # an unusable socket path: no daemon can be serving this deployment
    pids = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        argv = proc.info.get("cmdline") or []
        if "-serve" in argv and any(
            a == "-socket" and b == sock for a, b in zip(argv, argv[1:], strict=False)
        ):
            pids.append(proc.info["pid"])
    return pids


def _check_bundle_env(
    config: ClausterConfig,
    projects: list[Project],
    *,
    read_environ: Callable[[int], _EnvironRead] = _proc_environ,
) -> Check:
    """Flag bridges and daemons that still carry an old standalone binary's env (#1708).

    A release before the fix passed the binary's ``_PYI_*`` state and its ``_MEI…``
    library path to everything it started. Bridges, pty keepers and the claustrum
    daemon outlive a Clauster upgrade, so they keep handing that environment to every
    session until they are restarted. Linux only (it reads ``/proc``).

    Three counts, so the row never claims a check it did not do (invariant 1): leaked,
    clean, and not readable. A process that exited after it was listed is left out. Any
    leaked or unreadable process makes the row a WARN, and when no environment could be
    read at all it says the check was not completed. It never FAILs, and it names only
    the process and its pid, never an environment value.
    """
    if not sys.platform.startswith("linux"):
        return Check("bundle-env", OK, f"not checked on {sys.platform}: it reads Linux /proc")
    try:
        suspects = _bundle_env_suspects(config, projects)
        leaking: list[str] = []
        unreadable: list[str] = []
        clean = 0
        for label, pid in suspects:
            env = read_environ(pid)
            if env == _ENV_GONE:
                continue
            if not isinstance(env, dict):
                unreadable.append(f"{label} (pid {pid})")
            elif _carries_bundle_env(env):
                leaking.append(f"{label} (pid {pid})")
            else:
                clean += 1
    except Exception as exc:  # noqa: BLE001 - an advisory probe must never break doctor
        # The traceback names files and pids, never an environment value.
        _log.debug("bundle-env probe failed", exc_info=True)
        return Check("bundle-env", WARN, f"could not check: {type(exc).__name__}")
    not_read = f"could not be read: {', '.join(unreadable)}" if unreadable else ""
    if leaking:
        detail = (
            "started with an old standalone binary's environment: "
            + ", ".join(leaking)
            + f" — {_BUNDLE_ENV_HINT}"
        )
        return Check("bundle-env", WARN, detail + (f"; {not_read}" if not_read else ""))
    if unreadable and not clean:
        return Check(
            "bundle-env",
            WARN,
            "check not completed: could not read the environment of " + ", ".join(unreadable),
        )
    if unreadable:
        return Check("bundle-env", WARN, f"{clean} clean, {len(unreadable)} {not_read}")
    if not clean:
        return Check("bundle-env", OK, "no running bridge, agent or claustrum daemon to check")
    return Check("bundle-env", OK, f"{clean} running process(es) have a clean environment")


def _check_port(host: str, port: int) -> Check:
    """Warn when ``port`` already has a listener on loopback (Clauster likely running).

    ``host`` is accepted for call-site symmetry but never probed — the check is
    deliberately loopback-only, so a non-loopback bind reports "free" whenever nothing
    is listening on 127.0.0.1.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            in_use = s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        in_use = False
    if in_use:
        return Check("port", WARN, f"{port} already in use (Clauster already running?)")
    return Check("port", OK, f"{port} free")


def _server_cert_file(config: ClausterConfig) -> Path | None:
    """Return the certificate file the server presents, or ``None`` when it serves plain HTTP."""
    if config.tls is None:
        return None
    if config.tls.provision == "self-signed":
        return tls_provision.self_signed_cert_path(config.state_dir.expanduser().resolve())
    # provision = off: the config validator guarantees cert_file is set and resolved.
    return Path(config.tls.cert_file)  # type: ignore[arg-type]


_PEM_CERT_END = "-----END CERTIFICATE-----"
_SERVER_PROBE_TIMEOUT = 2.0


def _loopback_connection(
    port: int, *, cert_file: Path | None, timeout: float
) -> http.client.HTTPConnection:
    """Return an unopened connection to loopback ``port``, pinned to ``cert_file`` with TLS.

    With TLS the context trusts exactly one certificate: the first one in ``cert_file``,
    which is the one the server presents. Raises ``OSError`` or ``ValueError`` when that
    file cannot be read or holds no usable certificate.
    """
    if cert_file is None:
        return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    pem = cert_file.read_text(encoding="ascii")
    leaf = pem[: pem.index(_PEM_CERT_END) + len(_PEM_CERT_END)]
    # cadata replaces the system trust store: this one certificate is the only anchor.
    context = ssl.create_default_context(cadata=leaf)
    context.check_hostname = False
    # Accept the pinned certificate itself as the anchor even when a CA issued it.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=context)


def _check_running_server(port: int, *, cert_file: Path | None) -> Check | None:
    """Report the ``/healthz`` verdict of the server already listening on loopback ``port``.

    OK on a 200, FAIL on any other HTTP status (with the server's ``detail`` message when
    it sends one). ``None`` when the listener does not answer HTTP at all: it is then not
    a Clauster we can read, and the ``port`` check has already warned about it.

    With TLS (``cert_file`` set) the probe trusts exactly one certificate: the first one
    in the configured file, which is the one the server presents. The usual name check
    cannot work, because the certificate names the host's public name and the probe dials
    ``127.0.0.1``. Pinning the certificate is the stronger test anyway: the handshake only
    succeeds against a listener that holds this certificate's private key. A listener that
    presents any other certificate is a WARN, never a silent pass.
    """
    try:
        conn = _loopback_connection(port, cert_file=cert_file, timeout=_SERVER_PROBE_TIMEOUT)
    except (OSError, ValueError) as exc:
        return Check(
            "server",
            WARN,
            f"cannot check the server on port {port}: the certificate file {cert_file} "
            f"is unreadable ({type(exc).__name__})",
        )
    try:
        conn.request("GET", "/healthz")
        resp = conn.getresponse()
        status = resp.status
        try:
            body = resp.read(4096)
        except (OSError, http.client.HTTPException):
            # The status line already arrived, and it is the verdict. The body only
            # carries the optional reason, so a stalled or reset body must not drop it.
            body = b""
    except ssl.SSLCertVerificationError:
        return Check(
            "server",
            WARN,
            f"the server on port {port} presents a different certificate than {cert_file}; "
            "restart Clauster if the certificate was renewed",
        )
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    if status == 200:
        return Check("server", OK, f"running server on port {port} answers /healthz")
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        parsed = None
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    reason = f": {detail[:200]}" if isinstance(detail, str) else ""
    return Check(
        "server", FAIL, f"running server on port {port} answers /healthz with {status}{reason}"
    )


#: The environment variable ``clauster doctor`` reads its API token from (TASK-507).
#: ``procutil.is_secret_env_name`` matches it, so no bridge or agent inherits it.
API_TOKEN_ENV = "CLAUSTER_API_TOKEN"  # noqa: S105 — a variable name, not a secret
# The server runs its full doctor (``claude --version``, the login probe, ...) per request.
_SERVER_DOCTOR_TIMEOUT = 60.0
_SERVER_DOCTOR_MAX_BYTES = 1 << 20
# A bearer token that a header can carry: visible ASCII, no space, no CR or LF.
_HEADER_TOKEN_RE = re.compile(r"[\x21-\x7e]+")


def _is_loopback_host(host: str) -> bool:
    """Return whether the configured bind ``host`` is a loopback name or address."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _same_owner(proc: psutil.Process, me: psutil.Process) -> bool:
    """Return whether ``proc`` runs as the same user as ``me``.

    POSIX compares effective uids. Windows has no uids, so it compares the owner names;
    reading another user's process there raises ``AccessDenied``, which the caller
    treats as "cannot check".
    """
    if sys.platform == "win32":
        return proc.username() == me.username()
    return proc.uids().effective == me.uids().effective


def _listener_owner_refusal(port: int) -> str | None:
    """Return why the listener on ``port`` is not provably this user's, or ``None`` if it is.

    Without TLS nothing proves who holds the port, so a credential goes only to a
    listener that a process of this same user owns. Every listening socket on the port
    must pass. A socket that cannot be checked is a refusal: another user's socket has
    no visible pid for an unprivileged caller, and macOS lists sockets only for root.
    """
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.Error, OSError) as exc:
        return f"the owner of the listener on port {port} cannot be checked ({type(exc).__name__})"
    pids = {
        c.pid for c in conns if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port
    }
    if not pids:
        return f"the owner of the listener on port {port} cannot be checked (no listening socket)"
    if None in pids:
        return f"the listener on port {port} belongs to a process that this user cannot see"
    try:
        me = psutil.Process()
        if not all(_same_owner(psutil.Process(pid), me) for pid in pids if pid is not None):
            return f"the listener on port {port} belongs to another user"
    except psutil.Error as exc:
        return f"the owner of the listener on port {port} cannot be checked ({type(exc).__name__})"
    return None


def _plain_http_refusal(host: str, port: int) -> str | None:
    """Return why the token must not go over plain HTTP to ``port``, or ``None`` if it may.

    Plain HTTP carries the token only to a loopback bind whose listener this user owns.
    Any other case fails closed, and the reason says the token was not sent.
    """
    if not _is_loopback_host(host):
        return (
            f"the server binds {host}, which is not a loopback address, and serves plain "
            "HTTP; the token is sent only over TLS or to a loopback bind, so it was not sent"
        )
    refusal = _listener_owner_refusal(port)
    return None if refusal is None else f"{refusal}, so the token was not sent"


class ServerDoctorUnavailable(Exception):
    """The running server's doctor results could not be read; the message says why.

    The message never carries the token, a header, or the response body.
    """


@dataclass
class DoctorReport:
    """What ``clauster doctor`` prints: the rows, the verdict, and whose results they are."""

    checks: list[Check]
    ok: bool
    source: str


def _printable(text: str) -> str:
    """Replace control characters from a server response, so a row cannot drive the terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _parse_server_doctor(body: bytes) -> tuple[list[Check], bool] | None:
    """Return the rows and verdict of an ``/api/doctor`` body, or ``None`` if it is malformed.

    Fails closed: an empty list or any malformed row rejects the whole body, and the
    verdict is a pass only when the server says so and no row is a FAIL.
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    rows, ok = data.get("checks"), data.get("ok")
    if not isinstance(rows, list) or not rows or not isinstance(ok, bool):
        return None
    checks: list[Check] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        name, status, detail = row.get("name"), row.get("status"), row.get("detail")
        if not (isinstance(name, str) and isinstance(detail, str) and status in (OK, WARN, FAIL)):
            return None
        checks.append(Check(_printable(name), status, _printable(detail)))
    return checks, ok and all(c.status != FAIL for c in checks)


def fetch_server_doctor(
    port: int, *, cert_file: Path | None, token: str
) -> tuple[list[Check], bool]:
    """Return the ``/api/doctor`` rows and verdict of the server on loopback ``port``.

    The request carries ``token`` as ``Authorization: Bearer``. It goes only to
    ``127.0.0.1:port``, and with TLS only after a handshake against the configured
    certificate (see :func:`_loopback_connection`). Raises
    :class:`ServerDoctorUnavailable` with a plain reason on any other outcome: a token a
    header cannot carry, a certificate mismatch, no answer, a refusal (``401``/``403``),
    another status, or a body this CLI cannot read.
    """
    if not _HEADER_TOKEN_RE.fullmatch(token):
        # Checked before the request: http.client's own rejection quotes the header value.
        raise ServerDoctorUnavailable(
            "the API token holds characters that an HTTP header cannot carry"
        )
    try:
        conn = _loopback_connection(port, cert_file=cert_file, timeout=_SERVER_DOCTOR_TIMEOUT)
    except (OSError, ValueError) as exc:
        raise ServerDoctorUnavailable(
            f"the certificate file {cert_file} is unreadable ({type(exc).__name__})"
        ) from None
    try:
        conn.request(
            "GET",
            "/api/doctor",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        resp = conn.getresponse()
        status = resp.status
        body = resp.read(_SERVER_DOCTOR_MAX_BYTES + 1) if status == 200 else b""
    except ssl.SSLCertVerificationError:
        raise ServerDoctorUnavailable(
            f"the server on port {port} presents a different certificate than {cert_file}"
        ) from None
    except (OSError, http.client.HTTPException) as exc:
        raise ServerDoctorUnavailable(
            f"the server on port {port} did not answer the doctor request ({type(exc).__name__})"
        ) from None
    finally:
        conn.close()
    if status in (401, 403):
        raise ServerDoctorUnavailable(
            f"the server on port {port} refused the API token (HTTP {status})"
        )
    if status != 200:
        raise ServerDoctorUnavailable(
            f"the server on port {port} answered the doctor request with HTTP {status}"
        )
    parsed = _parse_server_doctor(body) if len(body) <= _SERVER_DOCTOR_MAX_BYTES else None
    if parsed is None:
        raise ServerDoctorUnavailable(
            f"the server on port {port} sent doctor results that this CLI cannot read"
        )
    return parsed


def run_cli_doctor(config_path: str | None, *, token: str | None) -> DoctorReport:
    """Return what ``clauster doctor`` shows: the running server's results, else local ones.

    When a server holds the configured port and ``token`` is given, the report is that
    server's own ``/api/doctor`` result: the same rows the dashboard panel shows,
    ``bundle`` and the server-side ``extra:*`` rows included. In every other case it is
    :func:`run_doctor` on this machine, and ``source`` names the reason. The two are never
    mixed. Nothing here reads a token store: the only credential is the one passed in.
    """
    try:
        config = load_config(config_path)
    except (OSError, ValueError, yaml.YAMLError):
        # run_doctor reports the same failure as its `config` row.
        reason = "the config did not load"
    else:
        port = config.port
        if _check_port(config.host, port).status == OK:
            reason = f"no server listens on 127.0.0.1:{port}"
        elif not token:
            reason = (
                f"a server listens on port {port}, but no API token was given "
                f"(pass --token or set {API_TOKEN_ENV})"
            )
        else:
            cert_file = _server_cert_file(config)
            # With TLS the certificate pin proves the listener; without it, prove the owner.
            refusal = None if cert_file is not None else _plain_http_refusal(config.host, port)
            if refusal is not None:
                reason = refusal
            else:
                try:
                    checks, ok = fetch_server_doctor(port, cert_file=cert_file, token=token)
                except ServerDoctorUnavailable as exc:
                    reason = str(exc)
                else:
                    return DoctorReport(
                        checks, ok, f"showing the results of the running server on port {port}"
                    )
    checks, ok = run_doctor(config_path)
    return DoctorReport(checks, ok, f"showing the local checks of this CLI: {reason}")


# ----- backup / restore -------------------------------------------------

_MANIFEST = "manifest.json"


def make_backup(config: ClausterConfig, out: Path, *, now: datetime | None = None) -> Path:
    """tar.gz of state_dir + the resolved config file. Returns the written path.

    NB: the config file carries the argon2 password *hash* (not plaintext) — the
    backup is sensitive, store it accordingly.
    """
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    out = out.expanduser()
    if out.is_dir():
        out = out / f"clauster-backup-{stamp}.tar.gz"
    state_dir = config.state_dir.expanduser()
    cfg_path = config.source_path

    manifest = {
        "created": stamp,
        "schema_version": CURRENT_SCHEMA,
        "has_state_dir": state_dir.is_dir(),
        "has_config": cfg_path is not None and Path(cfg_path).is_file(),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    # The archive embeds the argon2 password hash and the session secret, so
    # create it 0600 up front — never momentarily world-readable on a shared host.
    # (0600 has no group/other bits for the umask to clear; a no-op on Windows.)
    os.close(os.open(out, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))
    with tarfile.open(out, "w:gz") as tar:
        if state_dir.is_dir():
            tar.add(state_dir, arcname="state")
        if cfg_path and Path(cfg_path).is_file():
            tar.add(cfg_path, arcname=f"config/{Path(cfg_path).name}")
        info = tarfile.TarInfo(_MANIFEST)
        data = json.dumps(manifest, indent=2).encode()
        info.size = len(data)
        import io

        tar.addfile(info, io.BytesIO(data))
    return out


def _safe_extract_tar(backup: Path, dest: Path) -> None:
    """Extract a tar.gz into dest, validating each member's path ourselves.

    Deliberately avoids ``extractall``: we reject absolute paths and ``..`` traversal,
    skip symlinks/hardlinks/devices entirely, and write file contents to a path proven
    to stay under dest — so a malicious archive (CVE-2007-4559) cannot escape.
    """
    dest_resolved = dest.resolve()
    with tarfile.open(backup, "r:gz") as tar:
        for member in tar.getmembers():
            if not (member.isfile() or member.isdir()):
                continue  # drop symlinks/hardlinks/devices/fifos
            rel = PurePosixPath(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"unsafe path in archive: {member.name!r}")
            target = (dest / rel).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"archive member escapes destination: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                continue
            with src, open(target, "wb") as fh:
                shutil.copyfileobj(src, fh)


def _atomic_replace_state(src_state: Path, state_dir: Path) -> int:
    """Replace ``state_dir`` with the contents of ``src_state`` atomically.

    Stages a full copy in a sibling temp dir on ``state_dir``'s own filesystem,
    then swaps it in with directory renames (move the old aside, move the staged
    copy into place, drop the old). So a mid-copy failure never leaves a
    half-applied ``state_dir``, and a forced restore is replace-not-merge — stale
    files absent from the backup don't linger. Returns the file count restored.
    """
    state_dir = state_dir.expanduser()
    parent = state_dir.parent
    parent.mkdir(parents=True, exist_ok=True)

    # Stage on the destination's filesystem so the swap below is a rename, not a
    # cross-device copy (TemporaryDirectory may live on a different mount).
    staged = Path(tempfile.mkdtemp(prefix=f".{state_dir.name}.restore-", dir=parent))
    try:
        count = 0
        for item in src_state.rglob("*"):
            target = staged / item.relative_to(src_state)
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
                count += 1
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise

    # Swap. The aside name is unique (derived from the staged temp name), so the
    # renames work on POSIX and Windows alike and never replace an existing dir.
    old_aside = parent / f"{staged.name}.old"
    moved_old = state_dir.exists()
    if moved_old:
        os.replace(state_dir, old_aside)
    try:
        os.replace(staged, state_dir)
    except BaseException:
        if moved_old:
            os.replace(old_aside, state_dir)  # roll back to the pre-restore state
        shutil.rmtree(staged, ignore_errors=True)
        raise
    if moved_old:
        shutil.rmtree(old_aside, ignore_errors=True)
    return count


def _write_restored_config(src: Path, config_out: Path) -> None:
    """Write the restored ``clauster.yml`` to ``config_out``, owner-only and atomically.

    The restored config carries the argon2 ``password_hash`` (and ``api_token_hash``), so
    it must never exist at a permissive mode, even briefly. A ``shutil.copy2`` + ``chmod``
    pair fails that three ways: ``copy2`` propagates the *source* mode (the tar member
    ``_safe_extract_tar`` wrote via a bare ``open()``, i.e. the umask default 0644), so the
    hash is world-readable for the window between the two calls; a ``chmod`` that raises
    leaves that permissive file behind on a restore reported as failed; and both follow a
    symlink AT ``config_out``, writing through to — and then tightening — an unrelated file.

    Writing a ``mkstemp`` temp (created 0600) and ``os.replace``-ing it onto the target
    closes all three: the bytes are never readable by anyone else, a failure leaves the
    destination untouched, and ``os.replace`` replaces a symlink sitting at ``config_out``
    rather than writing through it.

    The parent directory is deliberately **not** tightened (unlike
    :func:`clauster.atomicio.atomic_write_text`, which calls ``ensure_private_dir``):
    ``--config-out`` is an operator-chosen path — often a shared ``/etc`` or project dir —
    and forcing it 0700 would lock out other users and services, the same reasoning
    :func:`clauster.setup_wizard._atomic_write_config` records for #978. On Windows the
    mode is advisory, exactly as the previous ``chmod`` was.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=config_out.parent, prefix=config_out.name + ".", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        # If fdopen raises at the open(2)/FileIO level (EMFILE/ENFILE under fd-table
        # pressure) the fd was NOT adopted, so the raw mkstemp fd would leak — close it.
        # Guarded, because if FileIO *did* adopt it before a later stage raised, the fd is
        # already closed and an unguarded os.close would raise EBADF over the real error.
        # (Same shape as atomicio.atomic_write_text, which this deliberately mirrors — it
        # cannot be reused directly because it tightens the parent directory.)
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(src.read_bytes())
            fh.flush()
            os.fsync(fh.fileno())
        atomicio.replace_with_retry(tmp, config_out)
    except BaseException:
        # BaseException (not just Exception) so a KeyboardInterrupt mid-write still removes
        # a temp holding the argon2 hash. Re-raised immediately — never a swallow.
        tmp.unlink(missing_ok=True)
        raise
    # fsync the file's data, then the directory entry: restore is the disaster-recovery
    # path, so a crash right after the rename must not lose the config we just reported.
    atomicio.fsync_dir(config_out.parent)


class RestoreResult(TypedDict):
    """The outcome of :func:`restore_backup`: how many state files, and the config path."""

    state_files: int
    config: str | None


def restore_backup(
    backup: Path,
    *,
    state_dir: Path,
    config_out: Path | None = None,
    force: bool = False,
) -> RestoreResult:
    """Restore state (and optionally config) from a backup.

    Raises ``FileNotFoundError`` for a missing archive, and ``FileExistsError`` when
    ``state_dir`` is non-empty or ``config_out`` already exists unless ``force=True`` — a
    forced restore of the state dir is replace-not-merge. Extraction is hardened against
    path traversal / absolute paths / symlink escape (see _safe_extract_tar).
    """
    backup = backup.expanduser()
    state_dir = state_dir.expanduser()
    if config_out is not None:
        config_out = config_out.expanduser()
    if not backup.is_file():
        raise FileNotFoundError(f"backup not found: {backup}")
    # Validate BOTH destinations up front so a config_out conflict can't leave a
    # half-applied restore (state already copied, then we abort on the config).
    if state_dir.exists() and any(state_dir.iterdir()) and not force:
        raise FileExistsError(f"{state_dir} is not empty; pass force=True to overwrite")
    if config_out is not None and config_out.exists() and not force:
        raise FileExistsError(f"{config_out} exists; pass force=True to overwrite")

    restored: RestoreResult = {"state_files": 0, "config": None}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _safe_extract_tar(backup, tmp)

        src_state = tmp / "state"
        if src_state.is_dir():
            # Atomic replace-not-merge: build the new state on the destination's
            # filesystem and swap it in, so a forced restore can't leave a mix of
            # old + new files (or stale files the backup no longer contains).
            restored["state_files"] = _atomic_replace_state(src_state, state_dir)

        src_cfg_dir = tmp / "config"
        if config_out is not None and src_cfg_dir.is_dir():
            cfgs = [p for p in src_cfg_dir.iterdir() if p.is_file()]
            if cfgs:
                config_out.parent.mkdir(parents=True, exist_ok=True)
                _write_restored_config(cfgs[0], config_out)
                restored["config"] = str(config_out)
    return restored


# ----- migrate ----------------------------------------------------------


class MigrateResult(TypedDict):
    """The outcome of :func:`migrate_state`.

    Read ``corrupt`` first. It is ``None`` on a normal migrate, and a short reason when
    the read failed — and on that refusal path nothing was written, so the other two
    fields are placeholders that carry no meaning. ``instances`` is ``0`` because there
    is no count to report, NOT because the file held no records, and ``schema_version``
    names the schema that would have been written rather than one that was.
    """

    schema_version: int
    instances: int
    corrupt: str | None


def migrate_state(config: ClausterConfig) -> MigrateResult:
    """Force state.json to the current schema, then re-save canonical.

    ``StateStore.load_strict`` migrates (and ``.bak``s) older schemas on read; this
    forces that read, then rewrites state.json canonically at ``CURRENT_SCHEMA``.
    clauster.yml is additive-only and is not touched here — the caller already loaded
    and validated it.

    Reads STRICTLY, unlike every other caller. This function is ``load()`` then
    ``save()``, so a tolerant read of a file it could not read would overwrite that file
    with an empty one and report success. Both ways that can happen are refused here: a
    file it cannot understand, and a file it cannot read at all (an unreadable file is
    not an empty one, and ``save`` only needs the *directory* to be writable). Neither
    writes anything, both leave the file exactly where it is, and both report the reason
    so the CLI can exit non-zero. The boot-time importer keeps degrading — it has
    nothing to lose, since it does not write back.
    """
    store = StateStore(config.state_dir)
    try:
        data = store.load_strict()
    except CorruptStateFile as exc:
        return {"schema_version": CURRENT_SCHEMA, "instances": 0, "corrupt": str(exc)}
    except OSError as exc:
        return {
            "schema_version": CURRENT_SCHEMA,
            "instances": 0,
            "corrupt": f"{type(exc).__name__}: {exc}",
        }
    store.save(data)  # rewrite canonical at CURRENT_SCHEMA
    return {"schema_version": CURRENT_SCHEMA, "instances": len(data), "corrupt": None}


# ----- install-service --------------------------------------------------

_SERVICE_KINDS = ("systemd", "launchd", "windows")


def default_service_path(kind: str) -> Path:
    """Return the conventional install path for a service definition of *kind*.

    Used by ``install-service --write`` (and referenced in the doctor remediation)
    so a unit lands where the platform's service manager looks for it. systemd's
    path is system-wide and needs privileges to write; the caller surfaces that.
    """
    if kind == "systemd":
        return Path("/etc/systemd/system/clauster.service")
    if kind == "launchd":
        return Path("~/Library/LaunchAgents/org.clauster.daemon.plist").expanduser()
    if kind == "windows":
        return Path.cwd() / "install-clauster-service.bat"
    raise ValueError(f"unknown service kind {kind!r}; expected one of {_SERVICE_KINDS}")


def _bat_quote_safe(value: str) -> str:
    """Return ``value`` for embedding in a ``"..."`` batch token, or raise on a quote.

    A ``"`` is not a legal Windows path character, so its presence in a
    python/workdir/config path is a sign of malformed input rather than a path we
    should try to escape. Reject it loudly so a stray quote can never break out of
    the surrounding ``"%s"`` and inject extra batch tokens.
    """
    if '"' in value:
        raise ValueError(f"value contains an illegal double-quote for a batch path: {value!r}")
    return value


def _service_launch_command(python: str | None) -> tuple[str, list[str]]:
    """Return the (executable, leading-args) a service unit uses to launch clauster.

    An explicit *python* is treated as an interpreter and invoked with the
    ``-m clauster`` module form (the back-compatible behavior). When *python* is
    None, detect how clauster is actually installed and drop that prefix for
    anything that is already the clauster entry point:

    - a frozen / standalone binary (PyInstaller) — ``sys.executable`` *is* clauster;
    - otherwise a ``clauster`` console script resolvable on PATH (uv tool / pipx /
      pip) — a stable entry point that needs no interpreter path. This trusts the
      caller's PATH; only an *absolute* resolution is accepted, since a relative
      ``ExecStart``/``ProgramArguments[0]`` would fail the service manager's
      absolute-path requirement rather than launch.

    Only a bare interpreter (dev / ``python -m clauster``) keeps ``-m clauster``.
    Prepending it to the clauster binary produced ``clauster -m clauster run``,
    which clauster's own argparse rejects, so a frozen install's unit never started.
    """
    if python is not None:
        return python, ["-m", "clauster"]
    if deps.is_frozen():
        # PyInstaller: sys.executable is the clauster binary, not an interpreter.
        return sys.executable, []
    script = shutil.which("clauster")
    if script and os.path.isabs(script):
        return script, []
    return sys.executable, ["-m", "clauster"]


# Standard system bin dirs systemd/launchd would otherwise leave as the whole PATH.
# Prepending ~/.local/bin is what lets a spawned bridge resolve uv-installed tools.
_SYSTEM_PATH_DIRS = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"


def _home_for_user(user: str | None) -> str:
    """Best-effort home dir for the service's run-as user (for ``~/.local/bin``).

    Returns a plain string, not a ``Path``: these are POSIX-only systemd/launchd
    units, and ``Path``'s string form is platform-dependent (it would emit
    backslashes if this ever ran on Windows). Resolve a named *user* via the passwd
    db when it exists on the rendering host (the normal case — install-service runs
    on the target host). Fall back to ``<root>/<user>`` if the lookup fails
    (rendering for a user not yet created, or a non-POSIX host). With no *user*, the
    service runs as the invoking user, so use their home.
    """
    if user:
        try:
            import pwd

            return pwd.getpwnam(user).pw_dir  # pragma: skip-on-win
        except (KeyError, ImportError, OSError):
            # Lookup miss (user not yet created / non-POSIX host): guess the home root
            # from the rendering host's platform — macOS homes live under /Users.
            base = "/Users" if sys.platform == "darwin" else "/home"
            return f"{base}/{user}"
    return os.path.expanduser("~")


def _service_path(user: str | None) -> str:
    """Build the PATH baked into a generated unit.

    The run-as user's ``~/.local/bin`` comes first, then the standard system bin
    dirs. Bridges inherit this via ``child_env()``.
    """
    return f"{_home_for_user(user)}/.local/bin:{_SYSTEM_PATH_DIRS}"


def render_service_unit(
    kind: str,
    *,
    python: str | None = None,
    config_path: str | None = None,
    workdir: str | None = None,
    user: str | None = None,
    state_dir: str | None = None,
) -> str:
    """Render a service definition (systemd/launchd/windows) for the given kind.

    ``state_dir`` is used only by the Windows kind, to point the generated service at the managed
    ``<state_dir>/deps/bin/shawl.exe`` (installed via ``clauster deps install shawl``); when it is
    ``None`` the script falls back to a bare ``shawl`` resolved from ``PATH``.
    """
    if kind not in _SERVICE_KINDS:
        raise ValueError(f"unknown service kind {kind!r}; expected one of {_SERVICE_KINDS}")
    exe, launch = _service_launch_command(python)
    cfg = config_path or "/etc/clauster/clauster.yml"
    wd = workdir or str(Path(cfg).expanduser().parent)
    cmd_args = [*launch, "run", "-c", cfg]

    if kind == "systemd":
        u = f"User={user}\n" if user else ""
        args = " ".join(cmd_args)
        path = _service_path(user)
        return (
            "[Unit]\n"
            "Description=Clauster — browser-driven claude remote-control manager\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"{u}"
            f"ExecStart={exe} {args}\n"
            f"WorkingDirectory={wd}\n"
            f"Environment=CLAUSTER_CONFIG={cfg}\n"
            "# systemd gives a service a minimal PATH; clauster propagates this PATH to\n"
            "# every bridge it spawns (procutil.child_env), so set it here. ~/.local/bin\n"
            "# covers uv-installed tools; for shell-managed toolchains (nvm/pyenv/cargo/go)\n"
            "# extend it via claude.path_append / claude.env in clauster.yml.\n"
            # Quote the assignment: systemd splits an unquoted Environment= value on
            # whitespace, so a home dir with a space (/home/john doe/.local/bin) would
            # otherwise be truncated. Double quotes are stripped and the span kept whole.
            f'Environment="PATH={path}"\n'
            "Restart=on-failure\n"
            "RestartSec=5\n"
            "# Signal only the main process on stop/restart. Detached pty (true-resume)\n"
            "# bridges live in this service's cgroup; the default KillMode=control-group\n"
            "# would reap them on every restart. KillMode=process leaves them running so\n"
            "# Clauster reattaches them on startup (see runner.rediscover).\n"
            "KillMode=process\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )

    if kind == "launchd":
        # Escape every operator-supplied path before it lands inside an XML
        # <string>: an unescaped & or < in a python/config/workdir path would
        # produce a malformed (or injected) plist. xml.sax.saxutils.escape covers
        # & < > — the full set that is significant in element text.
        arg_xml = "\n".join(f"      <string>{_xml_escape(a)}</string>" for a in [exe, *cmd_args])
        wd_xml = _xml_escape(wd)
        cfg_xml = _xml_escape(cfg)
        # launchd, like systemd, starts the daemon with a minimal PATH; clauster
        # propagates it to every spawned bridge (procutil.child_env). Bake ~/.local/bin
        # in so bridges resolve uv-installed tools; for shell-managed toolchains
        # (nvm/pyenv/cargo/go) extend via claude.path_append / claude.env in clauster.yml.
        path_xml = _xml_escape(_service_path(user))
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "  <dict>\n"
            "    <key>Label</key><string>org.clauster.daemon</string>\n"
            "    <key>ProgramArguments</key>\n"
            f"    <array>\n{arg_xml}\n    </array>\n"
            "    <key>RunAtLoad</key><true/>\n"
            "    <key>KeepAlive</key><true/>\n"
            f"    <key>WorkingDirectory</key><string>{wd_xml}</string>\n"
            "    <key>EnvironmentVariables</key>\n"
            "    <dict>\n"
            f"      <key>CLAUSTER_CONFIG</key><string>{cfg_xml}</string>\n"
            f"      <key>PATH</key><string>{path_xml}</string>\n"
            "    </dict>\n"
            "  </dict>\n"
            "</plist>\n"
        )

    # windows — Shawl service wrapper (mtkennerly/shawl, MIT). `shawl add` registers the service
    # via `sc create` (binPath = `shawl run … -- <clauster> run -c <cfg>`) — no special setup step,
    # no nssm-on-PATH requirement. Shawl lives in the managed deps bin dir (`clauster deps install
    # shawl`); fall back to a bare `shawl` from PATH when the state dir is unknown. A `"` is
    # illegal in a Windows path, so _bat_quote_safe raises on one rather than risk broken quoting.
    # The .bat is the inspectable form; `windows_service_commands` (below) builds the SAME three
    # commands as argv for `install-service windows --write` to run directly. Keep them in sync.
    exe_q = _bat_quote_safe(exe)
    wd_q = _bat_quote_safe(wd)
    quoted = " ".join(f'"{_bat_quote_safe(a)}"' for a in cmd_args)
    shawl_q = _bat_quote_safe(_managed_shawl_path(state_dir))
    return (
        "@echo off\n"
        "REM Install Clauster as a Windows service via Shawl (https://github.com/mtkennerly/shawl).\n"
        "REM Get Shawl first:  clauster deps install shawl   (run this from an elevated prompt)\n"
        f'"{shawl_q}" add --name Clauster --cwd "{wd_q}" -- "{exe_q}" {quoted}\n'
        "sc config Clauster start= auto\n"
        "sc start Clauster\n"
    )


def _managed_shawl_path(state_dir: str | None) -> str:
    """Return the managed ``shawl.exe`` path (ntpath, always backslashes) or a bare ``shawl``.

    ntpath keeps the path backslash-correct even when a Windows unit is generated on a POSIX host;
    a ``None`` state dir falls back to resolving ``shawl`` from ``PATH``.
    """
    if not state_dir:
        return "shawl"
    return ntpath.join(
        ntpath.normpath(str(state_dir)), deps.DEPS_SUBDIR, deps.BIN_SUBDIR, "shawl.exe"
    )


def windows_service_commands(
    *,
    python: str | None = None,
    config_path: str | None = None,
    workdir: str | None = None,
    state_dir: str | None = None,
) -> list[list[str]]:
    """Return the argv commands that register + start the Clauster Windows service via Shawl.

    ``install-service windows --write`` runs these directly (from an elevated prompt); the
    ``windows`` kind of :func:`render_service_unit` renders the SAME commands as an inspectable
    ``.bat``. Shawl's ``add`` does the ``sc create``; ``sc config … start= auto`` + ``sc start``
    finish it. A ``"`` is illegal in a Windows path and would break the mirrored ``.bat``
    quoting, so **any interpolated path is rejected here** rather than run — the shawl,
    executable and working-dir paths, and every element of ``cmd_args`` (which carries the
    config path). Validating the same set the ``.bat`` renderer does is what keeps the two
    routes genuinely mirrored: while ``cfg`` was omitted here, a config path containing a
    ``"`` was accepted on this route and rejected by ``render_service_unit``, so the two
    "identical" forms disagreed on the same input.
    """
    exe, launch = _service_launch_command(python)
    cfg = config_path or "/etc/clauster/clauster.yml"
    wd = workdir or str(Path(cfg).expanduser().parent)
    cmd_args = [*launch, "run", "-c", cfg]
    shawl_exe = _managed_shawl_path(state_dir)
    for path in (shawl_exe, exe, wd, *cmd_args):
        _bat_quote_safe(path)  # validation only: raises on an illegal `"` in a path
    return [
        [shawl_exe, "add", "--name", "Clauster", "--cwd", wd, "--", exe, *cmd_args],
        ["sc", "config", "Clauster", "start=", "auto"],
        ["sc", "start", "Clauster"],
    ]
