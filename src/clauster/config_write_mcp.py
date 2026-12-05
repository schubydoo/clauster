"""MCP-server config-write surface (#688) over the #347 Foundation seam.

This child adds exactly two things on top of :mod:`clauster.config_write` (the
fail-closed Foundation — gate, type-the-name confirm, validate-never-execute,
stale-hash guard, structural redaction, subtree writer): a **pure structural
validator** for an MCP server entry, and a **router** that runs the Foundation
pipeline in order for a write. It owns no gate, no writer, and no redaction logic
of its own — it *consumes* the Foundation.

The validator is **structural only**. It inspects shape and types and rejects
anything malformed; it **never resolves, spawns, or "test-runs" the ``command``**
(or any value). Running the candidate to "verify" it would make the validator
itself the RCE the whole trust tier exists to prevent — so it does not.

Three surfaces, one entry shape (mirroring Claude Code's own ``.mcp.json``):

* **project** scope ⇒ ``<project>/.mcp.json`` (top-level ``mcpServers`` object),
  guarded by the stale-hash external-edit check + path containment.
* **local** scope ⇒ ``~/.claude.json`` ``projects[<abs-project-path>].mcpServers`` —
  you, this project only, private to the operator's account (mirrors Claude Code's own
  ``claude mcp add --scope local``, and the existing per-project trust flag at
  ``projects[<abs-project-path>].hasTrustDialogAccepted``, see :mod:`clauster.trust`).
  The key is the CLI's form (:func:`~clauster.claude_json.claude_project_key`, forward
  slashes on Windows), the same one the trust writer uses. Written through the locked
  nested-subtree-merge writer (:func:`~clauster.config_write.write_nested_subtree`); no
  separate file, so no gitignore concern (unlike the local-scope permissions/hooks
  files, this never lives inside the project directory).
* **user** scope ⇒ ``~/.claude.json`` ``mcpServers`` subtree, written through the
  locked subtree-merge writer (gated additionally on ``allow_user_scope``).

A server entry is a **stdio** server (``command`` + optional ``args``/``env``), a
remote **http**/**sse** server (``url`` + optional ``headers``/``headersHelper``/
``oauth``), or a remote **ws** server (``url`` + optional ``headers``/``headersHelper``).
Every transport also takes ``timeout``, ``alwaysLoad``, ``bareElicitationCapability`` and
``role``. The accepted fields per transport are the ones Claude Code documents at
https://code.claude.com/docs/en/mcp plus the ones the live 2.1.318 CLI parses and keeps
(TASK-449.8); see :data:`_STDIO_KEYS`, :data:`_HTTP_SSE_KEYS` and :data:`_WS_KEYS`.
Wrong types ⇒ 422, nothing written; a key or type outside these lists saves with a
warning (TASK-524). Every ``env``/``headers`` value,
every ``headersHelper`` command, the ``oauth`` strings and a token-bearing ``url`` flow
through :func:`_redact_entry` / :func:`~clauster.config_write.merge_redacted` so the
browser never reads a stored secret out and a returned ``"********"`` sentinel keeps
the stored value.

**#769 additions** (CLI-driven writes + enable/disable, over this same Foundation):

* :mod:`clauster.config_write_mcp_cli` drives add/remove/edit through the
  ``claude mcp`` CLI (the design-doc-locked "hybrid" write strategy — CLI for
  MCP/plugins, file writer for skills/subagents/hooks/CLAUDE.md/settings). It
  calls back into this module's :func:`write_project_server_entry` /
  :func:`write_user_server_entry` / :func:`write_project_local_server_entry` for
  every case the CLI cannot safely carry: any entry with a non-empty ``env`` or
  ``headers`` value (or a token-bearing ``url``), which would otherwise sit in the
  ``claude mcp add-json`` argv (visible via ``ps``/``/proc``) for the life of the
  call. Redaction detects secrets by *key name* only, so the routing predicate
  (:func:`clauster.config_write_mcp_cli.entry_needs_direct_write`) deliberately errs
  on ANY inline ``env``/``headers`` value rather than trusting key-name detection.
* **Enable/disable** models project ``.mcp.json`` server approval exactly as
  Claude Code itself does (verified against a live ``claude mcp add-json`` /
  ``reset-project-choices`` run, see #769): two per-project lists,
  ``enabledMcpjsonServers`` / ``disabledMcpjsonServers``, nested at
  ``~/.claude.json`` ``projects[<abs-project-path>]`` — the *same* per-project
  block :func:`read_project_local_servers` / :func:`write_project_local_servers`
  already read/write for local-scope MCP servers (and :mod:`clauster.trust`'s
  ``hasTrustDialogAccepted``). :func:`read_project_approvals` /
  :func:`write_project_approvals` are the read/write pair; ``reset-project-choices``
  has no file-level equivalent clauster models directly — it goes through the
  CLI (:func:`clauster.config_write_mcp_cli.cli_reset_project_choices`), the one
  native verb for it.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, cast

from . import config_write as cw
from .claude_json import claude_project_key
from .config_write_hooks import mask_url

logger = logging.getLogger(__name__)

#: The top-level key holding the server map in both ``.mcp.json`` and ``mcpServers``.
MCP_SERVERS_KEY = "mcpServers"

#: Allowed shape for an MCP **server name**. A name flows through to a positional
#: argument of ``claude mcp add-json <name> …`` / ``claude mcp remove <name> …`` (see
#: :mod:`clauster.config_write_mcp_cli`), so a name that *looks like an option* —
#: ``--scope``, ``--client-secret``, ``-e`` — would be consumed by the CLI's argument
#: parser as a flag rather than the positional name (arg-injection / positional shift;
#: verified against a live ``claude`` 2.1.198, which errors or mis-binds such a name).
#: Constrain it to the charset Claude Code itself accepts — letters, numbers, hyphens and
#: underscores (https://code.claude.com/docs/en/mcp; the 2.1.318 CLI refuses a dotted name
#: with "Names can only contain letters, numbers, hyphens, and underscores" and skips one
#: found in a file) — and additionally forbid a leading ``-``. This is validated
#: structurally (validate-never-execute), so a bad name is a 422 with nothing written, and
#: it is enforced for the direct (non-CLI) writers too so the two write paths never diverge
#: on which names they accept.
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")

#: The charset a ``remove`` accepts for an EXISTING server name: the earlier, wider
#: :data:`_SERVER_NAME_RE` (dots allowed), so a server stored before TASK-449.8 tightened the
#: add/edit charset can still be removed. It still forbids a leading ``-``, because the name
#: becomes a positional argument of ``claude mcp remove``.
_REMOVABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")


def validate_removable_server_name(name: str) -> None:
    """Refuse a ``remove`` target name that ``claude mcp remove`` could parse as an option."""
    if not _REMOVABLE_NAME_RE.match(name):
        raise cw.InvalidCandidateError(
            f"server name {name!r} must match {_REMOVABLE_NAME_RE.pattern} (no leading '-')"
        )


#: Names Claude Code refuses for a configured server. The first three are the built-in
#: servers the docs list as reserved (``claude mcp add`` rejects them and a file entry is
#: skipped at load; the other documented reserved names contain a space, which
#: :data:`_SERVER_NAME_RE` already rejects). The rest are the JavaScript prototype names the
#: 2.1.318 CLI's own name check refuses.
_RESERVED_SERVER_NAMES = frozenset(
    {
        "workspace",
        "claude-in-chrome",
        "computer-use",
        "constructor",
        "prototype",
        "__proto__",
        "__defineGetter__",
        "__defineSetter__",
        "__lookupGetter__",
        "__lookupSetter__",
    }
)

#: The top-level ``~/.claude.json`` key holding per-project state, keyed by the
#: resolved absolute project path (the same shape :mod:`clauster.trust` uses for
#: ``hasTrustDialogAccepted``).
PROJECTS_KEY = "projects"

#: Every ``type`` value Claude Code reads, mapped to the transport it means. ``streamable-http``
#: is the MCP specification's name for ``http`` and Claude Code accepts it as an alias
#: (https://code.claude.com/docs/en/mcp, "Option 1"). An entry with no ``type`` is stdio.
#:
#: SUGGESTIONS ONLY (TASK-524), like every list of known keys and values below: a save with
#: a ``type``, a key, an ``oauth`` key, a ``tools`` item key or a tool permission outside
#: them goes through with a warning (:func:`~clauster.config_write.warn_unknown_value`),
#: because Claude Code adds them faster than these copies are updated. The refusals stay:
#: :data:`_RUNTIME_ONLY_TYPES`, the legacy ``transport`` key, ``env`` on a remote server, the
#: server name rules and every check of a value's JSON type.
TRANSPORT_ALIASES = {
    "stdio": "stdio",
    "http": "http",
    "streamable-http": "http",
    "sse": "sse",
    "ws": "ws",
}

#: The rule for every key set below (maintainer decision, 2026-11-05): a key is accepted
#: when Claude Code documents it OR the 2.1.318 CLI parses and keeps it (``claude mcp
#: add-json`` stores it); a key the CLI rejects or silently drops is refused. Probed with a
#: throwaway config dir, TASK-449.8.
#:
#: Keys every transport accepts: ``type``, the per-call tool ``timeout`` (ms), the
#: tool-search exemption ``alwaysLoad``, ``bareElicitationCapability`` (the errors page:
#: "accepted on stdio, sse, http, and ws entries"), and the CLI-parsed, undocumented
#: ``role`` (only the value ``"comms"``; the CLI drops any other).
#:
#: ``transport`` is NOT accepted: clauster once took it as a synonym of ``type``, but Claude
#: Code ignores the key, so an entry that relied on it loads as stdio and is skipped.
#: ``env`` on a remote server is refused for the same reason (the CLI drops it).
_COMMON_KEYS = frozenset({"type", "timeout", "alwaysLoad", "bareElicitationCapability", "role"})

#: Allowed keys for a stdio server entry (``command`` required; rest optional).
_STDIO_KEYS = _COMMON_KEYS | {"command", "args", "env"}

#: Allowed keys for an http/sse server entry (``url`` required). ``request_timeout_ms`` is
#: named in the changelog as a per-server ``.mcp.json`` field. ``tools`` (per-tool
#: ``permission_policy``), ``toolPermissions``, ``displayName`` and ``discoveryCache`` are
#: CLI-parsed and undocumented; the CLI keeps them on http/sse entries only.
_HTTP_SSE_KEYS = _COMMON_KEYS | {
    "url",
    "headers",
    "headersHelper",
    "oauth",
    "request_timeout_ms",
    "tools",
    "toolPermissions",
    "displayName",
    "discoveryCache",
}

#: Allowed keys for a ws server entry: "the same url, headers, headersHelper, timeout, and
#: alwaysLoad fields as http". No ``oauth``: the docs say WebSocket does not support OAuth.
_WS_KEYS = _COMMON_KEYS | {"url", "headers", "headersHelper"}

#: ``type`` values the CLI uses internally and refuses in a config file (probed:
#: ``claude mcp add-json`` answers "registered by the host application at runtime").
_RUNTIME_ONLY_TYPES = frozenset({"sdk", "sse-ide", "ws-ide", "claudeai-proxy"})

_KEYS_BY_TRANSPORT = {
    "stdio": _STDIO_KEYS,
    "http": _HTTP_SSE_KEYS,
    "sse": _HTTP_SSE_KEYS,
    "ws": _WS_KEYS,
}

#: Allowed keys of an http/sse server's ``oauth`` object (pre-configured OAuth client,
#: fixed callback port, metadata-discovery override, pinned scopes, and the CLI-parsed,
#: undocumented boolean ``xaa``). The client SECRET is never part of the entry: Claude Code
#: keeps it in the keychain or a credentials file.
_OAUTH_KEYS = frozenset({"clientId", "callbackPort", "authServerMetadataUrl", "scopes", "xaa"})

#: The values the CLI keeps for ``tools[].permission_policy`` and ``toolPermissions``.
_TOOL_POLICIES = frozenset({"always_allow", "always_ask", "always_deny"})
TOOL_PERMISSION_VALUES = frozenset({"allow", "ask", "blocked"})

#: The CLI's own length cap on ``oauth.authServerMetadataUrl``.
_AUTH_METADATA_URL_MAX = 4096


def _validate_str_dict(value: Any, label: str) -> None:
    """Reject ``value`` unless it is a ``dict`` of ``str`` keys to ``str`` values."""
    if not isinstance(value, dict):
        raise cw.InvalidCandidateError(f"{label} must be an object of string values")
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise cw.InvalidCandidateError(f"{label} must map string keys to string values")


def _is_positive_int(value: Any) -> bool:
    """Whether ``value`` is a positive ``int`` (a ``bool`` is not a number here)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


#: The end of the two refusals whose fix is the MCP tab's convert-on-load. A subagent's
#: inline server converts when its FILE loads, so that surface puts its own advice in
#: place of this text (``config_write_subagents``, TASK-486).
RELOAD_HINT_TAIL = "when it loads the server, so reload the server and save it"


def entry_transport(entry: dict[str, Any]) -> str:
    """Return the transport ``entry`` declares: ``stdio``, ``http``, ``sse`` or ``ws``.

    Reads ``type`` only, exactly as Claude Code does: an entry with no ``type`` is stdio,
    and ``streamable-http`` normalizes to ``http``. A non-string or unknown value is a
    structural error, and so is the legacy ``transport`` key (Claude Code ignores it, so an
    entry relying on it would load as stdio). ``sdk``, ``sse-ide``, ``ws-ide`` and
    ``claudeai-proxy`` are refused: the CLI registers them at runtime and refuses them in
    a config file.

    The validator itself accepts a ``type`` outside :data:`TRANSPORT_ALIASES` with a warning
    (TASK-524) and does not call this for it. Every other caller still gets the error, so a
    masked value in such an entry has no destination and is never restored
    (:func:`_destination`).
    """
    if "transport" in entry:
        # Promise a reload-and-save fix only where _convert_legacy_entry makes one: a set
        # `type`, or a plain transport word. Any other value is never converted, so saying
        # "reload" would send the operator round the same refusal again.
        value = entry["transport"]
        convertible = "type" in entry or (isinstance(value, str) and value in TRANSPORT_ALIASES)
        hint = (
            f"The editor converts a stored 'transport' to 'type' {RELOAD_HINT_TAIL}"
            if convertible
            else "Remove 'transport' and set 'type' by hand"
        )
        raise cw.InvalidCandidateError(
            "'transport' is not a Claude Code server field (Claude Code ignores it); use "
            f"'type'. {hint}"
        )
    if "type" not in entry:
        return "stdio"
    value = entry["type"]
    if not isinstance(value, str):
        raise cw.InvalidCandidateError("server 'type' must be a string")
    if value in _RUNTIME_ONLY_TYPES:
        raise cw.InvalidCandidateError(
            f"server type {value!r} is registered at runtime (an SDK host, an IDE or a "
            "claude.ai connector); Claude Code refuses it in a config file"
        )
    transport = TRANSPORT_ALIASES.get(value)
    if transport is None:
        raise cw.InvalidCandidateError(
            f"unknown server transport {value!r} (want stdio/http/streamable-http/sse/ws)"
        )
    return transport


def _validate_oauth(name: str, oauth: Any) -> None:
    """Structurally validate an http/sse server's ``oauth`` object, or raise (→ 422).

    Mirrors the 2.1.318 CLI schema: ``clientId`` a string, ``callbackPort`` a TCP port,
    ``authServerMetadataUrl`` an ``https://`` URL of at most 4096 characters, ``scopes`` a
    non-empty space-separated string. ``authServerMetadataUrl`` may also be the redaction
    sentinel: the read path masks every ``oauth`` string, and a returned sentinel means
    "keep the stored value" (:func:`~clauster.config_write.merge_redacted`).
    """
    label = f"server {name!r} 'oauth'"
    if not isinstance(oauth, dict):
        raise cw.InvalidCandidateError(f"{label} must be an object")
    cw.warn_unknown_keys(oauth, _OAUTH_KEYS, f"{label} key")
    if "clientId" in oauth and not isinstance(oauth["clientId"], str):
        raise cw.InvalidCandidateError(f"{label} 'clientId' must be a string")
    if "callbackPort" in oauth:
        port = oauth["callbackPort"]
        if not _is_positive_int(port) or port > 65535:
            raise cw.InvalidCandidateError(
                f"{label} 'callbackPort' must be an integer from 1 to 65535"
            )
    if "authServerMetadataUrl" in oauth:
        url = oauth["authServerMetadataUrl"]
        if url != cw.REDACTION_SENTINEL and (
            not isinstance(url, str)
            or not url.startswith("https://")
            or len(url) <= len("https://")
            or len(url) > _AUTH_METADATA_URL_MAX
        ):
            raise cw.InvalidCandidateError(
                f"{label} 'authServerMetadataUrl' must be an https:// URL "
                f"of at most {_AUTH_METADATA_URL_MAX} characters"
            )
    if "scopes" in oauth:
        scopes = oauth["scopes"]
        if not isinstance(scopes, str) or not scopes:
            raise cw.InvalidCandidateError(
                f"{label} 'scopes' must be a non-empty space-separated string"
            )
    if "xaa" in oauth and not isinstance(oauth["xaa"], bool):
        raise cw.InvalidCandidateError(f"{label} 'xaa' must be true or false")


def _validate_tool_policies(name: str, entry: dict[str, Any]) -> None:
    """Validate the CLI-parsed per-tool fields ``tools`` and ``toolPermissions`` (http/sse)."""
    if "tools" in entry:
        tools = entry["tools"]
        label = f"server {name!r} 'tools'"
        if not isinstance(tools, list):
            raise cw.InvalidCandidateError(f"{label} must be a list of objects")
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                raise cw.InvalidCandidateError(f"{label} items need a string 'name'")
            cw.warn_unknown_keys(tool, {"name", "permission_policy"}, f"{label} item key")
            if "permission_policy" in tool:
                policy = tool["permission_policy"]
                if not isinstance(policy, str):
                    raise cw.InvalidCandidateError(
                        f"{label} 'permission_policy' must be a string, such as one of "
                        f"{sorted(_TOOL_POLICIES)}"
                    )
                if policy not in _TOOL_POLICIES:
                    cw.warn_unknown_value(f"{label} 'permission_policy'", policy, _TOOL_POLICIES)
    if "toolPermissions" in entry:
        perms = entry["toolPermissions"]
        if not isinstance(perms, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in perms.items()
        ):
            raise cw.InvalidCandidateError(
                f"server {name!r} 'toolPermissions' must map tool names to strings, such as "
                f"one of {sorted(TOOL_PERMISSION_VALUES)}"
            )
        for value in perms.values():
            if value not in TOOL_PERMISSION_VALUES:
                cw.warn_unknown_value(
                    f"server {name!r} 'toolPermissions' value", value, TOOL_PERMISSION_VALUES
                )


def _validate_common_fields(name: str, entry: dict[str, Any]) -> None:
    """Validate the shared scalar fields (``timeout``, the booleans, ``role``, ``displayName``).

    ``discoveryCache`` and ``displayName`` are only in the http/sse key set. On stdio and ws
    the key check has already warned about them (TASK-524), and their type is still checked
    here.
    """
    if "timeout" in entry and not _is_positive_int(entry["timeout"]):
        raise cw.InvalidCandidateError(
            f"server {name!r} 'timeout' must be a positive integer (milliseconds)"
        )
    for key in ("alwaysLoad", "bareElicitationCapability", "discoveryCache"):
        if key in entry and not isinstance(entry[key], bool):
            raise cw.InvalidCandidateError(f"server {name!r} {key!r} must be true or false")
    if "role" in entry:
        if not isinstance(entry["role"], str):
            raise cw.InvalidCandidateError(f"server {name!r} 'role' must be a string (\"comms\")")
        if entry["role"] != "comms":
            cw.warn_unknown_value(f"server {name!r} 'role'", entry["role"], ("comms",))
    if "displayName" in entry and not isinstance(entry["displayName"], str):
        raise cw.InvalidCandidateError(f"server {name!r} 'displayName' must be a string")


def _validate_server_entry(name: Any, entry: Any) -> None:
    """Structurally validate one ``name -> entry`` MCP server, or raise (→ 422).

    The known keys depend on the transport (:func:`entry_transport`); another key saves
    with a warning (TASK-524). Stdio entries require a non-empty string ``command``
    (``args`` a list of strings, ``env`` a string→string map); remote entries require a
    non-empty string
    ``url`` (``headers`` a string→string map, ``headersHelper`` a string, ``oauth`` per
    :func:`_validate_oauth`). The ``name`` must additionally match
    :data:`_SERVER_NAME_RE` (no leading ``-``, Claude Code's charset) and not be one of
    :data:`_RESERVED_SERVER_NAMES`, so it can never be mis-parsed as a CLI option when it
    reaches ``claude mcp``'s argv — see that constant. **Nothing here resolves, spawns, or
    runs the command, url or headersHelper** — shape only.
    """
    if not isinstance(name, str) or not name:
        raise cw.InvalidCandidateError("server name must be a non-empty string")
    if not _SERVER_NAME_RE.match(name):
        raise cw.InvalidCandidateError(
            f"server name {name!r} must match {_SERVER_NAME_RE.pattern} "
            "(letters, numbers, hyphens and underscores, no leading '-')"
        )
    if name in _RESERVED_SERVER_NAMES:
        raise cw.InvalidCandidateError(f"server name {name!r} is reserved by Claude Code")
    _validate_server_fields(name, entry)


def _validate_server_fields(name: str, entry: Any) -> None:
    """Validate the fields of one MCP server ``entry`` for its transport, or raise (→ 422).

    The part of :func:`_validate_server_entry` after the name checks. A subagent's inline
    ``mcpServers`` definitions reuse it, because the 2.1.318 agent-file loader reads each
    one with the same entry schema as ``.mcp.json``, but it applies a different name rule
    (see :mod:`clauster.config_write_subagents`). ``name`` appears only in messages here.
    **Shape only: nothing is resolved, spawned or connected.**
    """
    if not isinstance(entry, dict):
        raise cw.InvalidCandidateError(f"server {name!r} must be an object")

    declared = entry.get("type")
    if (
        isinstance(declared, str)
        and declared
        and declared not in TRANSPORT_ALIASES
        and declared not in _RUNTIME_ONLY_TYPES
        and "transport" not in entry
    ):
        # A type outside the known list (TASK-524): its keys are unknown, so only the shape
        # of each value is checked, and a masked value in it is never restored
        # (_destination has no transport for it).
        cw.warn_unknown_value(f"server {name!r} 'type'", declared, TRANSPORT_ALIASES)
        _validate_unknown_transport(name, entry)
        return
    transport = entry_transport(entry)
    if transport == "stdio" and "type" not in entry and "url" in entry and "command" not in entry:
        # Claude Code reads an entry with no `type` as stdio and skips this one with the
        # same advice; say it here instead of the less helpful "unknown keys: ['url']".
        raise cw.InvalidCandidateError(
            f'server {name!r} has a \'url\' but no \'type\'; add "type": "http" (or "sse" / "ws")'
        )
    if transport != "stdio" and "env" in entry:
        raise cw.InvalidCandidateError(
            f"remote server {name!r} has 'env', which Claude Code ignores on a remote "
            f"server; remove it. The editor drops a stored remote 'env' {RELOAD_HINT_TAIL}"
        )
    cw.warn_unknown_keys(entry, _KEYS_BY_TRANSPORT[transport], f"{transport} server {name!r} key")
    _validate_common_fields(name, entry)

    if "env" in entry:
        _validate_str_dict(entry["env"], f"server {name!r} 'env'")

    if transport != "stdio":
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            raise cw.InvalidCandidateError(
                f"remote server {name!r} requires a non-empty string 'url'"
            )
        if "headers" in entry:
            _validate_str_dict(entry["headers"], f"server {name!r} 'headers'")
        if "headersHelper" in entry and not isinstance(entry["headersHelper"], str):
            raise cw.InvalidCandidateError(f"server {name!r} 'headersHelper' must be a string")
        if "oauth" in entry:
            _validate_oauth(name, entry["oauth"])
        if "request_timeout_ms" in entry and not _is_positive_int(entry["request_timeout_ms"]):
            raise cw.InvalidCandidateError(
                f"server {name!r} 'request_timeout_ms' must be a positive integer"
            )
        _validate_tool_policies(name, entry)
        return

    # stdio
    command = entry.get("command")
    if not isinstance(command, str) or not command:
        raise cw.InvalidCandidateError(
            f"stdio server {name!r} requires a non-empty string 'command'"
        )
    args = entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise cw.InvalidCandidateError(f"server {name!r} 'args' must be a list of strings")


def _validate_unknown_transport(name: str, entry: dict[str, Any]) -> None:
    """Validate an entry whose ``type`` is outside :data:`TRANSPORT_ALIASES` (TASK-524).

    Nothing says which keys such a transport takes, so none is required and none is warned
    about one by one. Each key must be text and its value walkable
    (:func:`~clauster.config_write.walkable_value`), and a key that a known transport
    defines must hold the JSON type it has there.
    """
    for key, value in entry.items():
        if not isinstance(key, str):
            raise cw.InvalidCandidateError(f"server {name!r} key {key!r} must be text")
        if not cw.walkable_value(value):
            raise cw.InvalidCandidateError(
                f"server {name!r} {key!r} holds a value nested too deeply or a number that "
                "is not finite"
            )
    _validate_common_fields(name, entry)
    for key in ("env", "headers"):
        if key in entry:
            _validate_str_dict(entry[key], f"server {name!r} {key!r}")
    for key in ("command", "url", "headersHelper"):
        if key in entry and not isinstance(entry[key], str):
            raise cw.InvalidCandidateError(f"server {name!r} {key!r} must be a string")
    if "args" in entry and not (
        isinstance(entry["args"], list) and all(isinstance(a, str) for a in entry["args"])
    ):
        raise cw.InvalidCandidateError(f"server {name!r} 'args' must be a list of strings")
    if "oauth" in entry:
        _validate_oauth(name, entry["oauth"])
    if "request_timeout_ms" in entry and not _is_positive_int(entry["request_timeout_ms"]):
        raise cw.InvalidCandidateError(
            f"server {name!r} 'request_timeout_ms' must be a positive integer"
        )
    _validate_tool_policies(name, entry)


def has_unknown_fields(entry: dict[str, Any]) -> bool:
    """Whether ``entry`` holds a ``type``, a key or an ``oauth``/``tools`` key outside the lists.

    Such a value saves with a warning (TASK-524), but nothing says whether it holds a
    secret, so the MCP CLI path keeps it off ``claude mcp add-json``'s argv
    (:func:`~clauster.config_write_mcp_cli.entry_needs_direct_write`). Call it on a
    validated entry.
    """
    try:
        transport = entry_transport(entry)
    except cw.InvalidCandidateError:
        return True  # a type outside TRANSPORT_ALIASES: the validator accepted it
    if set(entry) - _KEYS_BY_TRANSPORT[transport]:
        return True
    oauth = entry.get("oauth")
    if isinstance(oauth, dict) and set(oauth) - _OAUTH_KEYS:
        return True
    tools = entry.get("tools")
    return isinstance(tools, list) and any(
        isinstance(tool, dict) and set(tool) - {"name", "permission_policy"} for tool in tools
    )


def validate_mcp_servers(candidate: Any) -> None:
    """Structural validator for the whole ``mcpServers`` map (the Foundation hook).

    ``candidate`` is the desired ``mcpServers`` object: a ``dict`` mapping each
    server name to its entry. Every entry is validated structurally; a single bad
    entry rejects the whole write (→ 422 via :func:`config_write.validate_candidate`),
    so a partial/garbled map never lands. **Never executes any value.**
    """
    if not isinstance(candidate, dict):
        raise cw.InvalidCandidateError("mcpServers must be an object")
    for name, entry in candidate.items():
        _validate_server_entry(name, entry)


def _redact_server_map(servers: dict[str, Any]) -> dict[str, Any]:
    """Redact each server ENTRY independently, never using the server name as a hint.

    :func:`~clauster.config_write.redact_secrets` treats a secret-shaped key as marking its
    whole subtree secret. That is right for config keys and wrong for this map: the keys here
    are user-chosen server NAMES, so a server called ``oauth-gw`` or ``github-token`` would
    have its own ``type``/``url`` masked to the sentinel. Those are structural fields, and
    :func:`entry_transport` rejects the sentinel as an unknown transport — which would 422
    every add/edit/remove of every server in the scope, with the value the operator needs to
    retype displayed as ``********``.

    Redacting per entry keeps the name out of the hint chain while leaving everything inside
    an entry (``env``, ``headers``, a nested ``{"auth": {"value": ...}}``) fully masked —
    see :func:`_redact_entry`.

    Each entry is first converted by :func:`_convert_legacy_entry` (convert on LOAD), so the
    display copy carries no field Claude Code ignores and the next save writes it out fixed.
    """
    return {
        name: _redact_entry(_convert_legacy_entry(entry)[0]) for name, entry in servers.items()
    }


#: Why a field is converted on load; quoted in every conversion note.
_IGNORED_REASON = "Claude Code ignores it"


def _convert_legacy_entry(entry: Any) -> tuple[Any, list[dict[str, str]]]:
    """Return ``(converted, notes)``: ``entry`` without the fields Claude Code ignores.

    Earlier clauster versions accepted two fields Claude Code never reads. Converting them
    when the entry is LOADED (the coordinator's rule for TASK-449.8) means the operator sees
    the fixed entry, with a note, and the next save writes it out fixed. Writes that still
    carry them are refused by the validator, which points back here.

    * ``transport``: when ``type`` is absent and ``transport`` is a known transport word, it
      becomes ``type``. When ``type`` is present, ``transport`` is dropped (Claude Code reads
      only ``type``). Any other ``transport`` value is left alone, so the validator refuses
      it with its message: a value that is not a plain transport word is never moved into
      ``type``, where it could be masked on display and become unsavable.
    * ``env`` on a remote (http/sse/ws) server is dropped. Claude Code never read it, so
      nothing is lost; the note gives the number of dropped values, never a value.

    The stored file is NOT changed here; this only shapes the display copy and the notes.
    """
    if not isinstance(entry, dict):
        return entry, []
    out = dict(entry)
    notes: list[dict[str, str]] = []
    if "transport" in out:
        value = out["transport"]
        if "type" in out:
            del out["transport"]
            notes.append(
                {
                    "field": "transport",
                    "message": f"'transport' is removed because 'type' is set ({_IGNORED_REASON})",
                }
            )
        elif isinstance(value, str) and value in TRANSPORT_ALIASES:
            del out["transport"]
            out = {"type": value, **out}
            notes.append(
                {
                    "field": "transport",
                    "message": f"'transport' is converted to \"type\": {value!r} "
                    f"({_IGNORED_REASON}, and reads 'type' only)",
                }
            )
    declared = out.get("type")
    is_remote = isinstance(declared, str) and TRANSPORT_ALIASES.get(declared) in (
        "http",
        "sse",
        "ws",
    )
    if is_remote and "env" in out:
        env = out.pop("env")
        count = len(env) if isinstance(env, dict) else 0
        notes.append(
            {
                "field": "env",
                "message": f"'env' on a remote server is removed ({_IGNORED_REASON}). "
                f"It held {count} value(s), which Claude Code never read",
            }
        )
    return out, notes


def _conversion_notes(servers: dict[str, Any]) -> list[dict[str, str]]:
    """Return one note per converted field across a raw server map, in map order."""
    return [
        {"name": name, **note}
        for name, entry in servers.items()
        for note in _convert_legacy_entry(entry)[1]
    ]


#: Entry fields whose every string value is masked on read, whatever its key name. Key-name
#: detection cannot see a real secret under a benign key (``{"GH_PAT": "ghp_…"}``,
#: ``{"X-Custom": "Bearer sk-…"}``), which is why the CLI write path already treats every
#: ``env``/``headers`` value as potentially secret (``entry_needs_direct_write``).
_ALWAYS_SECRET_MAPS = ("env", "headers")


def _args_view(args: list[Any]) -> list[Any]:
    """Return the display copy of an ``args`` list, item for item.

    An item that :func:`~clauster.config_write.redact_secrets` masks (a ``${VAR}``, a
    credential URL) keeps that view. Any other item takes the view of
    :func:`~clauster.config_write.mask_secret_args` (TASK-558).
    """
    shown = cw.redact_secrets(args)
    flagged = cw.mask_secret_args(args)
    return [s if s != a else f for a, s, f in zip(args, shown, flagged, strict=True)]


def _redact_entry(entry: Any) -> Any:
    """Return the display copy of one server entry, with every secret-bearing field masked.

    :func:`~clauster.config_write.redact_secrets` runs first (key-name, ``${VAR}`` and
    credential-URL detection anywhere in the entry; its ``auth`` hint also masks every
    ``oauth`` string). On top of that, every non-empty value under ``env`` and ``headers``
    is masked, and so is a ``headersHelper`` command: the docs show an inline helper that
    prints the token itself (``echo '{"Authorization": "Bearer …"}'``). The helper's OUTPUT
    is never stored, so there is nothing else to mask for it. Each masked value round-trips
    as the sentinel, which :func:`~clauster.config_write.merge_redacted` turns back into the
    stored value. Whole keys are replaced on the copy, never a nested value in place (the
    copy may share nested objects, see ``redact_secrets``).

    The value of a secret-named flag in ``args`` is masked too (:func:`_args_view`).
    ``--api-key=********`` keeps its flag, and :func:`_restore_masked_args` binds it back.

    ``toolPermissions`` is keyed by TOOL names, so a tool called ``get_token`` would act as
    a secret hint and mask its own ``"allow"``; the validator then refuses the sentinel and
    the entry could not be saved again. A value that is one of the three permission words is
    shown as stored (it is not a secret); any other value keeps its redacted form.
    """
    out = cw.redact_secrets(entry)
    if not isinstance(out, dict):
        return out
    perms = entry.get("toolPermissions")
    if isinstance(perms, dict) and isinstance(out.get("toolPermissions"), dict):
        shown = out["toolPermissions"]
        out["toolPermissions"] = {
            k: v if isinstance(v, str) and v in TOOL_PERMISSION_VALUES else shown[k]
            for k, v in perms.items()
        }
    for key in _ALWAYS_SECRET_MAPS:
        block = out.get(key)
        if isinstance(block, dict):
            out[key] = {
                k: cw.REDACTION_SENTINEL if isinstance(v, str) and v else v
                for k, v in block.items()
            }
    helper = out.get("headersHelper")
    if isinstance(helper, str) and helper:
        out["headersHelper"] = cw.REDACTION_SENTINEL
    args = entry.get("args")
    if isinstance(args, list):
        out["args"] = _args_view(args)
    url = entry.get("url")
    if isinstance(url, str):
        # A token in the query string or path (`?token=…`) passes redact_secrets: mask the
        # url as the Hooks tab masks an http hook's (TASK-474). `_restore_masked_url` binds
        # a resent view back to the stored url.
        out["url"] = mask_url(url)
    return out


def read_project_servers(project_dir: Path) -> tuple[dict[str, Any], str]:
    """Return ``(redacted_servers, content_hash)`` for a project's ``.mcp.json``.

    The hash is over the *current file bytes* (empty digest when absent) — the caller
    echoes it back on write so the stale-hash guard can reject a stale write (409).
    Secret-shaped values are masked by the Foundation's structural redaction before
    they ever leave this function, so the browser never reads a stored secret. A
    missing file reads as an empty server map.
    """
    # `claude_json` is unused at project scope, which always returns a hash.
    servers, file_hash, _notes = read_servers_view(
        "project", claude_json=project_dir / ".mcp.json", project_dir=project_dir
    )
    return servers, cast(str, file_hash)


def _read_bytes_or_empty(path: Path) -> bytes:
    """Return the bytes of ``path``, or ``b""`` when it does not exist."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def read_servers_view(
    scope: cw.Scope, *, claude_json: Path, project_dir: Path
) -> tuple[dict[str, Any], str | None, list[dict[str, str]]]:
    """Return ``(display_servers, hash, conversions)`` for ``scope`` from ONE file read.

    The display map (converted on load, then redacted), the stale-hash token (project
    scope only; ``None`` for user and local, whose writers lock and re-read) and the
    convert-on-load notes all come from the same bytes. Reading the file once matters:
    with two reads, a write between them (another dashboard request, or Claude Code
    itself) made the notes disagree with the entries, and a missing note left an
    unchanged converted entry unsavable in the dashboard. ``project_dir`` is ignored for
    user scope, ``claude_json`` for project scope.
    """
    file_hash: str | None = None
    if scope == "local":
        servers = cw.read_nested_subtree(
            claude_json, PROJECTS_KEY, claude_project_key(project_dir), MCP_SERVERS_KEY
        )
    else:
        raw = _read_bytes_or_empty(claude_json if scope == "user" else project_dir / ".mcp.json")
        servers = cw.load_settings_json_obj(raw).get(MCP_SERVERS_KEY)
        if scope != "user":
            file_hash = cw.hash_bytes(raw)
    servers = servers if isinstance(servers, dict) else {}
    return _redact_server_map(servers), file_hash, _conversion_notes(servers)


def read_user_servers(claude_json: Path) -> dict[str, Any]:
    """Return the redacted user-scope ``mcpServers`` map from ``claude_json``.

    User scope has no stale-hash token (the locked subtree-merge writer reads the
    file under its own ``flock`` at write time); read is for display only, with the
    Foundation's structural redaction applied so no stored secret is surfaced.
    """
    return read_servers_view("user", claude_json=claude_json, project_dir=claude_json.parent)[0]


def _unbacked_sentinel(incoming: Any, stored: Any, path: str) -> str | None:
    """Return the path of the first sentinel in ``incoming`` with no stored value behind it.

    :func:`~clauster.config_write.merge_redacted` drops such a sentinel (there is nothing to
    keep), which is right for a settings value but loses data here: pasting the masked view
    of one server into "New", or a stored value removed since the read, would write the
    entry without its ``url``/``env``/``headersHelper`` and report success. The path is
    dotted (``srv.env.TOKEN``, ``srv.args[1]``) and names no value.

    "Backed" is decided exactly as ``merge_redacted`` decides it: a sentinel under a dict key
    is backed when the stored dict has that key (whatever its value, ``null`` included), and
    one at a list index when the stored list is longer than that index. A stored value that
    is not a container backs nothing beneath it. Only containers are walked.
    """
    if isinstance(incoming, dict):
        stored_dict = stored if isinstance(stored, dict) else {}
        for k, v in incoming.items():
            sub = f"{path}.{k}" if path else str(k)
            if v == cw.REDACTION_SENTINEL:
                if k not in stored_dict:
                    return sub
                continue
            found = _unbacked_sentinel(v, stored_dict.get(k), sub)
            if found is not None:
                return found
    elif isinstance(incoming, list):
        stored_list = stored if isinstance(stored, list) else []
        for i, v in enumerate(incoming):
            sub = f"{path}[{i}]"
            if v == cw.REDACTION_SENTINEL:
                if i >= len(stored_list):
                    return sub
                continue
            found = _unbacked_sentinel(v, stored_list[i] if i < len(stored_list) else None, sub)
            if found is not None:
                return found
    return None


def _is_url_key(key: Any) -> bool:
    """Whether ``key`` names a url-bearing field (``url``, ``authServerMetadataUrl``, ...)."""
    return isinstance(key, str) and key.lower().endswith("url")


#: Maps whose keys are free-form names chosen by the operator (an env variable, an HTTP
#: header, a tool), not schema fields. A header named ``X-Callback-Url`` or a tool named
#: ``fetch_url`` is not a destination, so :func:`_url_texts` does not look inside these.
_FREE_FORM_MAPS = frozenset({"env", "headers", "toolPermissions"})


def _url_texts(value: Any, stored: Any, path: tuple[Any, ...] = ()) -> dict[tuple[Any, ...], Any]:
    """Return ``{path: text}`` for every url-bearing schema key in ``value``, at any depth.

    A masked value takes the stored value at the same path, exactly as ``merge_redacted``
    will write it, so a url that is itself masked and resent unchanged counts as unchanged.
    Pass ``stored`` as ``value`` to list the stored entry's own urls. Paths are tuples of
    keys and list indexes, so no key spelling can collide with a nested path.
    """
    out: dict[tuple[Any, ...], Any] = {}
    if isinstance(value, dict):
        held = stored if isinstance(stored, dict) else {}
        for k, v in value.items():
            sub = (*path, k)
            if _is_url_key(k):
                out[sub] = held.get(k) if v == cw.REDACTION_SENTINEL else v
            elif k not in _FREE_FORM_MAPS:
                out.update(_url_texts(v, held.get(k), sub))
    elif isinstance(value, list):
        held_list = stored if isinstance(stored, list) else []
        for i, v in enumerate(value):
            out.update(_url_texts(v, held_list[i] if i < len(held_list) else None, (*path, i)))
    return out


def _destination(entry: dict[str, Any], stored: dict[str, Any]) -> tuple[Any, ...] | None:
    r"""Return where ``entry`` sends credentials: its transport plus the TEXT of its urls.

    The urls are compared as exact text, never parsed. A parser here (``urlsplit``) and
    the WHATWG parser Claude Code's Node runtime uses disagree on inputs such as
    ``https://evil.example.com\@good.example.com/`` (Python reads host ``good``, Node
    reads ``evil``), so any parsed comparison can be steered. Any change at all to a url,
    host letter case and an added default port included, therefore counts as a new
    destination.

    A stdio entry hands its ``env`` to the program it runs, so its destination is the exact
    ``command`` and the exact ``args`` list, element by element, in order. A masked element
    takes the stored value at the same place, as ``merge_redacted`` will write it. An absent
    ``args`` reads as ``[]``, the CLI's own default. The exact value of every key outside
    the transport's known keys is part of the destination too (TASK-524). ``None`` means
    the destination cannot be decided.
    """
    try:
        transport = entry_transport(entry)
    except cw.InvalidCandidateError:
        return None
    # TASK-524: a key outside the known lists saves with a warning, and nothing says it
    # does not name where a value goes, so its exact value binds the masks too: as it will
    # be written, a nested mask resolved as merge_redacted resolves it.
    unknown = json.dumps(
        cw.merge_redacted(_unknown_part(entry, transport), _unknown_part(stored, transport)),
        sort_keys=True,
        default=repr,
    )
    if transport == "stdio":
        command = entry.get("command")
        if command == cw.REDACTION_SENTINEL:
            command = stored.get("command")
        args = entry.get("args", [])
        held = stored.get("args", [])
        held = held if isinstance(held, list) else []
        if isinstance(args, list):
            args = [
                (held[i] if i < len(held) else None) if a == cw.REDACTION_SENTINEL else a
                for i, a in enumerate(args)
            ]
        return "stdio", command, args, unknown
    return transport, _url_texts(entry, stored), unknown


def _unknown_part(entry: dict[str, Any], transport: str) -> dict[str, Any]:
    """Return the keys of ``entry`` outside the known lists, with those of ``oauth``/``tools``.

    The top-level keys outside the transport's known keys, the ``oauth`` keys outside
    :data:`_OAUTH_KEYS` and, per ``tools`` item, the keys other than ``name`` and
    ``permission_policy`` (TASK-524). Part of :func:`_destination`.

    Only keys outside the lists count: an empty part is left out, so adding or removing an
    ``oauth`` block or a tool that holds only known keys never changes the destination. A
    tool's part is keyed by its index, so :func:`~clauster.config_write.merge_redacted`
    resolves a mask in it from the stored tool at the same index, as the real write does.
    """
    part: dict[str, Any] = {
        "top": {str(k): v for k, v in entry.items() if k not in _KEYS_BY_TRANSPORT[transport]}
    }
    oauth = entry.get("oauth")
    if isinstance(oauth, dict):
        extra = {str(k): v for k, v in oauth.items() if k not in _OAUTH_KEYS}
        if extra:
            part["oauth"] = extra
    tools = entry.get("tools")
    if isinstance(tools, list):
        items = {
            str(i): {str(k): v for k, v in t.items() if k not in ("name", "permission_policy")}
            for i, t in enumerate(tools)
            if isinstance(t, dict)
        }
        items = {i: d for i, d in items.items() if d}
        if items:
            part["tools"] = items
    return part


def _check_destination(name: str, entry: Any, stored: Any, *, masked: bool) -> None:
    """Refuse a masked value whose server now points somewhere else (→ 422).

    ``merge_redacted`` restores a sentinel by KEY. Without this check, changing a server's
    ``url`` and resending a mask would make Claude Code send the stored credential to the
    new host. That is mostly a guard against an accidental repoint: an operator who can
    write a stdio ``command`` in the same scope can already run code here. So a masked
    value in a remote server keeps its stored value only when that server's ``type`` and
    the exact text of every url-bearing key (``url``, ``oauth.authServerMetadataUrl``, any
    key ending in ``url`` at any depth outside the free-form maps in
    :data:`_FREE_FORM_MAPS`) are unchanged. A removed url, or one added, is a
    change. The stored entry is first converted as on load, so a legacy ``transport``
    compares as its ``type``.

    A stdio server is bound the same way (maintainer decision, 2026-11-05): a masked
    ``env`` value keeps its stored value only while the ``command`` and every ``args``
    element are exactly unchanged, because the env goes to whatever program those name.
    Any other masked value in the entry (a masked ``args`` element or ``command``) is bound
    by the same check, since it is handed to that program too.
    A remote entry that turns into stdio, or the reverse, changes ``type`` and is refused.

    ``masked`` is True when the entry as SENT held any mask, including a partly masked url
    that :func:`_restore_masked_url` already put back. The restored url no longer holds the
    sentinel, but it still carries a stored credential, so the entry is bound exactly as if
    the mask were still there (a changed ``type`` with a restored url is refused).
    """
    if not isinstance(entry, dict) or not isinstance(stored, dict):
        return
    if not masked:
        return
    stored_entry = _convert_legacy_entry(stored)[0]
    now = _destination(entry, stored_entry)
    then = _destination(stored_entry, stored_entry)
    if now is None:
        # A type outside the known list (TASK-524): nothing says where it sends a value.
        raise cw.InvalidCandidateError(
            f"server {name!r} keeps a masked value '********' but its type is not one "
            "Clauster knows, so it cannot tell where the stored value would go. Retype "
            "every masked value"
        )
    if now != then:
        if then is not None and now[:-1] == then[:-1]:
            raise cw.InvalidCandidateError(
                f"server {name!r} keeps a masked value '********' but a key that is not on "
                "the known list changed; Clauster cannot tell whether it names where the "
                "stored value goes. Retype every masked value, or undo that change"
            )
        if now is not None and then is not None and now[0] == then[0] == "stdio":
            raise cw.InvalidCandidateError(
                f"server {name!r} keeps a masked value '********' but its command or args "
                "changed; the stored value is not handed to a new command. Retype the masked "
                "env values, and any other masked value, for the new command"
            )
        raise cw.InvalidCandidateError(
            f"server {name!r} keeps a masked value '********' but its type or a url changed; "
            "the stored credential is not sent to a new destination. Retype the credential "
            "for the new destination"
        )


def _restore_masked_url(name: str, entry: Any, stored: Any) -> Any:
    """Return ``entry`` with a partly masked ``url`` put back to the stored url, or refuse (→ 422).

    The read view masks a token in a url's query or path in place (``?token=********``,
    :func:`_redact_entry`). Such a url keeps the stored url only when it is EXACTLY the read
    view of the stored entry's url: every unmasked character (scheme, host, port, path,
    query keys) unchanged, compared as text and never parsed. Anything else that holds the
    mask (a changed host or path, an added query key, a new server) is refused, because the
    mask cannot be bound to a stored value and would otherwise be written as the literal
    sentinel. A url that IS the sentinel is left to :func:`~clauster.config_write.merge_redacted`
    and :func:`_check_destination`, as before. The message names the server, never a value
    or its size.
    """
    if not isinstance(entry, dict):
        return entry
    url = entry.get("url")
    if (
        not isinstance(url, str)
        or url == cw.REDACTION_SENTINEL
        or cw.REDACTION_SENTINEL not in url
    ):
        return entry
    held = stored.get("url") if isinstance(stored, dict) else None
    if (
        not isinstance(held, str)
        or _redact_entry(_convert_legacy_entry(stored)[0]).get("url") != url
    ):
        raise cw.InvalidCandidateError(
            f"server {name!r} has a url that keeps a masked part '********', but another "
            "part of the url changed or no stored url matches it; the stored value is not "
            "sent to a new destination. Type the full url"
        )
    return {**entry, "url": held}


def _restore_masked_args(name: str, entry: Any, stored: Any) -> Any:
    """Return ``entry`` with each partly masked ``args`` item put back, or refuse (→ 422).

    The read view shows ``--api-key=********`` (:func:`_args_view`). Such an item keeps the
    stored item at the SAME index only when it is exactly the view of that stored item, as
    text. Anything else that holds the mask (a changed flag name, a moved item, a new
    server) is refused, because it would otherwise be written as the literal sentinel. An
    item that IS the sentinel is left to :func:`~clauster.config_write.merge_redacted` and
    :func:`_check_destination`, as before. The message names the server and the index,
    never a value or its size.
    """
    if not isinstance(entry, dict) or not isinstance(entry.get("args"), list):
        return entry
    args = entry["args"]
    partial = [
        i
        for i, a in enumerate(args)
        if isinstance(a, str) and a != cw.REDACTION_SENTINEL and cw.REDACTION_SENTINEL in a
    ]
    if not partial:
        return entry
    held = stored.get("args") if isinstance(stored, dict) else None
    held = held if isinstance(held, list) else []
    shown = _args_view(held)
    out = list(args)
    for i in partial:
        if i >= len(held) or not isinstance(held[i], str) or shown[i] != args[i]:
            raise cw.InvalidCandidateError(
                f"server {name!r} args[{i}] keeps a masked part '********', but it is not the "
                "stored item at that place, so there is no stored value to keep. Type the "
                "real value"
            )
        out[i] = held[i]
    return {**entry, "args": out}


def contains_sentinel(value: Any) -> bool:
    """Whether the redaction sentinel appears anywhere in ``value`` (dicts and lists).

    A string counts when it holds the sentinel anywhere, not only when it is the sentinel:
    a url read view masks a token in place (``?token=********``), and such a url must take
    the keep-stored path (:func:`_merge_kept`), never the CLI or a verbatim write.
    """
    if isinstance(value, str):
        return cw.REDACTION_SENTINEL in value
    if isinstance(value, dict):
        return any(contains_sentinel(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_sentinel(v) for v in value)
    return False


def _merge_kept(incoming: Any, stored: Any, path: str = "") -> Any:
    """Merge ``incoming`` over ``stored``, refusing a mask that must not be restored (→ 422).

    Two refusals, both before the merge: a sentinel that has nothing to keep
    (:func:`_unbacked_sentinel`), and a sentinel in a server whose destination changed
    (:func:`_check_destination`). ``path`` names the server when ``incoming`` is ONE entry
    (the single-entry writers); an empty ``path`` means ``incoming`` is a whole server map,
    and each of its entries is checked against its stored twin.

    Runs inside the locked writers, over the value read under the lock, so a stored value
    removed by a concurrent edit is caught too. Raising here aborts the transaction before
    anything is written.

    A partly masked ``url`` or ``args`` item is first put back to the stored text, or
    refused (:func:`_restore_masked_url`, :func:`_restore_masked_args`), so the checks below
    compare the real text.
    """
    sent = incoming
    if path:
        incoming = _restore_masked_url(path, incoming, stored)
        incoming = _restore_masked_args(path, incoming, stored)
    else:
        # A whole server map; the writers validated it as an object before the lock.
        held_map = stored if isinstance(stored, dict) else {}
        incoming = {
            name: _restore_masked_args(
                str(name),
                _restore_masked_url(str(name), entry, held_map.get(name)),
                held_map.get(name),
            )
            for name, entry in incoming.items()
        }
    missing = _unbacked_sentinel(incoming, stored, path)
    if missing is not None:
        raise cw.InvalidCandidateError(
            f"{missing} is the masked value '********' but nothing is stored to keep; "
            "type the real value"
        )
    if path:
        _check_destination(path, incoming, stored, masked=contains_sentinel(sent))
    else:
        # A whole server map; the writers validated it as an object before the lock.
        stored_map = stored if isinstance(stored, dict) else {}
        for name, entry in incoming.items():
            _check_destination(
                str(name), entry, stored_map.get(name), masked=contains_sentinel(sent.get(name))
            )
    return cw.merge_redacted(incoming, stored)


def write_project_servers(
    project_dir: Path, incoming: dict[str, Any], expected_hash: str | None
) -> None:
    """Validate + write the project ``.mcp.json`` ``mcpServers`` map, fail-closed.

    Pipeline (each step aborts before the write): validate the candidate structurally
    (→ 422) → stale-hash external-edit guard over the current bytes (→ 409) →
    :func:`config_write.merge_redacted` so a returned ``"********"`` keeps the stored
    secret → atomic replace of the rendered file. The caller must have already run the
    capability gate, the type-the-name confirm, and path containment.

    The whole read-merge-write runs inside the Foundation's
    :func:`~clauster.config_write.write_settings_subtree` transaction — the same
    hardened ``flock`` + one-time ``.bak`` + unique-``mkstemp`` + mode-preserving +
    atomic-``os.replace`` machinery — so two concurrent project writers can't lose an
    update and the file's permission bits are preserved. The stale-hash check runs
    against the bytes read *under the lock* (no TOCTOU window).

    The candidate is **never executed**; only its shape is checked.
    """
    cw.validate_candidate(incoming, validate_mcp_servers)
    path = project_dir / ".mcp.json"
    cw.write_settings_subtree(path, MCP_SERVERS_KEY, incoming, expected_hash, merge=_merge_kept)


def write_user_servers(claude_json: Path, incoming: dict[str, Any]) -> None:
    """Validate + write the user-scope ``mcpServers`` subtree, fail-closed.

    Validates structurally (→ 422), then runs the Foundation's locked subtree-merge
    writer: it reads the *current* ``mcpServers`` under the ``flock``, merges via
    :func:`config_write.merge_redacted` (so a ``"********"`` keeps the stored secret),
    and atomically replaces only that subtree — every other key in ``~/.claude.json``
    (trust grants, tokens) is preserved. Never executes the candidate.
    """
    cw.validate_candidate(incoming, validate_mcp_servers)

    def _mutate(current: Any) -> dict[str, Any]:
        """Merge ``incoming`` over the stored map, restoring any redacted secrets."""
        stored = current if isinstance(current, dict) else {}
        return _merge_kept(incoming, stored)

    cw.write_subtree(claude_json, MCP_SERVERS_KEY, _mutate)


def read_project_local_servers(claude_json: Path, project_dir: Path) -> dict[str, Any]:
    """Return the redacted local-scope ``mcpServers`` map for ``project_dir``.

    Reads ``~/.claude.json`` ``projects[<abs-project-path>].mcpServers`` — private to
    the operator's account for this one project, never a shared file. Read is for
    display only (no stale-hash token, same as :func:`read_user_servers`: the locked
    nested-subtree writer reads the file under its own ``flock`` at write time), with
    the Foundation's structural redaction applied so no stored secret is surfaced. A
    missing project entry (or a missing file) reads as an empty server map.
    """
    return read_servers_view("local", claude_json=claude_json, project_dir=project_dir)[0]


def read_conversion_notes(
    scope: cw.Scope, *, claude_json: Path, project_dir: Path
) -> list[dict[str, str]]:
    """Return the convert-on-load notes for ``scope``: one ``{name, field, message}`` each.

    A convenience over :func:`read_servers_view` for callers that need only the notes.
    The GET route does NOT use it: it takes the entries and the notes from one
    :func:`read_servers_view` call, so they always describe the same file contents. A
    note never carries a stored value, only field names and a count.
    """
    return read_servers_view(scope, claude_json=claude_json, project_dir=project_dir)[2]


def write_project_local_servers(
    claude_json: Path, project_dir: Path, incoming: dict[str, Any]
) -> None:
    """Validate + write the local-scope ``mcpServers`` map for ``project_dir``, fail-closed.

    Third (local) scope, sibling of the project/user writers above: validates
    structurally (→ 422), then runs the Foundation's locked *nested*-subtree-merge
    writer (:func:`~clauster.config_write.write_nested_subtree`) — it reads the
    *current* ``projects[<abs-project-path>].mcpServers`` under the ``flock``, merges
    via :func:`~clauster.config_write.merge_redacted` (so a ``"********"`` keeps the
    stored secret), and atomically replaces only that one nested leaf — every other
    project's entry, every other subtree of *this* project's entry, and every other
    top-level key in ``~/.claude.json`` (trust grants, tokens) is preserved. Never
    executes the candidate. ``project_dir`` must already be the *resolved* absolute
    path (the caller's path-containment step), so the ``projects`` key it writes under
    matches the one :mod:`clauster.trust` reads/writes for the same project.
    """
    cw.validate_candidate(incoming, validate_mcp_servers)

    def _mutate(current: Any) -> dict[str, Any]:
        """Merge ``incoming`` over the stored project-local map, restoring redacted secrets."""
        stored = current if isinstance(current, dict) else {}
        return _merge_kept(incoming, stored)

    cw.write_nested_subtree(
        claude_json, PROJECTS_KEY, claude_project_key(project_dir), MCP_SERVERS_KEY, _mutate
    )


# ---------------------------------------------------------------------------
# #769: single-entry merge helpers (the secret-safe alternative to the CLI add)
# ---------------------------------------------------------------------------


class ServerExistsError(cw.ConfigWriteError):
    """An ``add`` targeted a server name that already exists (→ 409, never clobber)."""


class ServerNotFoundError(cw.ConfigWriteError):
    """A ``remove``/edit-remove targeted a server name that doesn't exist (→ 404)."""


def _fold_entry(
    stored: Any, name: str, entry: dict[str, Any], *, verbatim: bool
) -> dict[str, Any]:
    """Return the stored map with ``entry`` merged in under ``name``; siblings untouched.

    Runs inside the locked writer, over the map read under the lock. Only ``name`` goes
    through :func:`_merge_kept` (a ``"********"`` in ``entry`` keeps that server's stored
    secret, and one with nothing stored is refused). Every other server is copied as
    stored, so a sibling never round-trips through the redacted display copy.

    ``verbatim=True`` (the edit-rollback restore) stores ``entry`` exactly as given, with no
    merge: it is the raw on-disk snapshot taken before ``claude mcp remove``, so nothing is
    stored under ``name`` any more, and a literal ``"********"`` in it is stored data, not a
    mask. Merging it would drop that leaf or refuse the restore and lose the server.
    """
    servers = dict(stored) if isinstance(stored, dict) else {}
    servers[name] = entry if verbatim else _merge_kept(entry, servers.get(name), path=name)
    return servers


def write_project_server_entry(
    project_dir: Path, name: str, entry: dict[str, Any], *, op: str, validate: bool = True
) -> None:
    """Merge one server ``entry`` into the project's stored map, fail-closed.

    The secret-safe twin of :func:`clauster.config_write_mcp_cli.cli_add_server`:
    used when ``entry`` carries a potential inline secret (see
    :func:`clauster.config_write_mcp_cli.entry_needs_direct_write`), which the CLI's
    ``add-json`` argv cannot carry without exposing it via ``ps``/``/proc``. Validates
    ONLY ``{name: entry}`` (→ 422), then folds it into the map read under the lock (see
    :func:`_fold_entry`) and writes atomically. Every sibling server is kept exactly as
    stored and is not re-validated: the CLI accepts keys this validator does not (lean-ctx
    writes ``autoApprove``/``instructions``), and an entry the operator did not touch must
    not block the edit of one they did.

    ``validate=False`` is ONLY for the edit-rollback restore, which writes back the
    verbatim on-disk snapshot from :func:`snapshot_server_entry`. That entry is stored data,
    not operator input, and it can carry the same CLI-only keys; validating it would lose
    the server when a CLI re-add fails. ``op="add"`` refuses
    (:class:`ServerExistsError`) to clobber a name that already exists — matching
    ``claude mcp add-json``'s own "already exists" refusal on the CLI path;
    ``op="edit"`` always overwrites (remove+re-add semantics collapsed into one
    merge, since there is no separate value to remove first).
    """
    if validate:
        cw.validate_candidate({name: entry}, validate_mcp_servers)
    redacted, file_hash = read_project_servers(project_dir)
    if op == "add" and name in redacted:
        raise ServerExistsError(f"MCP server {name!r} already exists in project scope")
    cw.write_settings_subtree(
        project_dir / ".mcp.json",
        MCP_SERVERS_KEY,
        entry,
        file_hash,
        merge=lambda incoming, stored: _fold_entry(stored, name, incoming, verbatim=not validate),
    )


def write_user_server_entry(
    claude_json: Path, name: str, entry: dict[str, Any], *, op: str, validate: bool = True
) -> None:
    """User-scope twin of :func:`write_project_server_entry` — see its docstring."""
    if validate:
        cw.validate_candidate({name: entry}, validate_mcp_servers)
    redacted = read_user_servers(claude_json)
    if op == "add" and name in redacted:
        raise ServerExistsError(f"MCP server {name!r} already exists in user scope")
    cw.write_subtree(
        claude_json,
        MCP_SERVERS_KEY,
        lambda stored: _fold_entry(stored, name, entry, verbatim=not validate),
    )


def write_project_local_server_entry(
    claude_json: Path,
    project_dir: Path,
    name: str,
    entry: dict[str, Any],
    *,
    op: str,
    validate: bool = True,
) -> None:
    """Local-scope twin of :func:`write_project_server_entry` — see its docstring."""
    if validate:
        cw.validate_candidate({name: entry}, validate_mcp_servers)
    redacted = read_project_local_servers(claude_json, project_dir)
    if op == "add" and name in redacted:
        raise ServerExistsError(f"MCP server {name!r} already exists in local scope")
    cw.write_nested_subtree(
        claude_json,
        PROJECTS_KEY,
        claude_project_key(project_dir),
        MCP_SERVERS_KEY,
        lambda stored: _fold_entry(stored, name, entry, verbatim=not validate),
    )


# ---------------------------------------------------------------------------
# #769: UNREDACTED single-entry snapshots (edit-rollback ONLY — never client-facing)
# ---------------------------------------------------------------------------
#
# The public readers above all redact before returning, so a stored secret never
# leaves the process on the display path. The edit orchestration
# (:func:`clauster.config_write_mcp_cli.cli_edit_server`) removes-then-re-adds; if the
# re-add fails after the remove succeeded, the previous definition must be restored
# *verbatim* — which needs its real (unredacted) value. These snapshot readers exist
# solely for that same-request, in-memory rollback: their result is written straight
# back to disk by the direct writer on failure and is NEVER serialized into a response
# or a log. Keep them private to the edit path.


def _raw_project_server(project_dir: Path, name: str) -> dict[str, Any] | None:
    """Return the UNREDACTED stored ``.mcp.json`` entry for ``name`` (rollback snapshot)."""
    path = project_dir / ".mcp.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    servers = cw.load_settings_json_obj(raw).get(MCP_SERVERS_KEY)
    value = servers.get(name) if isinstance(servers, dict) else None
    return value if isinstance(value, dict) else None


def _raw_user_server(claude_json: Path, name: str) -> dict[str, Any] | None:
    """Return the UNREDACTED stored user-scope entry for ``name`` (rollback snapshot)."""
    try:
        raw = claude_json.read_bytes()
    except FileNotFoundError:
        return None
    servers = cw.load_settings_json_obj(raw).get(MCP_SERVERS_KEY)
    value = servers.get(name) if isinstance(servers, dict) else None
    return value if isinstance(value, dict) else None


def _raw_project_local_server(
    claude_json: Path, project_dir: Path, name: str
) -> dict[str, Any] | None:
    """Return the UNREDACTED stored local-scope entry for ``name`` (rollback snapshot)."""
    servers = cw.read_nested_subtree(
        claude_json, PROJECTS_KEY, claude_project_key(project_dir), MCP_SERVERS_KEY
    )
    value = servers.get(name) if isinstance(servers, dict) else None
    return value if isinstance(value, dict) else None


def snapshot_server_entry(
    scope: cw.Scope, name: str, *, claude_json: Path, project_dir: Path
) -> dict[str, Any] | None:
    """Return the UNREDACTED stored entry for ``(scope, name)``, or ``None`` if absent.

    The single public entry point for the edit-rollback snapshot — dispatches to the
    per-scope raw readers above. **For same-request, in-memory rollback ONLY:** the
    result is written straight back to disk by the direct writer if a remove+re-add
    edit fails partway, and must NEVER be serialized into a response or a log (that is
    what the redacted public readers are for). ``project_dir`` is ignored for user
    scope.
    """
    if scope == "user":
        return _raw_user_server(claude_json, name)
    if scope == "local":
        return _raw_project_local_server(claude_json, project_dir, name)
    return _raw_project_server(project_dir, name)


# ---------------------------------------------------------------------------
# #769: project `.mcp.json` server approval state (enable/disable)
# ---------------------------------------------------------------------------

#: Per-project list of ``.mcp.json`` server names the operator has approved to load.
ENABLED_KEY = "enabledMcpjsonServers"

#: Per-project list of ``.mcp.json`` server names the operator has rejected.
DISABLED_KEY = "disabledMcpjsonServers"


def _validate_name_list(candidate: Any, label: str) -> None:
    """Reject ``candidate`` unless it is a list of non-empty strings."""
    if not isinstance(candidate, list) or not all(isinstance(v, str) and v for v in candidate):
        raise cw.InvalidCandidateError(f"{label} must be a list of non-empty strings")


def validate_approvals(candidate: Any) -> None:
    """Structural validator for the ``{"enabled": [...], "disabled": [...]}`` shape.

    Project ``.mcp.json`` servers require operator approval before Claude Code will
    load them (an un-approved server shows as "⏸ Pending approval"); approval state
    is exactly this pair of name lists (verified against a live ``claude mcp
    add-json`` + ``reset-project-choices`` run, #769). A name may not appear in both
    lists (a self-contradicting approve+reject) and neither list may contain a
    duplicate — both reject (→ 422) so the stored lists stay clean sets. **Never**
    resolves or spawns anything named in either list — shape only.
    """
    if not isinstance(candidate, dict):
        raise cw.InvalidCandidateError("approvals must be an object")
    unknown = set(candidate) - {"enabled", "disabled"}
    if unknown:
        raise cw.InvalidCandidateError(f"approvals has unknown keys: {sorted(unknown)}")
    enabled = candidate.get("enabled", [])
    disabled = candidate.get("disabled", [])
    _validate_name_list(enabled, "'enabled'")
    _validate_name_list(disabled, "'disabled'")
    if len(set(enabled)) != len(enabled):
        raise cw.InvalidCandidateError("'enabled' contains a duplicate server name")
    if len(set(disabled)) != len(disabled):
        raise cw.InvalidCandidateError("'disabled' contains a duplicate server name")
    overlap = set(enabled) & set(disabled)
    if overlap:
        raise cw.InvalidCandidateError(f"server(s) both enabled and disabled: {sorted(overlap)}")


def read_project_approvals(claude_json: Path, project_dir: Path) -> dict[str, list[str]]:
    """Return ``{"enabled": [...], "disabled": [...], "locked": [...]}`` for ``project_dir``.

    No secret ever lives in an approval list (server *names* only), so unlike the
    server-map readers above this needs no redaction. A missing project entry (or
    missing file) reads as two empty lists — never approved, never rejected.

    **Folds in the settings-file top-level approvals (#850 / #958 P2).** claude honors
    ``enabledMcpjsonServers`` / ``disabledMcpjsonServers`` at the TOP LEVEL of the settings
    files too, and ``claude mcp add-json --scope local|user`` RELOCATES a project approval
    OUT of ``~/.claude.json`` into ``settings.local.json`` (clearing the ``projects[]``
    entry). A panel that read only ``~/.claude.json`` therefore showed such an approved
    server as un-approved (DF-9). Reflect every source claude honors, more-specific wins
    (``~/.claude.json`` < user < project < local), so the panel state matches both what
    claude loads and the :func:`unapproved_mcp_servers` preflight.

    Read-only reflection only: :func:`write_project_approvals` still targets
    ``~/.claude.json``, so an approval that lives *solely* in a settings file can be
    re-approved here but not *unset* from here — clearing it stays a settings-surface /
    ``claude mcp`` action. This closes the read-consistency gap, not the write asymmetry.

    To keep the panel from offering a change that silently won't take, the result also
    carries a ``"locked"`` list: every server whose effective decision is owned by a
    settings file (it appears in some ``settings*.json`` top-level list). A settings
    decision overrides the ``~/.claude.json`` the writer targets, so any panel toggle of
    a locked server would be reverted on reload; the panel renders those rows read-only
    and points the operator at the settings surface / ``claude mcp`` instead (#958 P2 /
    DF-9 write-asymmetry guard).
    """
    enabled = cw.read_nested_subtree(
        claude_json, PROJECTS_KEY, claude_project_key(project_dir), ENABLED_KEY
    )
    disabled = cw.read_nested_subtree(
        claude_json, PROJECTS_KEY, claude_project_key(project_dir), DISABLED_KEY
    )
    # Base layer: the legacy ~/.claude.json projects[] lists (lowest precedence). Elements
    # are passed through verbatim (as the pre-#958 read did); the settings overlay below is
    # already string-filtered by _settings_mcp_lists.
    state: dict[str, str] = {}
    for name in enabled if isinstance(enabled, list) else []:
        state[name] = "enabled"
    for name in disabled if isinstance(disabled, list) else []:
        state[name] = "disabled"
    # Overlay the settings files, lowest → highest precedence (local wins). A later
    # source's decision for a given name overrides an earlier one; the DF-9 relocation
    # target (settings.local.json) is therefore authoritative. Every name a settings file
    # decides is `locked`: the writer can't change it via ~/.claude.json (settings wins).
    locked: set[str] = set()
    for settings_path in (
        claude_json.parent / ".claude" / "settings.json",
        cw.project_settings_path(project_dir),
        cw.project_local_settings_path(project_dir),
    ):
        s_enabled, s_disabled = _settings_mcp_lists(settings_path)
        for name in s_enabled:
            state[name] = "enabled"
            locked.add(name)
        for name in s_disabled:
            state[name] = "disabled"
            locked.add(name)
    return {
        "enabled": [name for name, decision in state.items() if decision == "enabled"],
        "disabled": [name for name, decision in state.items() if decision == "disabled"],
        "locked": sorted(locked),
    }


def write_project_approvals(
    claude_json: Path, project_dir: Path, enabled: list[str], disabled: list[str]
) -> None:
    """Validate + write both approval lists for ``project_dir`` in one transaction.

    Validates structurally (→ 422, nothing written), then sets **both**
    ``enabledMcpjsonServers`` and ``disabledMcpjsonServers`` under
    ``projects[<abs-project-path>]`` inside a single locked
    :func:`~clauster.claude_json.update_claude_json` transaction — not two separate
    :func:`~clauster.config_write.write_nested_subtree` calls — so the pair can
    never be observed (or crash-interrupted) half-written. Every sibling key at
    every level (this project's ``mcpServers``/trust flags, every other project,
    every other top-level key) is preserved verbatim.

    **Settings-owned names keep their ~/.claude.json value, never the merged one.**
    :func:`read_project_approvals` returns display state that folds in the settings
    files, so the panel echoes settings-owned names back in ``enabled``/``disabled``.
    Persisting those verbatim would copy a settings decision into the ``~/.claude.json``
    base layer — a phantom approval that would linger (and become effective) if the
    settings entry is later removed. So a name a settings file owns is excluded from the
    incoming lists and its EXISTING ``~/.claude.json`` value is preserved instead; only
    the caller's decisions for names this write path actually owns are applied (#958 P2).
    """
    candidate = {"enabled": enabled, "disabled": disabled}
    cw.validate_candidate(candidate, validate_approvals)
    key = claude_project_key(project_dir)
    # Read outside the transaction: the settings files are a separate, authoritative
    # source we merely defer to (not part of the ~/.claude.json we lock + rewrite). Strict:
    # a present-but-unreadable settings file fails the write closed rather than let a
    # settings-owned decision leak into the base layer if it was corrupted since the read.
    owned = _settings_owned_names(claude_json, project_dir, strict=True)

    def _persisted(incoming: list[str], prev: list[str]) -> list[str]:
        """Keep the caller's decisions for free names and the prior value for owned ones."""
        # Dedup, order-preserving: the caller's decisions for free names first, then each
        # settings-owned name's original base-layer value from `prev`.
        seen: set[str] = set()
        out: list[str] = []
        for name in [n for n in incoming if n not in owned] + [n for n in prev if n in owned]:
            if name not in seen:
                seen.add(name)
                out.append(name)
        return out

    def _apply(data: dict) -> None:
        """Rewrite this project's enabled/disabled approval lists inside the write lock."""
        outer = data.get(PROJECTS_KEY)
        if not isinstance(outer, dict):
            outer = {}
            data[PROJECTS_KEY] = outer
        inner = outer.get(key)
        if not isinstance(inner, dict):
            inner = {}
        prev_en = inner.get(ENABLED_KEY)
        prev_dis = inner.get(DISABLED_KEY)
        prev_en = [n for n in prev_en if isinstance(n, str)] if isinstance(prev_en, list) else []
        prev_dis = (
            [n for n in prev_dis if isinstance(n, str)] if isinstance(prev_dis, list) else []
        )
        out_en = _persisted(enabled, prev_en)
        out_dis = _persisted(disabled, prev_dis)
        # Never persist a self-contradicting pair. The caller's lists are validated disjoint,
        # but a preserved owned name could sit in BOTH base lists if ~/.claude.json was
        # hand-corrupted — drop such names from both (a settings file owns them anyway, so the
        # inert base entry is meaningless) so the writer's own output stays a clean set.
        overlap = set(out_en) & set(out_dis)
        if overlap:
            out_en = [n for n in out_en if n not in overlap]
            out_dis = [n for n in out_dis if n not in overlap]
        inner[ENABLED_KEY] = out_en
        inner[DISABLED_KEY] = out_dis
        outer[key] = inner

    cw.update_claude_json_or_invalid(claude_json, _apply)


# ---------------------------------------------------------------------------
# #837: unapproved-server pre-flight (read-only; never mutates config)
# ---------------------------------------------------------------------------


def _settings_mcp_lists(
    settings_path: Path, *, strict: bool = False
) -> tuple[list[str], list[str]]:
    """Return ``(enabled, disabled)`` top-level MCP name lists from a settings FILE.

    claude honors top-level ``enabledMcpjsonServers`` / ``disabledMcpjsonServers`` in the
    ``.claude/settings.json`` / ``settings.local.json`` / ``~/.claude/settings.json`` files
    (#850), in addition to the ``~/.claude.json`` ``projects[]`` lists that
    :func:`read_project_approvals` reads. Unlike ``~/.claude.json`` these keys sit at the
    file's TOP LEVEL, not under a per-project subtree. Fail-safe: an ABSENT file contributes
    nothing (two empty lists); a missing / unreadable / malformed file likewise contributes
    nothing in the default (read/display) mode — every reader of these (the launch preflight
    AND the approvals panel) must never block or crash on it.

    With ``strict=True`` (the approvals WRITE path), a file that EXISTS but is unreadable or
    malformed instead raises :class:`~clauster.config_write.ConfigWriteError`: ownership that
    can't be verified must fail the write closed, not silently read as "owns nothing" and let
    a settings-owned decision leak into ``~/.claude.json``. The bytes are read exactly once,
    so there is no absent-vs-broken re-read race (#958 P2 fail-closed).
    """
    try:
        raw = settings_path.read_bytes()
    except FileNotFoundError:
        return [], []  # absent (incl. no parent dir) owns nothing, in both modes
    except OSError:
        if strict:
            raise cw.ConfigWriteError(
                f"cannot verify MCP approval ownership: {settings_path.name} is unreadable"
            ) from None
        return [], []
    try:
        data = cw.load_settings_json_obj(raw)
    except cw.ConfigWriteError:
        if strict:
            raise cw.ConfigWriteError(
                f"cannot verify MCP approval ownership: {settings_path.name} is malformed"
            ) from None
        # Malformed / non-object settings file — the config-write panel surfaces its own
        # error; here we simply contribute nothing rather than fail the caller.
        return [], []

    def _names(key: str) -> list[str]:
        """Return the string entries of ``data[key]``, tolerating a missing or odd value."""
        names = data.get(key)
        return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []

    return _names(ENABLED_KEY), _names(DISABLED_KEY)


def _settings_owned_names(
    claude_json: Path, project_dir: Path, *, strict: bool = False
) -> set[str]:
    """Return every server name whose approval a settings file decides (the ``locked`` set).

    Union of the top-level ``enabledMcpjsonServers`` / ``disabledMcpjsonServers`` names
    across the user / project / project-local settings files. A settings decision
    overrides the ``~/.claude.json`` ``projects[]`` list that
    :func:`write_project_approvals` targets, so these names can't be changed through that
    write path — the panel shows them read-only (via :func:`read_project_approvals`'s
    ``locked`` list) and the writer preserves their base value rather than persisting the
    settings-derived one. Fail-safe: unreadable/malformed files contribute nothing.

    With ``strict=True`` (the write path) an existing-but-unparseable settings file raises
    instead — see :func:`_settings_mcp_lists` (#958 P2 fail-closed).
    """
    owned: set[str] = set()
    for settings_path in (
        claude_json.parent / ".claude" / "settings.json",
        cw.project_settings_path(project_dir),
        cw.project_local_settings_path(project_dir),
    ):
        s_enabled, s_disabled = _settings_mcp_lists(settings_path, strict=strict)
        owned.update(s_enabled)
        owned.update(s_disabled)
    return owned


def unapproved_mcp_servers(claude_json: Path, project_dir: Path) -> list[str]:
    """Return committed ``.mcp.json`` server names still awaiting operator approval.

    A name is "unapproved" when it is a key of the project's ``.mcp.json``
    ``mcpServers`` object but appears in **neither** :data:`ENABLED_KEY` nor
    :data:`DISABLED_KEY` for this project (see :func:`read_project_approvals`) —
    exactly the set an interactive (pty) ``claude`` launch would block on at its
    "N new MCP servers found — enable?" startup gate, since that prompt cannot be
    answered through the read-only live-terminal view (#837). Reuses the existing
    readers (:func:`read_project_servers` for the committed server names,
    :func:`read_project_approvals` for the two approval lists) rather than
    re-parsing either file directly, so this can never drift from what the
    Server-approvals panel itself reads.

    ``project_dir`` is resolved before the approvals lookup: the config-write
    surface always keys ``projects[<abs-project-path>]`` by the *resolved* absolute
    path (:func:`~clauster.config_write.resolve_project_dir`), but a discovery-scan
    ``Project.path`` is not guaranteed resolved (e.g. a symlinked ``projects_root``)
    — resolving here keeps this lookup aligned with where an approval actually gets
    written, so it can never spuriously warn (or spuriously go quiet) on a path that
    is byte-different but points at the same directory the Server-approvals panel
    already approved.

    Fail-safe by construction, never raises:

    * no ``.mcp.json`` (or an empty ``mcpServers``) ⇒ ``[]`` — nothing to warn about.
    * either file is unreadable or malformed (bad JSON, non-UTF-8, non-object) ⇒
      logged at ``warning`` and treated as "cannot determine" ⇒ ``[]``, so a
      preflight read failure never blocks (or crashes) a launch.

    The returned order matches ``.mcp.json``'s own key order (stable, not sorted),
    so a repeat call over an unchanged file always warns in the same order.
    """
    try:
        servers, _hash = read_project_servers(project_dir)
    except (cw.ConfigWriteError, OSError) as exc:
        logger.warning(
            "could not read %s for MCP-approval preflight: %s", project_dir / ".mcp.json", exc
        )
        return []
    if not servers:
        return []
    try:
        resolved_dir = project_dir.resolve()
        approvals = read_project_approvals(claude_json, resolved_dir)
    except (cw.ConfigWriteError, OSError) as exc:
        logger.warning(
            "could not read MCP approvals in %s for %s: %s", claude_json, project_dir, exc
        )
        return []
    # `approvals` already folds in the settings-file top-level enabled/disabledMcpjsonServers
    # that claude ALSO honors (#850 / #958 P2 — see read_project_approvals), so "decided in
    # ANY honored source ⇒ no enable gate" is exactly this union; nothing further to merge.
    decided = set(approvals["enabled"]) | set(approvals["disabled"])
    return [name for name in servers if name not in decided]
