"""Foundation plumbing for the code-executing config-write trust tier (#347/#687).

This is the **shared seam** the child surfaces (MCP servers #688, permission rules
#689, hooks #690, skills #691) build on; it ships **no concrete writer endpoint of
its own**. Everything here is fail-closed by construction:

* :func:`require_capability` — the route-level 404 gate. Capability off ⇒ 404; a
  user-scope request with ``allow_user_scope`` off ⇒ 404 (a disabled capability is
  *invisible*, exactly like the reaper UI). Use 404, never 403. ``local`` scope is
  gated identically to ``project`` scope (no extra opt-in): like project scope it is
  confined to a single project directory, so it does not carry the account-wide blast
  radius that justifies the separate ``allow_user_scope`` gate (#766 scope decision).
* :func:`expected_confirm_token` / :func:`require_confirm` — the per-write
  type-the-name confirm. The server re-derives the expected token (the literal
  resolved project name for project scope, the same name suffixed with
  :data:`LOCAL_SCOPE_SUFFIX` for local scope, or the literal ``USER SCOPE`` for user
  scope) and rejects a mismatch with 400 **before any validation or I/O**, so a CSRF /
  accidental-click write is structurally impossible. Local scope gets its own,
  distinct token so a confirm typed for a project-scope write can never be replayed
  to confirm a local-scope write on the same project (or vice versa).
* :func:`resolve_project_dir` — path containment for project-scope writes (resolve,
  reject ``..``/symlink escape) before touching disk.
* :func:`validate_candidate` — the validate-never-execute seam. Validation is
  *structural only* — never spawn/resolve/run the edited content (that would turn the
  validator itself into the RCE). A bad shape raises :class:`InvalidCandidateError`
  (→ 422), nothing written.
* :func:`guard_unchanged` — the stale-hash external-edit guard for project-file
  writes (→ 409 :class:`StaleConfigWriteError`).
* :func:`redact_secrets` / :func:`merge_redacted` — the structural-redaction read
  path. Secret-shaped values are emitted as a masked sentinel from the start (never
  assembled into the response); a write that sends the sentinel back is a no-op for
  that key (keep-stored).
* :func:`write_subtree` — the writer primitive: locked read → merge **only** the
  named subtree → atomic replace of ``~/.claude.json``, reusing the hardened
  :mod:`clauster.claude_json` machinery (never a whole-file browser blob).

The gate ordering the children must follow (each step aborts before the write)::

    route → capability flag (404 if off)
          → scope flag (404 if user-scope and allow_user_scope off)
          → auth (already global)
          → type-the-name confirm (400 on mismatch)
          → VALIDATE candidate content (reject → 422, nothing written)
          → external-edit / stale-hash guard (409 if changed under us)
          → lock + merge + atomic write
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import fnmatch
import hashlib
import json
import logging
import math
import re
import sys
import traceback
from collections.abc import Callable, Iterable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple

import yaml
from fastapi import HTTPException
from yaml.composer import ComposerError
from yaml.parser import ParserError
from yaml.scanner import ScannerError

from .claude_json import (
    ClaudeJsonNotFinite,
    ClaudeJsonUnparseable,
    locked_replace_json_file,
    update_claude_json,
)
from .config import ClausterConfig
from .discovery import is_valid_project_name
from .redact import redact_secrets as _known_token_shapes

_log = logging.getLogger("clauster.config_write")

Scope = Literal["project", "user", "local"]

#: The literal token the UI shows (and the caller must retype) for a user-scope write.
#: Not a credential — it is a fixed, public type-the-name confirm string the user reads
#: off the screen and retypes, so the hardcoded-password lint is a false positive here.
USER_SCOPE_TOKEN = "USER SCOPE"  # noqa: S105 - public confirm literal, not a secret

#: Suffix appended to the project name to build the **local**-scope confirm token
#: (e.g. ``"myproject (local)"``). Deliberately distinct from the plain project name
#: (the project-scope token) so a confirm typed for one scope can never be replayed to
#: confirm a write in the other scope on the same project.
LOCAL_SCOPE_SUFFIX = " (local)"

#: The masked sentinel emitted in place of any secret-shaped value. A write that sends
#: it back is treated as "keep the stored value" (a no-op merge for that key).
REDACTION_SENTINEL = "********"

# Secret-shaped value detection (structural redaction). A value is masked when EITHER
# its KEY looks credential-shaped (the vocabulary below) OR its VALUE looks like
# credential material: a ``${...}`` interpolation or a token-bearing URL scheme (e.g.
# ``slack://TOKEN@host``). There is **no value-entropy check** — a real secret stored
# under a benign key (``{"DEPLOY_KEY": "AKIA…"}``) is NOT detected here, so redaction
# alone must never be relied on to decide whether a value is safe to place in argv (see
# ``config_write_mcp_cli.entry_needs_direct_write``, which errs on any env/headers value
# instead). This is deliberately conservative — over-masking a non-secret only forces the
# caller to resend it; under-masking would leak. Keys are matched case-insensitively.
# The ``auth`` alternative excludes ONLY the benign ``author``/``authors`` field via a
# negative lookahead (``(?!ors?\b)``) rather than an enumerated suffix list: every other
# credential-shaped ``auth`` key still masks — ``auth``, ``authn``, ``authorization``,
# ``auth_key``/``authHeader``/``auth_cookie`` (``_``/camelCase joins), ``AUTH_TOKEN`` — while a
# bare ``auth`` substring no longer over-matches ``author`` and redacts a real name/email
# (#958/DF-4). An enumerated ``auth(?:...)?\b`` list looked tighter but silently under-masked
# every compound ``auth`` key (``\b`` does not fire before ``_`` or a camelCase boundary).
_SECRET_KEY_RE = re.compile(
    r"(?:token|secret|password|passwd|api[-_]?key|apikey|"
    r"auth(?!ors?\b)|credential|bearer)",
    re.IGNORECASE,
)


def _interp_spans(value: str) -> Iterator[tuple[int, int]]:
    r"""Yield the ``(start, end)`` of each ``${…}`` interpolation with a non-empty body.

    The linear replacement for a ``\\$\\{[^}]+\\}`` regex, which is **quadratic** on hostile
    input (CodeQL ``py/polynomial-redos``). ``[^}]+`` stops only at ``}`` or end-of-string,
    so on a value made of many ``${`` and no ``}`` the engine consumes to the end at EVERY
    starting position: measured 0.03s at 16 KB rising to 2.1s at 128 KB, i.e. ~2 minutes at
    1 MB. Values reach here unbounded from a project's ``.claude/settings.json``, which
    arrives with a cloned repository, so the length is not ours to trust.

    A possessive ``[^}]++`` is NOT the fix — it removes the backtracking but the scan still
    restarts at every ``${``, so it stays quadratic (measured: 0.82s at 128 KB, only a ~2.5x
    smaller constant). Narrowing the class to ``[^{}]`` or ``[^}$]`` would make it linear,
    but both stop matching bodies the old pattern matched (``${a{b}``, ``${A$B}``) — and
    under-masking is the one direction a redaction helper must never fail in.

    So the scan is done by hand instead, matching the regex exactly: each match runs from a
    ``${`` to the FIRST following ``}``, and requires at least one character between them
    (``${}`` is not a match, which is what ``[^}]+`` means). Each index only moves forward,
    so the whole walk is O(n).
    """
    i, n = 0, len(value)
    while i < n:
        start = value.find("${", i)
        if start == -1:
            return
        close = value.find("}", start + 2)
        if close == -1:
            return
        if close > start + 2:
            yield start, close + 1
            i = close + 1
        else:
            # `${}` — no body, so the regex would not match here either. Resume after the
            # opener: a match cannot start at the `{` or the `}` in between.
            i = start + 2


def _has_interp(value: str) -> bool:
    """Whether ``value`` contains a ``${…}`` interpolation (see :func:`_interp_spans`)."""
    return next(_interp_spans(value), None) is not None


def _mask_interps(body: str, sentinel: str) -> str:
    """Replace every ``${…}`` in ``body`` with ``sentinel`` (see :func:`_interp_spans`)."""
    out: list[str] = []
    prev = 0
    for start, end in _interp_spans(body):
        out.append(body[prev:start])
        out.append(sentinel)
        prev = end
    if not out:
        return body
    out.append(body[prev:])
    return "".join(out)


_SECRETISH_URL_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://[^/@\s]+@", re.IGNORECASE)
# A `key: value` / `key = value` line (the shape of a settings.json-adjacent config
# line, a frontmatter field, or a shell-style env assignment) — used to mask the value
# side of a secret-shaped key in free text that has no JSON/dict structure to recurse.
# Greedy `.*` with the trailing whitespace split off in Python, NOT the natural-looking
# `(?P<value>\S.*?)(?P<trail>\s*)$`. That form is quadratic: the lazy `.*?` grows one
# character at a time while the greedy `\s*` re-scans the run behind it, so a line like
# `token: a` + 32 KB of spaces + `b` took 2.1s, and 64 KB took 8.6s (x4 per doubling).
# `redact_secret_lines` strips the line ending before matching, so the body holds no
# newline and greedy `.*` + `$` is unambiguous — one pass, no backtracking.
_KV_LINE_RE = re.compile(r"^(?P<prefix>\s*[\w.\-]+\s*[:=]\s*)(?P<rest>\S.*)$")


def _split_kv_line(body: str) -> tuple[str, str] | None:
    r"""Return ``(prefix, trail)`` for a ``key: value`` line, or ``None``.

    The linear replacement for the old three-group regex (see :data:`_KV_LINE_RE`).
    ``trail`` is the run of trailing whitespace the old ``(?P<trail>\\s*)$`` captured,
    recovered here with ``rstrip`` so the caller can rebuild the line byte-for-byte.
    """
    kv = _KV_LINE_RE.match(body)
    if kv is None:
        return None
    rest = kv.group("rest")
    value = rest.rstrip()
    return kv.group("prefix"), rest[len(value) :]


def _list_item_end(body: str) -> int:
    """Return where the text of ``body`` starts after its indent and any ``- `` list markers.

    A YAML list item (``- token: x``, ``- - token: x``) holds a ``key: value`` after its
    markers. Scanned by hand, each index moving forward once, so a long run of markers or
    spaces costs one pass.
    """
    i, n = 0, len(body)
    while i < n and body[i] in " \t":
        i += 1
    while i + 1 < n and body[i] == "-" and body[i + 1] in " \t":
        i += 2
        while i < n and body[i] in " \t":
            i += 1
    return i


#: A key in a flow collection (``{API_KEY: x}``, ``{"token": "x"}``, ``[token: x]``): after
#: the ``{``, ``[`` or ``,`` that opens the pair, an optionally quoted key and its ``:``. The
#: value follows.
_FLOW_KEY_RE = re.compile(r"[{\[,][ \t]*(?P<q>[\"']?)(?P<key>[\w.\-]+)(?P=q)[ \t]*:[ \t]*")
#: Where a flow collection may start, or a pair continue on a line of its own.
_FLOW_START_RE = re.compile(r"[{\[,]")
#: Where a plain flow value ends: the next ``,``, ``}`` or ``]``.
_FLOW_END_RE = re.compile(r"[,}\]]")


#: How a secret value goes on past its line (:func:`redact_secret_lines`): ``_RUNS_ON`` is
#: a block, flow or open quoted value, and ``_PLAIN`` is a plain value that YAML can fold
#: onto the next lines.
_RUNS_ON = ""
_PLAIN = "plain"


def _quoted_end(body: str, begin: int) -> int | None:
    """Return the index after the quoted flow value at ``body[begin]``, or None if unclosed.

    A double-quoted value skips each backslash escape, and a single-quoted value reads
    ``''`` as one quote, as YAML does. One pass from ``begin``, with no regex, so the
    cost stays linear for any input.
    """
    quote = body[begin]
    i = begin + 1
    while i < len(body):
        char = body[i]
        if quote == '"' and char == "\\":
            i += 2
            continue
        if char == quote:
            if quote == "'" and body[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return None


def _mask_flow_pairs(body: str) -> tuple[str, bool]:
    """Return ``body`` with the value of each secret-keyed flow-collection pair masked.

    A line such as ``env: {API_KEY: sk-x, MODE: fast}`` has a benign key at its start, so
    the ``key: value`` check does not mask it. Each pair after the first ``{``, ``[`` or
    ``,`` (a pair can continue a flow mapping from the line above) whose key looks
    secret-shaped (:data:`_SECRET_KEY_RE`) has its value replaced with the sentinel: a
    quoted value up to its closing quote, a plain one up to the next ``,``, ``}`` or ``]``,
    and an unclosed quote or a nested ``{``/``[`` value to the end of the line, because a
    bracket inside it could end the value early. Linear: the values are disjoint, and each
    scan stops at the first character that ends it.

    Also returns whether the last secret-keyed value goes on past the end of the line: an
    empty value at the end (``{token:``), an unclosed quote, a nested value, a value behind
    an anchor or a tag, or a plain value with no ``,``, ``}`` or ``]`` after it. Its text
    can go on in the next lines, which :func:`redact_secret_lines` then masks (TASK-536).
    """
    first = _FLOW_START_RE.search(body)
    if first is None:
        return body, False
    out: list[str] = []
    prev = 0
    runs_on = False
    for match in _FLOW_KEY_RE.finditer(body, first.start()):
        if match.start() < prev or not _SECRET_KEY_RE.search(match.group("key")):
            continue  # inside a value masked already, or a benign key
        begin = match.end()
        lead = body[begin : begin + 1]
        if lead in ("'", '"'):
            quoted = _quoted_end(body, begin)
            end = len(body) if quoted is None else quoted
            runs_on = quoted is None
        elif lead in ("{", "[", "&", "!"):
            # A nested value, or one behind an anchor or a tag whose shape is not read
            # here: masked to the end of the line.
            end = len(body)
            runs_on = True
        else:
            stop = _FLOW_END_RE.search(body, begin)
            end = len(body) if stop is None else stop.start()
            runs_on = stop is None
            while end > begin and body[end - 1] in " \t":
                end -= 1
        if end == begin:
            continue  # an empty value hides nothing on this line
        out += (body[prev:begin], REDACTION_SENTINEL)
        prev = end
    if not out:
        return body, runs_on
    out.append(body[prev:])
    return "".join(out), runs_on


#: A secret-keyed line whose value starts on the next lines: nothing after the ``:`` but
#: node properties (an ``&anchor``, a ``!tag``), a block indicator (``|``, ``>-``) and a
#: comment. The key may be quoted. Matched after the indent and list markers.
_BLOCK_OPENER_RE = re.compile(
    r"(?P<q>[\"']?)(?P<key>[\w.\-]+)(?P=q)[ \t]*:(?:[ \t]+[!&][^ \t]*)*"
    r"(?:[ \t]+(?P<block>[|>][0-9+\-]*))?[ \t]*(?:#.*)?"
)


def _indent(body: str) -> int:
    """Return the number of spaces and tabs that ``body`` starts with."""
    return len(body) - len(body.lstrip(" \t"))


#: A line that a plain value does not go on into: a mapping key (``key:`` and then a space,
#: a tab or the end), matched after the indent and any ``- `` markers. YAML refuses such a
#: line as the text of a plain value, and a comment line ends one.
_MAPPING_KEY_RE = re.compile(r"(?P<q>[\"']?)[\w.\-]+(?P=q)[ \t]*:(?:[ \t]|$)")


def _value_run(value: str) -> str | None:
    """Return how the value of a secret ``key: value`` line can go on in the next lines.

    :data:`_RUNS_ON` for a quoted value with no closing quote on the line
    (``token: "abc``) and for a flow value (``token: {a: b,``), and :data:`_PLAIN` for a
    plain value (``token: abc``), each also behind node properties (``token: &a "abc``).
    ``None`` for a quoted value that closes on the line.

    The rest of the line after a closed quote, or a plain value, can hold another secret
    flow pair (``token: "a", password: "b``): when :func:`_mask_flow_pairs` reports that
    the last such value goes on, this is :data:`_RUNS_ON` too, as for a line with a benign
    key. Linear: one scan to the closing quote, then one flow scan of the rest.
    """
    i = 0
    while value[i : i + 1] in ("&", "!"):
        while i < len(value) and value[i] not in " \t":
            i += 1
        while i < len(value) and value[i] in " \t":
            i += 1
    lead = value[i : i + 1]
    if lead in ("{", "["):
        return _RUNS_ON
    if lead in ("'", '"'):
        end = _quoted_end(value, i)
        if end is None:
            return _RUNS_ON
        return _RUNS_ON if _mask_flow_pairs(value[end:])[1] else None
    return _RUNS_ON if _mask_flow_pairs(value)[1] else _PLAIN


# Character classification for the URL scheme, delegated to the regex ENGINE rather than
# reimplemented, because `[a-z]` under `re.IGNORECASE` is Unicode-aware and matches more
# than ASCII: U+212A KELVIN SIGN case-folds to `k`, U+017F LONG S to `s`, and U+0130/U+0131
# likewise fold into the range. An ASCII-only classification silently stops matching
# `\u212a://user@host` — which the old regex DID mask — leaking the userinfo. That is the
# under-masking direction, and it is exactly the failure the docstring below warns about;
# an earlier revision of this fix shipped it. The ASCII fast path keeps the common case a
# set lookup and only pays for a regex call on a non-ASCII character.
_SCHEME_START_RE = re.compile(r"[a-z]", re.IGNORECASE)
_SCHEME_CHAR_RE = re.compile(r"[a-z0-9+.\-]", re.IGNORECASE)
_SCHEME_ASCII = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_SCHEME_START_ASCII = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _is_scheme_char(ch: str) -> bool:
    r"""Whether ``ch`` matches ``[a-z0-9+.\\-]`` under ``re.IGNORECASE`` (Unicode-aware)."""
    if ch.isascii():
        return ch in _SCHEME_ASCII
    return _SCHEME_CHAR_RE.match(ch) is not None


def _is_scheme_start(ch: str) -> bool:
    """Whether ``ch`` matches ``[a-z]`` under ``re.IGNORECASE`` (Unicode-aware)."""
    if ch.isascii():
        return ch in _SCHEME_START_ASCII
    return _SCHEME_START_RE.match(ch) is not None


def _url_cred_spans(text: str) -> Iterator[tuple[int, int]]:
    r"""Yield ``(start, end)`` of each ``scheme://user@`` credential-bearing URL prefix.

    The linear replacement for ``[a-z][a-z0-9+.\\-]*://[^/@\\s]+@`` used **non-anchored**
    over a whole line. That pattern is quadratic for the same reason the ``${…}`` one was:
    ``[a-z0-9+.\\-]*`` consumes to the end of a run and then backtracks hunting ``://`` at
    EVERY starting position, so an ordinary long alphanumeric run — a minified blob, a long
    base64 value, a one-line JSON file — costs 0.18s at 8 KB and 11s at 64 KB. Unlike the
    ``${`` flood it needs no crafted payload at all.

    A ``(?<![a-z0-9+.\\-])`` lookbehind is the obvious fix and is WRONG: it under-masks.
    ``-https://u@h`` stops matching entirely, because the ``-`` blocks the lookbehind and
    no match may begin at the ``-`` itself. Under-masking is the direction that leaks.

    So the scan anchors on the ``://`` literal and expands outward, which reproduces the
    regex exactly: the scheme is the maximal ``[A-Za-z0-9+.-]`` run ending at ``://``,
    starting from the first ASCII letter in it (the pattern's first atom is ``[a-z]``);
    the userinfo is the run after ``://`` up to the first ``/``, ``@`` or whitespace, which
    must be a non-empty run terminated by ``@`` (``@`` is outside ``[^/@\\s]``, so greedy
    matching cannot cross it and backtracking cannot rescue a different terminator).
    Matches are non-overlapping and left-to-right, exactly as ``re.sub`` applies them.
    """
    i = 0
    while True:
        sep = text.find("://", i)
        if sep == -1:
            return
        run = sep
        while run > i and _is_scheme_char(text[run - 1]):
            run -= 1
        start = -1
        for j in range(run, sep):
            if _is_scheme_start(text[j]):
                start = j
                break
        if start == -1:
            i = sep + 3  # no scheme letter before `://` — no match can start here
            continue
        end = sep + 3
        while end < len(text) and text[end] not in "/@" and not text[end].isspace():
            end += 1
        if end > sep + 3 and end < len(text) and text[end] == "@":
            yield start, end + 1
            i = end + 1
        else:
            i = sep + 3


def _mask_url_creds(body: str, replacement: str) -> str:
    """Replace each ``scheme://user@`` with ``replacement`` (see :func:`_url_cred_spans`)."""
    out: list[str] = []
    prev = 0
    for start, end in _url_cred_spans(body):
        out.append(body[prev:start])
        out.append(replacement)
        prev = end
    if not out:
        return body
    out.append(body[prev:])
    return "".join(out)


class ConfigWriteError(Exception):
    """Base for config-write failures (mapped to a 4xx at the route layer)."""


class InvalidCandidateError(ConfigWriteError):
    """Candidate content failed structural validation (→ 422; nothing written)."""


class StaleConfigWriteError(ConfigWriteError):
    """A project file changed under us since its hash was read (→ 409)."""


class PathEscapeError(ConfigWriteError):
    """A project-scope path resolved outside its project (→ 400; reject before I/O)."""


def require_capability(config: ClausterConfig, scope: Scope) -> None:
    """Fail-closed 404 gate: raise 404 unless the capability (and scope) is enabled.

    Capability off ⇒ 404 on every config-write route — the surface is *invisible*,
    not forbidden (404, never 403), the same shape the reaper UI uses. A user-scope
    request additionally requires the independent ``allow_user_scope`` opt-in; without
    it the user-scope surface is likewise 404. Project-scope can run while user-scope
    stays off.
    """
    if not config.config_write.enabled:
        raise HTTPException(status_code=404, detail="config-write is disabled")
    if scope == "user" and not config.config_write.allow_user_scope:
        raise HTTPException(status_code=404, detail="config-write user scope is disabled")
    # local scope carries no additional opt-in: like project scope it is confined to a
    # single project directory, so the base `enabled` flag alone gates it.


def expected_confirm_token(scope: Scope, project_name: str | None) -> str:
    """Re-derive the confirmation token the caller must retype for this write.

    Project-scope ⇒ the literal resolved project name; local-scope ⇒ that same name
    suffixed with :data:`LOCAL_SCOPE_SUFFIX` (a distinct third token); user-scope ⇒ the
    literal :data:`USER_SCOPE_TOKEN`. The server *always* derives this itself and never
    trusts a client-supplied "expected" value — that is what makes the confirm a real
    CSRF / accidental-click guard.

    Raises ``HTTPException(400)`` for a project/local-scope write with no resolved project
    name: it can then have no valid token, so it fails closed rather than matching an
    empty string.
    """
    if scope == "user":
        return USER_SCOPE_TOKEN
    if not project_name:
        # A project/local-scope write with no resolved project can have no valid token,
        # so it can never be confirmed — fail closed rather than accept an empty match.
        raise HTTPException(status_code=400, detail=f"{scope}-scope write requires a project")
    if scope == "local":
        return f"{project_name}{LOCAL_SCOPE_SUFFIX}"
    return project_name


def require_confirm(scope: Scope, project_name: str | None, supplied: object) -> None:
    """Reject (400) unless ``supplied`` exactly equals the server-derived token.

    Runs **after** the capability/scope/auth gates and **before** any validation or
    I/O. A non-string or mismatched token is a 400 — the caller must have read and
    retyped the target.
    """
    expected = expected_confirm_token(scope, project_name)
    if not isinstance(supplied, str) or supplied != expected:
        raise HTTPException(status_code=400, detail=f"confirmation text must be {expected!r}")


def resolve_project_dir(projects_root: Path, project_name: str) -> Path:
    """Resolve a project name to a contained absolute directory, or fail closed.

    Validates the name shape (rejecting ``..`` / path separators outright) and then
    confirms the resolved path is *inside* ``projects_root`` — a symlink or crafted
    name that escapes the root raises :class:`PathEscapeError` before any I/O, the
    same validate-before-spawn discipline ``provisioning`` applies. The returned path
    is the boundary a child's project-scope write must stay within.
    """
    if not is_valid_project_name(project_name):
        raise PathEscapeError(f"invalid project name: {project_name!r}")
    root = projects_root.resolve()
    candidate = (root / project_name).resolve()
    if candidate != root and root not in candidate.parents:
        raise PathEscapeError(f"project path escapes projects_root: {project_name!r}")
    return candidate


def validate_candidate(candidate: Any, validator: Callable[[Any], None]) -> None:
    """Run a structural-only ``validator`` over ``candidate``; reject (422) on failure.

    The validate-**never-execute** seam: ``validator`` inspects shape/types only and
    raises (any exception) when the candidate is malformed; it must never spawn,
    resolve, or run the content (that would convert the validator into the RCE). A
    failure is re-raised as :class:`InvalidCandidateError` so nothing is written. The
    concrete per-surface schemas live in the children (#688-#691); this is the seam
    they plug into.
    """
    try:
        validator(candidate)
    except InvalidCandidateError:
        raise
    except Exception as exc:  # noqa: BLE001 - any structural failure ⇒ reject, never crash
        raise InvalidCandidateError(str(exc)) from exc


#: Request-scoped sink for the known-value warnings of one config-write save (TASK-524). The
#: lists of known event names, types, keys and values that the validators hold are copied
#: by hand from the Claude Code docs and lag behind each new Claude Code release, so a value
#: outside one of them saves as typed and the save response carries a warning instead of a
#: 422. A route sets this to a fresh list around the write (the same pattern as
#: :data:`cli_argv_sink`, and it reaches the worker thread the same way). Default ``None`` =
#: "not collecting": a validator called outside a save (a read, a test) records nothing.
value_warning_sink: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "value_warning_sink", default=None
)


@contextlib.contextmanager
def collect_value_warnings() -> Iterator[list[str]]:
    """Collect the :func:`warn_unknown_value` messages recorded inside the block (TASK-524).

    Yields the list the messages land in. It sets :data:`value_warning_sink` for the block
    and restores the previous sink after it, also when the block raises.
    """
    sink: list[str] = []
    token = value_warning_sink.set(sink)
    try:
        yield sink
    finally:
        value_warning_sink.reset(token)


#: The longest value a known-value warning quotes; a longer one is cut short.
_WARNING_VALUE_MAX = 80

#: The most known values a warning names; a longer list (the hook events) is not spelled out.
_WARNING_LIST_MAX = 10


def warn_unknown_value(what: str, value: Any, known: Iterable[str]) -> None:
    """Record that ``value`` of ``what`` is not one of the ``known`` values (TASK-524).

    Never refuses: the write goes on and saves the value as typed. Shape checks, scope
    rules and security gates still raise :class:`InvalidCandidateError` in their
    validators; only a hand-written list of known values comes here. The message quotes
    the value through :func:`redact_secrets` and cuts it at :data:`_WARNING_VALUE_MAX`
    characters, because a save response must never echo a secret that a merge restored
    from the file. A no-op when no save is collecting (:data:`value_warning_sink`), and a
    message already recorded is not added twice.
    """
    sink = value_warning_sink.get()
    # A resent mask means "keep the stored value", which this save cannot judge.
    if sink is None or value == REDACTION_SENTINEL:
        return
    shown = redact_secrets(value) if isinstance(value, str) else value
    text = repr(shown)
    if len(text) > _WARNING_VALUE_MAX:
        text = text[: _WARNING_VALUE_MAX - 1] + "…"
    names = sorted(known)
    listed = f" ({', '.join(names)})" if len(names) <= _WARNING_LIST_MAX else ""
    message = (
        f"{what} {text} is not one of the known values{listed}. It saves as typed. "
        "The list comes from the Claude Code docs and can be out of date."
    )
    if message not in sink:
        sink.append(message)


def record_value_warnings(messages: Iterable[str]) -> None:
    """Add already-built known-value ``messages`` to the active save's warnings, if any.

    For a check that ran in a throwaway :func:`collect_value_warnings` block and keeps only
    some of its messages (a check over text with stored values put back behind masks).
    """
    sink = value_warning_sink.get()
    if sink is None:
        return
    for message in messages:
        if message not in sink:
            sink.append(message)


#: The deepest container nesting a value outside the known lists may hold (TASK-524). The
#: read masks, the keep-stored merges and the JSON renderer all recurse, so an unbounded
#: value would end in a ``RecursionError`` (a 500, and a file the dashboard cannot read).
MAX_UNKNOWN_VALUE_DEPTH = 32


def walkable_value(value: Any) -> bool:
    """Whether ``value`` is JSON that the read and merge paths can walk (TASK-524).

    A key outside a known list is stored as typed, so only the shape of its value is
    checked: no container (a dict, list, tuple or set) sits
    :data:`MAX_UNKNOWN_VALUE_DEPTH` or more levels below it, and every number is finite
    (``1e400`` parses to ``inf``, which JSON cannot store).
    Iterative, so the check itself cannot overflow the stack.
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, float) and not math.isfinite(node):
            return False
        if isinstance(node, dict | list | tuple | set | frozenset):
            # A YAML frontmatter value can also be a tuple (`!!omap`) or a set (`!!set`).
            if depth >= MAX_UNKNOWN_VALUE_DEPTH:
                return False
            children = node.values() if isinstance(node, dict) else node
            stack.extend((child, depth + 1) for child in children)
    return True


def warn_unknown_keys(obj: dict[Any, Any], known: Iterable[str], what: str) -> None:
    """Warn about each key of ``obj`` outside ``known``; refuse one that is not text or walkable.

    A key outside the known list is stored as typed with a warning
    (:func:`warn_unknown_value`). Its value must still pass :func:`walkable_value`, and the
    key must be text: a frontmatter mapping comes from YAML, where a key can be a number or
    null. ``key=str`` sorts such mixed keys without a ``TypeError``.
    """
    known = frozenset(known)
    for key in sorted(set(obj) - known, key=str):
        if not isinstance(key, str):
            raise InvalidCandidateError(f"{what} {key!r} must be text")
        warn_unknown_value(what, key, known)
        if not walkable_value(obj[key]):
            raise InvalidCandidateError(
                f"{what} {key!r} holds a value nested {MAX_UNKNOWN_VALUE_DEPTH} or more levels "
                "deep, or a number that is not finite"
            )


def hash_bytes(data: bytes) -> str:
    """Return the hex SHA-256 of ``data`` (the external-edit token for project files)."""
    return hashlib.sha256(data).hexdigest()


def guard_unchanged(path: Path, expected_hash: str | None) -> bytes:
    """Read ``path`` and raise :class:`StaleConfigWriteError` if it changed under us.

    The project-file external-edit guard (mirrors ``config_writer``): when
    ``expected_hash`` is given, the freshly read bytes must still hash to it, else the
    file was edited since the caller loaded it (→ 409). Returns the read bytes so the
    caller hashes them once (no TOCTOU re-read). A missing file reads as empty bytes,
    which only matches an ``expected_hash`` of the empty digest.

    **Footgun for child writers:** ``expected_hash=None`` SKIPS the check entirely (returns
    the bytes unguarded). That is the deliberate "no prior hash" path, but a child that
    conditionally computes the hash and accidentally passes ``None`` gets an unguarded write
    with no signal. Pass a real hash whenever the caller loaded the file first.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    if expected_hash is not None and hash_bytes(data) != expected_hash:
        raise StaleConfigWriteError("config file changed on disk since it was loaded")
    return data


#: Every container ``yaml.safe_load`` can build, and every container ``jsonable_encoder``
#: expands: ``!!omap``/``!!pairs`` construct a list of **tuples** and ``!!set`` a **set**,
#: which the encoder emits as a JSON array, one entry per member.
#:
#: ONE enumeration, deliberately, because both walks over a parsed header must agree on what
#: a container is and they disagreed for different reasons. :func:`_expands_beyond` has to
#: count exactly what the serializer emits, or a ``!!set`` leaf counted as a single scalar
#: walks past the size cap. :func:`redact_secrets` has to *descend* exactly what the
#: serializer emits, or a secret inside a tuple is returned by identity and reaches the
#: browser unmasked (#1393) — which it did: ``auth: !!omap [{token: sk-live-…}]`` was served
#: verbatim by ``config_write_subagents._read_agent``.
#:
#: :func:`_is_self_referential` keeps its own NARROWER set and that is correct, not drift: it
#: hunts cycles, and a ``set``/``frozenset`` holds only hashables, so a cycle cannot route
#: through one. Its docstring says so.
_YAML_CONTAINERS = dict | list | tuple | set | frozenset


def _is_secretish(key: str, value: Any) -> bool:
    """Whether ``(key, value)`` should be masked (structural secret detection)."""
    if not isinstance(value, str | bytes) or not value:
        return False
    if _SECRET_KEY_RE.search(key):
        return True
    if isinstance(value, bytes):
        # A `!!binary` value parses to `bytes`, and the rules below are regexes over text.
        # `jsonable_encoder` decodes the bytes back to text for the display, so scan the decoded
        # text too -- otherwise a credential URL or `${interp}` spelled as base64 leaks past a
        # benign key exactly as a plain-string secret used to leak past the whole predicate
        # (#1450, same spelling-independence the #1393 omap fix restored). `redact_secrets`
        # still returns the original `bytes` when this is False, so a benign value decodes
        # unchanged. `load_frontmatter_yaml` rejects non-UTF-8 binary, so `replace` only guards
        # a caller that hands raw bytes; a value masked either way needs no round-trip fidelity.
        value = value.decode("utf-8", "replace")
    if _has_interp(value):
        return True
    if _SECRETISH_URL_RE.match(value):
        return True
    return False


def redact_secrets(
    data: Any, _key: str = "", _memo: dict[tuple[int, bool], Any] | None = None
) -> Any:
    """Return a deep copy of ``data`` with secret-shaped values masked from the start.

    Redaction is **structural, not a post-filter**: a secret-shaped leaf is emitted as
    :data:`REDACTION_SENTINEL` while building the display value, so the live secret is
    never assembled into the response in the first place. Recurses every container in
    :data:`_YAML_CONTAINERS`; non-secret scalars pass through unchanged. Mirrors
    ``config_editor.editable_values`` (read only what's safe to surface).

    A ``tuple``/``set``/``frozenset`` is emitted as a **list**, because that is what
    ``jsonable_encoder`` was already going to do with it and this field is display-only (a PUT
    round-trips ``content``, never ``frontmatter``, so nothing here is written back). Walking
    them is not cosmetic: ``dict | list`` alone returned an ``!!omap`` tuple by IDENTITY, so
    ``auth: !!omap [{token: sk-live-…}]`` reached the browser unmasked past all three
    detection rules — key-name, ``${interp}`` and credential-URL alike — and the "deep copy"
    promise in this docstring's first line did not hold for a mutable value under a tuple.
    A ``set``'s iteration order is not defined, so the emitted list's order is not either;
    that is not new (``jsonable_encoder`` already iterated the raw set) and it carries no
    information, since redaction maps every distinct secret in it to one sentinel.

    Hint scope: a secret-shaped key marks its **whole subtree** secret. The hint reaches its
    own scalar leaf, the elements of a list value, and every value nested beneath it at any
    depth — so ``{"auth": {"value": "sk-live-…"}}`` is masked. Masking is deliberately wider
    than the key that triggered it: over-masking costs a resend, under-masking leaks.

    A key is a key whichever way the document spells it. An ``!!omap``/``!!pairs`` entry is a
    two-element tuple whose first element IS the mapping key, so it gives the hint for the
    second exactly as a dict key does. Without that, redaction was spelling-dependent on
    identical data — ``auth: {token: sk-live-…}`` masked and
    ``mcpServers: !!omap [{token: sk-live-…}]`` did not, because only the benign outer key
    was ever consulted. ``safe_load`` builds a 2-tuple from those two tags and nothing else,
    so treating one as a pair cannot mis-read a plain sequence.

    Memoized per container, because a YAML alias makes the parsed structure a DAG rather than
    a tree and an unmemoized walk re-expands every distinct *path* to a node. A non-recursive
    ``&a``/``*a`` pyramid — legal, acyclic YAML that :func:`_is_self_referential` neither does
    nor should reject — makes that exponential in the header's BYTE length: a 346-byte header
    ``safe_load`` parses in 0.8 ms took 0.72 s to redact, and a 472-byte one did not finish,
    with ``config_write_subagents._read_agent`` holding an ``asyncio.to_thread`` worker for
    the whole walk (#1393). The memo takes both under 0.1 ms. Same fix, for the same reason,
    as the ``done`` set in :func:`_is_self_referential`.

    The memo key's second half is a BOOLEAN, not the hint string, and both halves are
    load-bearing. The hint reaches behaviour only through ``_SECRET_KEY_RE.search`` (in
    :func:`_is_secretish`, and where a child key decides whether to replace it), so two
    secret-shaped hints are interchangeable and so are two benign ones — but a secret one and
    a benign one are not. Keying on ``id`` alone would let one aliased object reached under
    both ``token:`` and ``name:`` reuse the unmasked result and **under-mask**. Keying on the
    hint STRING would be correct but unbounded: a header carrying many distinct secret-shaped
    keys would multiply the memo, where the predicate keeps it O(nodes).

    Two consequences worth stating. An aliased input yields ONE shared output object per
    ``(node, hint-is-secret)`` pair, so the result is a deep copy but not a fully expanded
    tree — callers replace whole keys on it (``config_write_settings._redact_misc``,
    ``config_write_subagents._read_agent``) and must not mutate a nested value in place. And
    an entry is recorded only AFTER its children are done, so a self-referential structure
    still recurses to ``RecursionError`` exactly as before rather than yielding a
    self-referential result: :func:`load_frontmatter_yaml` refuses those, and the read path
    degrades on the error. ``id`` reuse is not a hazard — every memoized node stays reachable
    from ``data`` for the whole walk.
    """
    memo = {} if _memo is None else _memo
    if isinstance(data, _YAML_CONTAINERS):
        memo_key = (id(data), bool(_SECRET_KEY_RE.search(_key)))
        cached = memo.get(memo_key)
        if cached is not None:
            return cached
        out: Any
        if isinstance(data, dict):
            out = {}
            for k, v in data.items():
                # Inherit the ancestor's hint unless this key introduces its own. Re-deriving
                # the hint purely from the child's keys is what let a nested secret through: a
                # dict value never satisfies _is_secretish (it only matches non-empty str), so
                # the parent's "this subtree is secret" signal was dropped at every dict
                # boundary. {"auth": {"value": "sk-live-…"}} is not exotic — it is how a lot
                # of MCP server configs and settings blobs are written.
                hint = str(k) if _SECRET_KEY_RE.search(str(k)) else _key
                out[k] = (
                    REDACTION_SENTINEL if _is_secretish(hint, v) else redact_secrets(v, hint, memo)
                )
        elif isinstance(data, tuple) and len(data) == 2:
            # An `!!omap`/`!!pairs` ENTRY. ``safe_load`` builds a 2-tuple from those two tags
            # and from nothing else, and both mean (key, value) — so element 0 is a KEY and
            # must act as the secret hint for element 1, exactly as a dict key does. Without
            # this, redaction was spelling-dependent on the same data: `auth: {token: …}`
            # masked while `mcpServers: !!omap [{token: …}]` did not, because only the benign
            # OUTER key was ever a hint. Element 0 itself keeps the AMBIENT hint rather than
            # its own, so it is never masked by its own name — matching the dict branch, which
            # never masks a key by itself. Element 0 DOES mask under a secret-shaped ancestor,
            # where a dict key would not: over-masking, which is the safe direction.
            hint = str(data[0]) if _SECRET_KEY_RE.search(str(data[0])) else _key
            out = [redact_secrets(data[0], _key, memo), redact_secrets(data[1], hint, memo)]
        else:
            # list, tuple, set and frozenset all iterate their members, and all four are
            # emitted as a list — see the docstring for why a tuple must not pass by identity.
            out = [redact_secrets(v, _key, memo) for v in data]
        memo[memo_key] = out
        return out
    if _is_secretish(_key, data):
        return REDACTION_SENTINEL
    return data


def redact_secret_lines(text: str) -> str:
    """Return ``text`` with secret-shaped content masked, line by line.

    :func:`redact_secrets` is *structural* — it recurses a parsed dict/list, using each
    key as the secret-hint. Free-form text (a skill script, a subagent's frontmatter, a
    ``CLAUDE.md``) has no such structure to recurse, so this is the line-oriented twin
    the file/dir writer primitive (:mod:`clauster.config_file_writer`) uses on its read
    path: each line is scanned independently and never assembled into anything else.

    Per line:

    * Any ``${...}`` interpolation is masked in place (same shape as the structural
      check).
    * Any credential-bearing URL (``scheme://user@host``) occurring anywhere in the
      line is masked in place.
    * A ``key: value`` / ``key = value`` line whose key looks secret-shaped (the same
      :data:`_SECRET_KEY_RE` vocabulary) has its value replaced with the sentinel, also
      as a YAML list item (``- token: x``).
    * In a flow collection (``env: {API_KEY: x}``), the value of each pair with a
      secret-shaped key is masked (:func:`_mask_flow_pairs`).
    * A secret-keyed line whose value starts on the next lines (``api_key: |``,
      ``token: &a |``, or ``token:`` with nothing after it) masks those lines: each line
      that is indented deeper than the key (or, after a bare ``token:``, a ``- `` item at
      the key's column) shows its indent and the sentinel. A blank line stays blank, and a
      comment line that is not indented deeper gets only the masks above; neither ends
      the value. The first other line ends it.
    * A secret value that goes on past its line (TASK-536) is masked the same way in the
      lines indented deeper than that line: a flow value that :func:`_mask_flow_pairs`
      reports as going on (``env: {token:``, an unclosed quote, ``&a``), and the value of
      a secret ``key: value`` that is an unclosed quote or a flow value, or that has a
      secret flow pair after it on the line that goes on (:func:`_value_run`). Such a
      value ends at the first line that is not indented
      deeper, not at the line that closes a quote: the rest of that line can open another
      secret value. A plain value goes on only in the lines indented deeper than its key
      that are not a mapping key (:data:`_MAPPING_KEY_RE`) or a comment, because YAML
      refuses the first as its text and a comment ends it. A continued line at the column
      of that line (or of the key, for a plain value) or less is not detected.

    Deliberately conservative in the same direction as :func:`redact_secrets`:
    over-masking a non-secret line only costs a resend; under-masking would leak.
    Preserves the original line endings and count exactly (a caller diffing line
    numbers against the source never sees a shift). One pass over the lines.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    # The column of the secret key whose value the next lines hold, whether a `-` item at
    # that column belongs to it (a bare `token:`, never a block scalar), and how a value
    # that went on past its line goes on (`_RUNS_ON` or `_PLAIN`).
    block: tuple[int, bool, str] | None = None
    for line in lines:
        if block is not None:
            # Split at whatever ends the line (`\r` too), so the line count never changes.
            content = line.splitlines()[0]
            indent = _indent(content)
            column, items, run = block
            if not content.strip() or (indent <= column and content[indent] == "#"):
                # A blank line stays blank. A comment that is not indented into the value
                # (a deeper `#` line is text of a literal value, masked below) is not part of
                # it, but the value can go on after it, so it does not end the value. The
                # comment still gets the `${...}`, credential-URL and flow-pair masks that a
                # comment outside a value gets.
                comment = _mask_interps(content, REDACTION_SENTINEL)
                comment = _mask_url_creds(comment, f"{REDACTION_SENTINEL}@")
                comment, _runs_on = _mask_flow_pairs(comment)
                out.append(comment + line[len(content) :])
                continue
            item = content[indent] == "-" and content[indent + 1 : indent + 2] in ("", " ", "\t")
            # A plain value does not go on into a comment or a mapping key (`- key:` too).
            structured = run == _PLAIN and (
                content[indent] == "#"
                or _MAPPING_KEY_RE.match(content, _list_item_end(content)) is not None
            )
            if (indent > column and not structured) or (indent == column and items and item):
                out.append(content[:indent] + REDACTION_SENTINEL + line[len(content) :])
                continue
            block = None
        # Whatever ends the line (a lone `\r` too) stays out of the body, so a mask that runs
        # to the end of the body never joins this line to the next.
        body = line.splitlines()[0]
        eol = line[len(body) :]
        masked = _mask_interps(body, REDACTION_SENTINEL)
        masked = _mask_url_creds(masked, f"{REDACTION_SENTINEL}@")
        lead = _list_item_end(masked)
        opener = _BLOCK_OPENER_RE.fullmatch(masked.rstrip(), lead)
        if opener and _SECRET_KEY_RE.search(opener.group("key")):
            block = (lead, opener.group("block") is None, _RUNS_ON)
        kv = _split_kv_line(masked[lead:])
        if kv and _SECRET_KEY_RE.search(kv[0]):
            value = masked[lead + len(kv[0]) : len(masked) - len(kv[1])]
            masked = f"{masked[:lead]}{kv[0]}{REDACTION_SENTINEL}{kv[1]}"
            run = _value_run(value)
            if block is None and run is not None:
                # The value can go on in the next lines (`token: "abc` then `  def"`). A
                # plain value can go on only in lines deeper than its key. An unclosed quote
                # or a flow value can also go on at the key of a `- ` item, so it is measured
                # from the line (`- token: "abc` then `  def"`). The line that closes a quote
                # does not end it: inside a flow opened on an earlier line, the rest of that
                # line can open another secret value.
                block = (lead if run == _PLAIN else _indent(masked), False, run)
        else:
            masked, runs_on = _mask_flow_pairs(masked)
            if runs_on and block is None:
                # A secret flow value that goes on past this line (`env: {token:` then
                # `  LEAK}`): the lines indented deeper than this line hold its text.
                block = (_indent(masked), False, _RUNS_ON)
        out.append(masked + eol)
    return "".join(out)


#: A command-line flag at the start of an ``args`` item: one or two dashes, its name, and
#: the ``=`` of a ``--name=value`` item if it has one.
_ARG_FLAG_RE = re.compile(r"-{1,2}(?P<name>[A-Za-z0-9][\w.\-]*)(?P<eq>=?)")

#: A key and its separator inside an ``args`` item: ``--token=``, ``API_KEY=``,
#: ``Authorization:`` (with the spaces after it), or a flag and the whitespace of the
#: one-item form ``--token abc`` (group ``ws``). The key class holds no ``:``, ``=`` or
#: whitespace, so a match anchored at one place costs at most one pass over the key.
_ARG_KEY_RE = re.compile(r"(?P<key>[\w.\-]+)(?:[ \t]*=|[ \t]*:(?P<pad>[ \t]*)|(?P<ws>\s+))")

#: A flag or key name that holds a word of :data:`_SECRET_KEY_RE` but names no secret: a
#: count of model tokens (``--max-tokens``, ``--max-output-tokens``, ``num_tokens``) or a
#: tokenizer. Matched whole, after the leading dashes are removed, ``_`` and ``.`` read as
#: ``-``, in any letter case.
_NOT_SECRET_NAME_RE = re.compile(
    r"(?:max|min|num)-?(?:(?:output|input|new|completion|thinking|context|prompt|response"
    r"|total)-?)?tokens?|tokenizer",
    re.IGNORECASE,
)

#: A separate item that reads as the next flag, not as the value of a secret-named flag:
#: ``--name``, ``--name=value``, or a one-character short flag such as ``-v``. Any other
#: item after a secret-named flag, ``-abc`` included, is read as its value.
_READS_AS_FLAG_RE = re.compile(r"--[A-Za-z][\w.\-]*(?:=.*)?|-[A-Za-z0-9]", re.DOTALL)


def _secret_name(name: str) -> bool:
    """Whether an ``args`` flag or key name names a secret (:data:`_SECRET_KEY_RE`).

    A token count or a tokenizer (:data:`_NOT_SECRET_NAME_RE`) does not (TASK-568).
    """
    if not _SECRET_KEY_RE.search(name):
        return False
    plain = name.lstrip("-").replace("_", "-").replace(".", "-")
    return _NOT_SECRET_NAME_RE.fullmatch(plain) is None


def _arg_item_view(item: str) -> str:
    """Return the view of one ``args`` item read alone (see :func:`mask_secret_args`).

    Three rules, each one only adds masking:

    * Key and value. The item is read as a chain of ``key=``/``key:`` pairs from its
      start, and a dashed flag at the start may also end at whitespace (``--token abc``,
      ``--header Authorization: Bearer x``). After the first secret-named key, the rest of
      the item shows as the sentinel. So ``API_KEY=x`` shows as ``API_KEY=********`` and
      ``--token=ab(cd)ef`` as ``--token=********``: nothing in the value ends the mask.
    * A credential URL anywhere in the item (``--db=postgres://u:pw@h``) shows its
      ``scheme://user:password`` part as the sentinel and keeps the ``@`` and the host, as
      the line masker shows it.
    * If the text left visible still holds a known token shape
      (:func:`clauster.redact.redact_secrets`, for example ``ghp_...`` or ``sk-...``), the
      whole item shows as the sentinel. This catches a positional secret.

    Linear in the length of the item: each key match starts where the last one ended.
    """
    shown = item
    pos = 0
    while (pair := _ARG_KEY_RE.match(item, pos)) is not None:
        if pair["ws"] is not None and (pos or not item.startswith("-")):
            break  # free text such as `see the auth docs` is not a chain of keys
        if _secret_name(pair["key"]):
            # A value of only spaces after `key:` still shows as the mask.
            start = pair.end() if pair.end() < len(item) else pair.end() - len(pair["pad"] or "")
            if start < len(item):
                shown = item[:start] + REDACTION_SENTINEL
            break
        pos = pair.end()
    shown = _mask_url_creds(shown, f"{REDACTION_SENTINEL}@")
    if _known_token_shapes(shown) != shown:
        return REDACTION_SENTINEL
    return shown


def mask_secret_args(args: list[Any]) -> list[Any]:
    """Return a copy of an ``args`` list with each secret-shaped value masked.

    Each string item gets the view of :func:`_arg_item_view`: the value after a
    secret-named key (``--api-key=********``, ``--token ********``, ``API_KEY=********``,
    ``Authorization: ********``), a credential URL, and a known token shape. A name is
    secret-named when it matches :data:`_SECRET_KEY_RE`, but a token count such as
    ``--max-tokens`` is not (:func:`_secret_name`).

    For the separate form (``--token``, ``x``) the next item shows as the sentinel. That
    holds after a ``--no-*`` flag too, and for a value that starts with ``-``. The item is
    left alone when it is empty, is not a string or a number, or reads as the next flag
    (:data:`_READS_AS_FLAG_RE`). A number shows as the sentinel because a frontmatter list
    loads ``123456`` as one, and the Skills editor, which reads the text, masks it.

    Best effort (TASK-558, TASK-568): a secret with no secret-named key and no known token
    shape is not detected. Every item keeps its index, so a mask binds back to the stored
    value at the same place. One pass over the items.
    """
    out = [_arg_item_view(item) if isinstance(item, str) else item for item in args]
    for index, item in enumerate(args):
        flag = _ARG_FLAG_RE.match(item) if isinstance(item, str) else None
        if flag is None or flag["eq"] or flag.end() < len(item) or not _secret_name(item):
            continue
        value = args[index + 1] if index + 1 < len(args) else None
        if isinstance(value, str):
            if value and _READS_AS_FLAG_RE.fullmatch(value) is None:
                out[index + 1] = REDACTION_SENTINEL
        elif isinstance(value, int | float):  # `bool` is an `int`: `--token true` too
            out[index + 1] = REDACTION_SENTINEL
    return out


def same_yaml_value(a: Any, b: Any) -> bool:
    """Whether two loaded YAML values are equal with the same type at every level.

    Python's ``==`` calls ``1``, ``1.0`` and ``True`` equal, and a list equal to nothing
    but a list, so a check that a rewritten header still loads to what it must load to
    uses this instead. Iterative over the containers ``yaml.safe_load`` builds.
    """
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        if type(x) is not type(y):
            return False
        if isinstance(x, dict):
            if x.keys() != y.keys():
                return False
            stack.extend((v, y[k]) for k, v in x.items())
        elif isinstance(x, list | tuple):
            if len(x) != len(y):
                return False
            stack.extend(zip(x, y, strict=True))
        elif isinstance(x, float) and x != x:  # NaN is not equal to itself
            if y == y:
                return False
        elif x != y:
            return False
    return True


def _split_eol(line: str) -> tuple[str, str]:
    r"""Split ``line`` into its body and the ``\r\n`` or ``\n`` ending it ends with."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def restore_masked_lines(
    incoming: str, stored: str, *, what: str, view: Callable[[str], str]
) -> tuple[str, set[int]]:
    """Put the stored text back into each line of ``incoming`` that still holds a mask.

    The write-side twin of the read view ``view``: :func:`redact_secret_lines`, or a view
    that masks more (the Skills editor also masks a frontmatter ``url``, TASK-525). ``view``
    must keep the line count of the text it masks. A line that holds
    :data:`REDACTION_SENTINEL` keeps a stored line only when the view of that stored line
    (the line of ``view(stored)``) is EXACTLY the incoming line. Every unmasked character of
    the line (a host, a path, the key) must therefore be unchanged, and the text is
    compared, never parsed. After the restore, ``view`` of the restored text must show each
    restored line exactly as it was sent: a kept line that the view would now show in clear
    (a frontmatter ``url`` moved into the Markdown body) is refused. The k-th
    incoming line with a view takes the k-th stored line with it, so each stored line is
    kept at most once: more masked lines than stored ones are refused, and the restored
    text is never longer than the sent text plus the stored text (no request can multiply
    one long stored line). When stored lines with different text share one view (two
    ``token: ********`` lines), both sides must also hold the same number of them, since a
    line added or removed among them would shift the pairing. Anything else is refused
    (→ 422), because a mask that
    cannot be bound to its stored value would otherwise be written as the literal
    ``********`` over it. The cost is availability only: a new line whose text really is
    ``********`` cannot be saved until it is changed, and the message says so.

    Returns the restored text and the 0-based indexes of the lines that were restored. The
    restored line keeps the incoming line ending. The message names a line number, never a
    value (invariant 4).

    Linear in the size of both texts: what the loop needs about each group of stored lines
    with one view (does it hold different texts, does the incoming count fit it) is worked
    out once, before the loop, and the loop keeps one cursor per group. ``view`` runs twice,
    once over the stored text and once over the restored text.
    """
    stored_lines = stored.splitlines(keepends=True)
    shown_lines = view(stored).splitlines(keepends=True)
    if len(shown_lines) != len(stored_lines):
        raise InvalidCandidateError(
            f"{what} holds the mask {REDACTION_SENTINEL}, but its stored text cannot be "
            "masked line for line, so no stored value can be kept. Type the real values"
        )
    by_view: dict[str, list[str]] = {}
    for line, shown_line in zip(stored_lines, shown_lines, strict=True):
        body, _eol = _split_eol(line)
        shown, _eol = _split_eol(shown_line)
        if REDACTION_SENTINEL in shown:
            by_view.setdefault(shown, []).append(body)
    lines = incoming.splitlines(keepends=True)
    wanted: dict[str, int] = {}
    for line in lines:
        body, _eol = _split_eol(line)
        if REDACTION_SENTINEL in body:
            wanted[body] = wanted.get(body, 0) + 1
    # Once per view, never per line: whether the incoming lines with this view can be paired
    # one for one with the stored ones (more than stored is refused; a group of different
    # texts needs the same number on both sides).
    fits: dict[str, bool] = {}
    for shown, count in wanted.items():
        held = by_view.get(shown, [])
        fits[shown] = count <= len(held) and (count == len(held) or len(set(held)) == 1)
    taken: dict[str, int] = {}
    restored: set[int] = set()
    out: list[str] = []
    for index, line in enumerate(lines):
        body, eol = _split_eol(line)
        if REDACTION_SENTINEL not in body:
            out.append(line)
            continue
        held = by_view.get(body, [])
        if not held:
            raise InvalidCandidateError(
                f"{what} line {index + 1} holds the mask {REDACTION_SENTINEL}, but no stored "
                "line matches it, so there is no stored value to keep. Type the real value, "
                "or change the text if it really is that"
            )
        if not fits[body]:
            raise InvalidCandidateError(
                f"{what} line {index + 1} holds the mask {REDACTION_SENTINEL}, but the stored "
                "lines that look like it were not sent back one for one (a line was added, "
                "copied or removed among them). Retype the masked values on those lines"
            )
        k = taken.get(body, 0)
        taken[body] = k + 1
        out.append(held[k] + eol)
        restored.add(index)
    text = "".join(out)
    again = view(text).splitlines(keepends=True)
    moved = len(again) != len(lines) or any(
        _split_eol(again[index])[0] != _split_eol(lines[index])[0] for index in restored
    )
    if moved:
        raise InvalidCandidateError(
            f"{what} keeps a masked value {REDACTION_SENTINEL} on a line where the editor "
            "would no longer mask it, for example a 'url' line moved out of the "
            "frontmatter. Put the line back where it was, or type the real value"
        )
    return text, restored


#: Request-scoped sink for the redacted argv of the ``claude …`` commands a config-write
#: spawns (#958 Part 6). A route sets this to a fresh list around the write; each CLI
#: ``_run`` appends its ``[verb, *redacted-args]`` via :func:`record_cli_argv`, so the audit
#: line can record exactly what ran without threading an accumulator through every writer.
#: Default ``None`` = "not capturing" (the CLI runs normally, nothing is recorded).
cli_argv_sink: contextvars.ContextVar[list[list[str]] | None] = contextvars.ContextVar(
    "cli_argv_sink", default=None
)


def _mask_json_values(obj: Any) -> Any:
    """Return ``obj`` with every leaf value replaced by the sentinel (keys/structure kept).

    Applied to a serialized config entry in argv so the audit records the entry's *shape*
    (its keys), never a value — because a value can be a secret under a benign key (an API
    key inside an ``args`` list) that neither key-name (:func:`redact_secrets`) nor
    line-based (:func:`redact_secret_lines`) heuristics can catch.
    """
    if isinstance(obj, dict):
        return {k: _mask_json_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_json_values(v) for v in obj]
    return REDACTION_SENTINEL


def _redact_argv_arg(arg: str) -> str:
    """Redact one argv element for the audit trail.

    A JSON object/array arg (e.g. ``claude mcp add-json``'s serialized entry) has ALL its
    values masked via :func:`_mask_json_values` — structure + keys kept, values dropped —
    since it can carry a secret no heuristic detects. Every other arg is scanned by
    :func:`redact_secret_lines` (masks ``${…}`` / ``scheme://user@host`` / secret-keyed KV).
    """
    if arg.lstrip()[:1] in ("{", "["):
        try:
            return json.dumps(_mask_json_values(json.loads(arg)))
        except (ValueError, TypeError):
            pass
    return redact_secret_lines(arg)


def record_cli_argv(verb: str, args: list[str]) -> None:
    """Append ``[verb, *args]`` (each arg redacted) to the active :data:`cli_argv_sink`, if any.

    A no-op when no route is capturing (``cli_argv_sink`` is ``None``). Each arg is redacted
    by :func:`_redact_argv_arg` — a JSON entry has all its *values* masked (keys kept), other
    args scanned line-wise — so the audit records what ran without ever persisting a value.
    The CLI paths already keep secrets off argv by construction; this is the belt-and-braces
    that also closes the benign-keyed-secret-inside-``args`` gap. The binary path itself is
    intentionally not recorded (host-specific noise). Propagates across ``asyncio.to_thread``
    because the sink is a mutable list the worker thread shares with the setting context.
    """
    sink = cli_argv_sink.get()
    if sink is not None:
        sink.append([verb, *(_redact_argv_arg(a) for a in args)])


def merge_redacted(incoming: Any, stored: Any) -> Any:
    """Merge a write-side ``incoming`` value over ``stored``, honoring keep-stored.

    Implements the "unchanged-masked ⇒ keep-stored" rule: any leaf in ``incoming``
    equal to :data:`REDACTION_SENTINEL` is dropped and the ``stored`` value is kept —
    the browser can never read a secret out, and a write that doesn't touch it need not
    resend it. Dicts merge key-by-key (recursing); a sentinel for a key the store
    doesn't have is dropped entirely (there is nothing to keep). Non-dict / non-sentinel
    values from ``incoming`` win. Dicts and lists both recurse (``redact_secrets`` masks
    inside lists too — e.g. a token in an MCP ``args`` list — so the merge must restore
    from them symmetrically, or the literal ``"********"`` would be written verbatim).
    When ``incoming`` is a dict/list but ``stored`` is not (e.g. ``None`` for an absent
    subtree — exactly what ``write_subtree`` passes), ``stored`` is treated as empty so a
    sentinel for a never-stored slot is dropped rather than written as the literal sentinel.
    """
    if incoming == REDACTION_SENTINEL:
        return stored  # keep-stored (may be a missing-key sentinel handled by caller)
    if isinstance(incoming, dict):
        stored_dict = stored if isinstance(stored, dict) else {}
        out: dict[Any, Any] = {}
        for k, v in incoming.items():
            if v == REDACTION_SENTINEL:
                if k in stored_dict:
                    out[k] = stored_dict[k]  # keep the stored secret
                # else: sentinel for an absent key ⇒ nothing to keep, drop it
            else:
                out[k] = merge_redacted(v, stored_dict.get(k))
        return out
    if isinstance(incoming, list):
        stored_list = stored if isinstance(stored, list) else []
        out_list: list[Any] = []
        for i, v in enumerate(incoming):
            if v == REDACTION_SENTINEL:
                if i < len(stored_list):
                    out_list.append(stored_list[i])  # keep the stored secret at this index
                # else: sentinel past the stored list ⇒ nothing to keep, drop it
            else:
                out_list.append(
                    merge_redacted(v, stored_list[i] if i < len(stored_list) else None)
                )
        return out_list
    return incoming


def update_claude_json_or_invalid(claude_json: Path, apply: Callable[[dict], object]) -> None:
    """Run :func:`~clauster.claude_json.update_claude_json`, mapping an unparseable file to 422.

    The config-write entry to the shared ``~/.claude.json`` transaction. A file that
    exists but is not a JSON object is left unchanged and surfaces as
    :class:`InvalidCandidateError` (→ 422), the same error :func:`read_nested_subtree`
    raises for it, instead of escaping the routes' ``ConfigWriteError`` guard as a 500. An
    update that would write ``Infinity``, ``NaN`` or an int past the double range
    (:class:`ClaudeJsonNotFinite`) is the
    same 422, with the file unchanged, as :func:`render_json` gives the other config files.
    """
    try:
        update_claude_json(claude_json, apply)
    except (ClaudeJsonUnparseable, ClaudeJsonNotFinite) as exc:
        raise InvalidCandidateError(str(exc)) from exc


def require_claude_json_parseable(claude_json: Path) -> None:
    """Refuse (422) a ``claude`` CLI run while ``claude_json`` exists but Clauster refuses it.

    The CLI saves the whole ``~/.claude.json`` again, whatever scope its verb targets, and
    it saves a number that it cannot hold (``1e400``, ``Infinity``, ``NaN``) as ``null``, so
    that value is lost (TASK-583). Clauster's own writers refuse such a file
    (:func:`update_claude_json_or_invalid`). This runs the same read before a spawn and
    writes nothing, so the file stays byte-identical. A missing file passes. A path that is
    not a readable file (:data:`UNREADABLE_PATH_ERRORS`) raises a plain
    :class:`ConfigWriteError` (→ 400) naming only the basename, as :func:`read_config_bytes`
    does. The check and the spawn are two steps: a change made to the file between them is
    not seen.
    """
    try:
        update_claude_json_or_invalid(claude_json, lambda _data: False)
    except UNREADABLE_PATH_ERRORS:
        raise ConfigWriteError(f"cannot read {claude_json.name}: it is unreadable") from None


def write_subtree(claude_json: Path, subtree_key: str, mutate: Callable[[Any], Any]) -> None:
    """Locked read → set **only** ``subtree_key`` → atomic replace of ``claude_json``.

    The user-scope writer primitive. ``mutate`` receives the *current* value of
    ``data[subtree_key]`` (or ``None`` when absent) and returns the new subtree value;
    every other top-level key is preserved verbatim by the atomic replace — never a
    whole-file browser blob over the top, which would wipe the operator's trust grants
    and tokens. Runs through the shared
    :func:`~clauster.claude_json.update_claude_json` transaction (``flock`` + one-time
    ``.bak`` + mode-preserving atomic replace) — the same machinery ``trust`` uses. An
    existing ``claude_json`` that is not a JSON object raises
    :class:`InvalidCandidateError` (→ 422) and is left unchanged.
    """

    def _apply(data: dict) -> None:
        """Replace the top-level subtree with whatever ``mutate`` returns for it."""
        data[subtree_key] = mutate(data.get(subtree_key))

    update_claude_json_or_invalid(claude_json, _apply)


#: The ``OSError`` subclasses that mean "this config path is not a readable file": a
#: permission denial, or a directory at (or a file above) the path. Reading a directory
#: raises ``IsADirectoryError`` on POSIX and ``PermissionError`` on Windows.
UNREADABLE_PATH_ERRORS = (PermissionError, IsADirectoryError, NotADirectoryError)


def read_config_bytes(path: Path) -> bytes:
    """Return the bytes of the config file at ``path``, or ``b""`` if it does not exist.

    A path that exists but is not a readable file (:data:`UNREADABLE_PATH_ERRORS`) raises
    a plain :class:`ConfigWriteError` (→ 400) naming only the file's basename, so the
    absolute path never reaches a response. Any other ``OSError`` (EIO, EMFILE, ...) is a
    host fault, not a property of the path, so it propagates unchanged.
    """
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except UNREADABLE_PATH_ERRORS:
        raise ConfigWriteError(f"cannot read {path.name}: it is unreadable") from None


def read_nested_subtree(
    claude_json: Path, outer_key: str, inner_key: str, subtree_key: str
) -> Any:
    """Return ``data[outer_key][inner_key][subtree_key]`` from ``claude_json``, or ``None``.

    The read-side twin of :func:`write_nested_subtree` — the per-project local-scope
    shape Claude Code's own ``~/.claude.json`` uses (``projects[<abs-project-path>]
    .mcpServers`` for local-scope MCP servers, mirroring the existing trust flags at
    ``projects[<abs-project-path>].hasTrustDialogAccepted``, see :mod:`clauster.trust`).
    Any missing level (file, ``outer_key``, ``inner_key``, or a non-dict at any level)
    reads as ``None`` — a missing local config is simply empty. A file that exists but is
    unparseable (non-UTF-8, malformed JSON, or not a JSON object) raises
    :class:`InvalidCandidateError` (→ 422): we never treat an unreadable config as empty.
    A path that is not a readable file (EACCES, a directory at the path) raises a plain
    :class:`ConfigWriteError` (→ 400) via :func:`read_config_bytes`.
    """
    data = load_settings_json_obj(read_config_bytes(claude_json))
    outer = data.get(outer_key)
    if not isinstance(outer, dict):
        return None
    inner = outer.get(inner_key)
    if not isinstance(inner, dict):
        return None
    return inner.get(subtree_key)


def write_nested_subtree(
    claude_json: Path,
    outer_key: str,
    inner_key: str,
    subtree_key: str,
    mutate: Callable[[Any], Any],
) -> None:
    """Locked read → set **only** ``data[outer_key][inner_key][subtree_key]`` → atomic replace.

    The per-project nested twin of :func:`write_subtree`. Claude Code's own
    ``~/.claude.json`` keys per-project state under ``projects[<abs-project-path>]``
    (trust flags today; local-scope MCP servers here) — this writes exactly one leaf of
    that nested shape. ``mutate`` receives the *current* value of the inner subtree (or
    ``None`` when absent) and returns the replacement; every sibling — every other
    project's entry, every other subtree of *this* project's entry, every other
    top-level key — is preserved verbatim by the atomic replace. Runs through the same
    :func:`~clauster.claude_json.update_claude_json` transaction (``flock`` + one-time
    ``.bak`` + mode-preserving atomic replace) the flat :func:`write_subtree` and
    :mod:`clauster.trust` use, with the same 422 for an unparseable file.
    """

    def _apply(data: dict) -> None:
        """Create the outer/inner path as needed, then replace the nested subtree."""
        outer = data.get(outer_key)
        if not isinstance(outer, dict):
            outer = {}
            data[outer_key] = outer
        inner = outer.get(inner_key)
        if not isinstance(inner, dict):
            inner = {}
        inner[subtree_key] = mutate(inner.get(subtree_key))
        outer[inner_key] = inner

    update_claude_json_or_invalid(claude_json, _apply)


def capability_status(config: ClausterConfig) -> dict[str, bool]:
    """Return the config-write capability flags for the (gated) status surface.

    A minimal, read-only view the Foundation may expose behind
    :func:`require_capability`: it never reflects any config *content*, only the two
    opt-in flags, so it leaks nothing. Reachable only when ``enabled`` is true (the
    gate 404s otherwise), so a caller that sees it already knows the capability is on.
    """
    return {
        "enabled": config.config_write.enabled,
        "allow_user_scope": config.config_write.allow_user_scope,
    }


# ---------------------------------------------------------------------------
# Shared helpers used by child surfaces (MCP #688, permissions #689, hooks #690)
# ---------------------------------------------------------------------------


#: The ONE ``---``-delimited frontmatter fence for the whole write tier, shared by
#: :mod:`clauster.config_write_subagents` and :mod:`clauster.config_write_skills`.
#: Both surfaces are code-executing (a header becomes a subagent's ``tools`` or a
#: skill's ``allowed-tools``), so a file must not parse in one and be rejected — or
#: split differently — in the other. It lived as two near-identical copies until they
#: drifted on trailing spaces/tabs after a ``---``, in both directions (#1352): on the
#: OPENING fence the skill copy rejected what the subagent copy accepted, so one file
#: was a 422 on one surface and a write on the other; on the CLOSING fence both
#: matched, but the skill copy handed the whitespace back as the head of the body, so
#: ``---\na: 1\n--- \nbody`` split as ``'body'`` here and ``' \nbody'`` there. One
#: object, aliased by both modules, makes that class of drift structurally impossible
#: rather than merely tested for. The tolerant direction is deliberate: an editor that
#: strips nothing on save is the common case, and rejecting such a file helps no one.
#:
#: Mechanics: DOTALL so ``.`` spans newlines inside the captured YAML; non-greedy so the
#: FIRST closing ``---`` ends the block (a body that itself contains a ``---`` line is
#: not swallowed into the header).
FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", re.DOTALL)


def frontmatter_header(text: str, match: re.Match[str]) -> str:
    r"""Return the header of a :data:`FRONTMATTER_RE` ``match`` on ``text``, as the CLI keeps it.

    The CLI's fence ends at the ``---`` itself, so in a CRLF file its header keeps the ``\r``
    before the closing fence, which ``FRONTMATTER_RE`` leaves out of the group. YAML reads
    both alike; the CLI's retry for a header that is not valid YAML does not (it never
    re-quotes a line that ends in ``\r``), so every caller passes this text to the seam.
    """
    return match.group(1) + ("\r" if text.startswith("\r", match.end(1)) else "")


def _is_self_referential(value: Any) -> bool:
    """Whether ``value`` contains a container that is reachable from itself.

    ``yaml.safe_load`` builds a *recursive* structure without complaint for a
    self-referential alias (``extra: &a [*a]`` — a list whose only element is itself). It is
    well-formed YAML and never raises, so the parse seam accepted it and the crash landed on
    an unguarded consumer instead: :func:`redact_secrets` walked it forever and a GET raised
    ``RecursionError`` — a 500 on the code-executing tier whose parse errors are contracted
    to 422 (#1368).

    Cycle detection, NOT alias rejection. A non-recursive alias is ordinary, legitimate YAML
    (``a: &x [1,2]`` / ``b: *x`` yields the same object under two keys) and every consumer
    handles it fine, so refusing aliases outright would reject valid frontmatter — the repo's
    own fuzz corpus carries a merge-key seed that uses one. Only a container reachable from
    *itself* is refused, which is exactly the shape no consumer can finish walking.

    ``tuple`` is in the container set alongside ``dict``/``list`` because ``safe_load`` builds
    one: ``!!omap`` and ``!!pairs`` construct a list of **tuples**, so ``extra: &a !!omap [{k:
    *a}]`` routes its cycle through a tuple. Skipping tuples as scalars left that shape
    accepted, and it does not even reach ``redact_secrets`` — ``jsonable_encoder`` hits it
    first, so the 500 lands on the same route with a different traceback.

    Iterative, not recursive, on purpose: this runs immediately after a ``safe_load`` whose
    own ``RecursionError`` the caller catches, so a recursive checker would add stack frames
    to a structure already near the limit and reintroduce the escape it exists to close.

    Two id sets, and both are load-bearing. ``on_path`` is scoped to the current path — added
    on descent, dropped on the way back up — so a diamond (the same object under two sibling
    keys) is not mistaken for a cycle. ``done`` records containers already fully explored, so
    each is entered once: O(nodes + edges). Without it the walk is O(*paths*), which a
    billion-laughs header turns exponential — a 310-byte alias pyramid that ``safe_load``
    parses in 0.7 ms took 1.6 s to check, and a 430-byte one did not finish. That runs at the
    WRITE seam, synchronously, in a threadpool slot, on attacker-supplied bytes.

    Dict keys are not walked: ``safe_load`` builds keys only from hashable scalars, and a
    tuple holding a dict or list is itself unhashable, so a key cannot be a recursive
    container either.
    """
    stack: list[tuple[Any, bool]] = [(value, False)]
    on_path: set[int] = set()
    done: set[int] = set()
    while stack:
        node, leaving = stack.pop()
        if leaving:
            on_path.discard(id(node))
            done.add(id(node))
            continue
        if not isinstance(node, dict | list | tuple):
            continue
        if id(node) in on_path:
            return True
        if id(node) in done:
            continue  # already proven acyclic; re-walking it is what makes this exponential
        on_path.add(id(node))
        stack.append((node, True))  # popped after this node's children: the "ascend" marker
        children = node.values() if isinstance(node, dict) else node
        stack.extend((child, False) for child in children)
    return False


#: Cap on the characters a parsed frontmatter expands to once its YAML aliases are followed
#: — roughly the length of the JSON a route would serialize it to. It exists to fire on alias
#: AMPLIFICATION and never on an alias-free document, and the margin for that is measured, not
#: assumed. The densest alias-free expansion is a ``!!timestamp``: ``2001-12-14,`` is 11 source
#: bytes and :data:`_TIMESTAMP_CHARS` counted characters, i.e. **2.909x**, ahead of a hex
#: integer's 1.2x and a string's 1.0x. Both surfaces cap the written FILE at 64 KiB
#: (``config_write_subagents.MAX_BYTES``, ``config_write_skills.MAX_SKILL_MD_BYTES``), so an
#: alias-free header a write could have produced tops out at ~190_625 — inside this cap, but
#: by 1.31x, not by the order of magnitude the byte figures suggest.
#:
#: ⚠️ That makes the two constants COUPLED: ``MAX_BYTES * 2.91`` must stay below this. Raising
#: the file cap to 128 KiB reads as safe and is not — it would put an alias-free document at
#: 381k and have this guard reject it as an alias pyramid.
#:
#: Not "never on an ordinary document", either: the READ path applies no byte cap
#: (``_read_agent`` reads whatever is on disk), so an alias-free header over ~86 KB degrades to
#: ``frontmatter: {}`` rather than serving. That is not a shape a subagent header takes, and it
#: degrades rather than fails.
MAX_EXPANDED_CHARS = 250_000

#: Characters an ISO-8601 ``!!timestamp`` serializes to, worst case
#: (``2001-12-14T21:59:43.100000+05:00``). Counted rather than folded into the one-character
#: default because a ``date``/``datetime`` is the highest-amplification leaf a pyramid can
#: alias: at one character each, a 500-byte header of timestamp leaves was still an accepted
#: 4 MB response. A ``float`` is counted by its own ``repr`` rather than by this, because its
#: SOURCE spelling can be much shorter (``1.``) and a flat 32 would then over-count an
#: alias-free document past :data:`MAX_EXPANDED_CHARS` — see :func:`_scalar_chars`. Only
#: ``bool`` and ``None`` are left at one character.
_TIMESTAMP_CHARS = 32


def _scalar_chars(node: Any) -> int:
    """Approximate the characters a *non-container* ``node`` serializes to (at least one).

    A count of *values* would be the wrong metric, because a value's serialized length is not
    bounded: one 30 KB string aliased into a pyramid's 46_656 leaf slots is 67_184 values but
    1.4 GB of JSON, and an integer is a string of digits with no length limit either. Both
    walk straight past a value-count cap; length is what the consumer actually pays.

    An int is counted by its DECIMAL digits, derived from ``bit_length`` (``log10(2)`` as a
    ratio of integers, rounded up, so the estimate is never short — the minus sign on a
    negative int is the one character it does not carry, a constant, like the scalars below).
    ``len(str(n))`` would be exact but CPython refuses ``str(int)`` above 4300 digits, which
    would turn this guard into a fresh ``ValueError`` — and a hex literal reaches that size
    without ``safe_load``'s own decimal-literal limit firing. Counting the BITS instead was the
    first attempt and was wrong in the other direction: it over-states by 3.3x, which rejected
    an alias-free ``n: 0x<65500 digits>`` header — a false rejection, and the exact property
    the cap claims not to have.

    A ``float`` is counted by its actual ``repr`` length, which runs to 23
    (``1.7976931348623157e+308``) and is the widest counted-vs-emitted gap otherwise left.
    ``repr`` and not a flat :data:`_TIMESTAMP_CHARS`, because a float's source spelling can be
    far SHORTER than a timestamp's: ``1.`` is two characters, so a flat 32 would count an
    alias-free list of them at **10.67x** its source — 698_915 characters for a 64 KiB header,
    past :data:`MAX_EXPANDED_CHARS`, falsely rejecting a document with no alias in it. Measured,
    and note ``test_byte_caps_stay_under_the_expansion_cap`` would NOT have caught it: that gate
    checks the byte caps against 3x, the timestamp ceiling. ``repr`` keeps a float at 1.0x, so
    the alias-free ceiling stays where the timestamp puts it. A float's repr is bounded, so this
    carries none of the ``str(int)`` digit-limit hazard above.

    The only scalars left counted as one are ``bool`` and ``None``, whose reprs are 4 and 5
    characters. The non-finite floats are the widest of these constants: ``repr`` gives
    ``inf``/``-inf``/``nan`` where ``json.dumps`` emits ``Infinity``/``-Infinity``/``NaN``,
    an under-count of at most 2.67x. Every one of them is a per-node constant, not a factor
    that grows with the document, which is the only property the cap needs.
    """
    if isinstance(node, str | bytes):
        return len(node)
    if isinstance(node, int):  # bool included: both bit_lengths floor to a single digit
        return node.bit_length() * 30_103 // 100_000 + 1
    if isinstance(node, float):  # bounded repr, so `repr` is safe here where `str(int)` is not
        return len(repr(node))
    if isinstance(node, datetime.date):  # `!!timestamp` — `datetime` is a `date` subclass
        return _TIMESTAMP_CHARS
    return 1


def _emitted_children(node: Any) -> Iterator[Any]:
    """Yield everything a serializer emits for container ``node`` — a dict's KEYS included."""
    if isinstance(node, dict):
        yield from node.keys()
        yield from node.values()
    else:
        yield from node


def _expands_beyond(value: Any, limit: int) -> bool:
    """Whether ``value`` expands past ``limit`` characters once its YAML aliases are followed.

    Memoizing :func:`redact_secrets` stops the *redaction* re-expanding an alias pyramid, but
    it does not make the document servable: the redacted view is then a DAG, and the next
    unguarded consumer — ``jsonable_encoder`` plus ``json.dumps`` on the route's response, in
    the event loop rather than a worker thread — expands it right back. Measured (#1393): a
    346-byte pyramid redacts in 0.04 ms and then spends **6.7–7.0 s in ``jsonable_encoder``
    plus 0.60 s in ``json.dumps``** to reach 101 MB. The encoder, not the dump, is the bulk —
    an earlier draft of this docstring quoted the 0.6 s dump alone and understated the block by
    an order of magnitude. A 472-byte pyramid redacts in 0.05 ms and never finishes. The
    expansion is inherent to the document, so the only fix is to refuse it, at the seam, the
    way a cycle is refused.

    Rejection is by expanded SIZE, not by alias count or depth. A plain alias is ordinary YAML
    (:func:`_is_self_referential` says why refusing aliases outright is wrong) and a depth cap
    was measured and does not work — the blow-up is in breadth, and capping depth left the
    346-byte case at 1.94 s. Size, in turn, is characters and not values: see
    :func:`_scalar_chars` for the two aliased-scalar shapes that slip past a value count, and
    :data:`_YAML_CONTAINERS` for the two container types that do.

    Requires an acyclic ``value``, which is why it runs only after :func:`_is_self_referential`
    has passed: a cycle would keep re-entering a node that never finishes and never gets a
    size. Acyclicity is also what bounds the walk — a node can never be re-encountered from
    inside its own subtree, so its "ascend" marker is always popped before any duplicate entry
    beneath it.

    Iterative, not recursive, for the same reason as the cycle check: it runs right after a
    ``safe_load`` whose own ``RecursionError`` the caller catches, so adding stack frames to a
    structure already near the limit would reintroduce the escape this seam exists to close.

    An approximation, and deliberately so: it counts the PARSED document, while what a route
    serializes is the *redacted* view, where a short secret-shaped value grows into the
    8-character :data:`REDACTION_SENTINEL`. That, and the bounded-repr scalars
    :func:`_scalar_chars` counts as one, put the true response size within a small constant
    factor of the count — a factor that does not grow with the document, which is the only
    property the cap needs. Being off by 32x on an exotic header is a slow response; being off
    by a factor that grows with the byte length is the unbounded hang this guard exists for.
    """
    sizes: dict[int, int] = {}
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, leaving = stack.pop()
        if not isinstance(node, _YAML_CONTAINERS):
            continue
        if leaving:
            total = 1  # the brackets/braces the container itself costs
            for child in _emitted_children(node):
                # A container's own total is already memoized, because this marker pops only
                # after every child has ascended; anything else is a scalar, counted by length.
                counted = sizes.get(id(child))
                total += _scalar_chars(child) if counted is None else counted
                if total > limit:
                    return True
            sizes[id(node)] = total
            continue
        if id(node) in sizes:
            continue  # counted once, then reused: this is what keeps the walk linear
        stack.append((node, True))  # popped after this node's children: the "ascend" marker
        stack.extend((child, False) for child in _emitted_children(node))
    return False


#: The tag PyYAML resolves a ``<<`` mapping key to. A key carrying it makes
#: ``SafeConstructor.flatten_mapping`` splice the referenced mapping(s) in at *construction*
#: time — the step a merge-key pyramid detonates in, before any object is returned.
_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
#: The tag of a plain ``=`` scalar (and of ``!!value``). PyYAML's ``flatten_mapping`` retags
#: such a KEY as a string before it constructs it; anywhere else it has no constructor.
_YAML_VALUE_TAG = "tag:yaml.org,2002:value"

#: Cap on the key-value pairs a header is allowed to flatten to once its ``<<`` merge keys are
#: followed — counted CUMULATIVELY across every mapping, not per mapping. A merge-key pyramid
#: (each level merging the level below N times over L levels) flattens to an ``N**L``-entry list,
#: and PyYAML builds that whole list inside the parse (#1417): a 503-byte header reached ``6 s``
#: on the dev host, holding a worker thread for the GET that lists agents or skills. But the same
#: cost is reached WIDE, not just deep — many sibling mappings each merging one shared, small
#: target keep every mapping tiny while ``safe_load`` still flattens the SUM of them all — so the
#: bound is the total, which is what construction cost is linear in (measured: ~19 M pairs → 6 s,
#: ~300 K → 90 ms, ~100 K → 30 ms). Refusing above this keeps the follow-on ``safe_load`` in a
#: few dozen milliseconds. The value is far above any real subagent or skill header, which
#: carries a handful of keys, so no ordinary document — even one that uses ``<<`` the way YAML
#: intends — reaches it.
MAX_MERGE_EXPANDED_PAIRS = 100_000


def _merge_expands_beyond(root: yaml.Node, limit: int) -> bool:
    """Whether composed ``root`` flattens past ``limit`` pairs, summed, via its ``<<`` merges.

    The sibling guards (:func:`_is_self_referential`, :func:`_expands_beyond`,
    :func:`_first_json_unsafe`) all run on the object ``safe_load`` returns. A merge-key
    pyramid never lets it return: PyYAML flattens each ``<<`` into a fresh merged list at
    construction, so a shared anchor referenced ``N`` times per level across ``L`` levels
    builds an ``N**L``-entry list *before* any object exists (#1417). The cost is inside the
    parse, where no post-parse guard can see it — the built dict is small (the merged keys
    dedupe), but reaching it took ``7 s`` for 456 bytes.

    So this runs on the composed NODE graph instead. ``yaml.compose`` builds the graph without
    flattening any merge — an alias resolves to the SAME node object it anchors, so the graph
    is a small DAG a pyramid composes into in ~2 ms where it takes seconds to construct. It
    counts, per mapping node, the pairs that mapping flattens to once its ``<<`` targets are
    spliced in — exactly the length of the list ``flatten_mapping`` builds for it — and sums
    those across every mapping, refusing the moment the running total exceeds ``limit``.

    The sum, not the per-mapping max, is the bound, because ``safe_load``'s cost is the sum:
    many sibling mappings each merging one shared, small target keep every mapping tiny while
    construction still builds every one of their lists (a ~25 KB header of them reached seconds,
    and the read path caps no bytes). A shared target is counted once for itself and again
    inside each mapping that merges it — exactly as ``flatten_mapping`` re-splices its entries.

    Only mappings reached through a ``<<`` key amplify, so the caller runs this solely when the
    header text contains ``<<``: a merge-free document is never even composed here. A plain
    (non-merge) alias is likewise left to ``safe_load`` and the post-parse
    :func:`_expands_beyond`, which is the guard for that shape (#1393).

    Iterative and memoized, for the same reasons as :func:`_expands_beyond`: it runs right
    before a ``safe_load`` whose ``RecursionError`` the caller catches, so it must add no stack
    frames of its own, and a shared node sized once keeps the walk linear in the DAG rather
    than exponential in its paths. A ``<<`` that cycles back on itself leaves its target
    un-memoized (sized as zero here) and falls through to ``safe_load``, whose own
    ``flatten_mapping`` deletes the merge key before it recurses, so such a header neither hangs
    nor needs detecting here.
    """
    flattened: dict[int, int] = {}
    started: set[int] = set()
    running = 0  # cumulative flattened pairs across every mapping sized so far
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, leaving = stack.pop()
        is_map = isinstance(node, yaml.MappingNode)
        if not (is_map or isinstance(node, yaml.SequenceNode)):
            continue  # a scalar node has no children and contributes no merge-flattened pair
        if leaving:
            # Post-order: every descendant — a merge target is one, reached through this
            # mapping's `<<` sequence — has ascended and memoized its own size by now.
            total = 0
            for key_node, value_node in node.value:
                if key_node.tag == _YAML_MERGE_TAG:
                    targets = (
                        value_node.value
                        if isinstance(value_node, yaml.SequenceNode)
                        else [value_node]
                    )
                    total += sum(flattened.get(id(target), 0) for target in targets)
                else:
                    total += 1
                if running + total > limit:  # the running total short-circuits deep AND wide
                    return True
            flattened[id(node)] = total
            running += total
            continue
        if id(node) in started:
            continue  # sized once, then reused: this is what keeps the walk linear
        started.add(id(node))
        if is_map:
            stack.append((node, True))  # the "ascend" marker: popped after this node's children
            for key_node, value_node in node.value:
                stack.append((key_node, False))  # a complex key can hide another mapping
                stack.append((value_node, False))
        else:  # a sequence has no size of its own — only mappings to discover beneath it
            stack.extend((child, False) for child in node.value)
    return False


#: The deepest nesting this tier reads: ``[...]``/``{...}`` flow collections in a frontmatter
#: header, and dicts and lists in a Settings candidate or a ``claude plugin`` list read
#: (TASK-502, TASK-528). Every level counts, the outermost included. Far above any real file,
#: which nests a handful of levels. PyYAML's scanner keeps one possible key per open flow
#: collection and walks them all at every token, so a parse costs the token count times the
#: flow depth: a 6.9 KB header nested 400 deep took 3.9 s to save. Below this cap that factor
#: stays a constant. It also keeps a plugin read under the depth FastAPI's response encoder
#: can take (about 250), where a deeper one was a 500.
MAX_NESTING_DEPTH = 64


class FlowNestingTooDeepError(yaml.YAMLError):
    """PyYAML's scanner reached a flow collection nested past :data:`MAX_NESTING_DEPTH`."""

    def __init__(self, mark: yaml.Mark) -> None:
        """Record where the collection that went past the cap opens."""
        super().__init__(f"flow collections nested more than {MAX_NESTING_DEPTH} levels deep")
        self.mark = mark


#: The attribute :class:`FrontmatterLoader` sets on a scalar node written with a tag.
_EXPLICIT_TAG_ATTR = "clauster_explicit_tag"
#: The characters that end a line to PyYAML's scanner.
_YAML_LINE_BREAKS = "\r\n\x85\u2028\u2029"


class FrontmatterLoader(yaml.SafeLoader):
    r"""``SafeLoader`` that reads three things in a frontmatter header as YAML 1.2 does.

    Claude Code's YAML 1.2 loader (checked against eemeli/yaml) reads all three; PyYAML does
    not:

    * **A tab inside a plain value** (TASK-485). YAML 1.2 reads a tab between the words of
      a plain scalar as white space (``description: a<TAB>b`` is ``"a\tb"``), and a tab
      before a ``#`` as the space that starts a comment. PyYAML refuses every such tab
      ("found character '\t' that cannot start any token"). Here a run of spaces and tabs
      inside the line of a plain scalar is read as YAML 1.2 reads it. A run with no tab, and
      every other place a tab can stand (indentation, after a ``:`` or ``-`` indicator,
      after a quoted value or a ``]``), is scanned by PyYAML's own code, so it is refused as
      before, except the next case.
    * **A tab after a block scalar's indicators** (TASK-573). YAML 1.2 reads the spaces and
      tabs after ``|``, ``>`` and their indicators (``|-``, ``>2``) as white space before
      the line break or a ``#`` comment, so ``name: |<TAB>`` starts a literal value. PyYAML
      accepts only spaces there. Any other text after the white space is refused, as in
      both versions.
    * **An explicit ``!!str``.** ``!!str 1e3`` is the string ``1e3`` to both, but PyYAML's
      composed node does not say that the tag was written, and ``1e3`` resolves to a string
      in YAML 1.1 anyway. This records the tag a scalar was written with, so
      :func:`yaml12_view` reads it as the string, not as the number a plain ``1e3`` is in
      YAML 1.2. The same record gives the non-specific ``!`` tag its YAML 1.2 reading,
      always a string (``! 5`` is ``"5"``), where PyYAML resolves the text as if plain.

    Every frontmatter check composes with this loader, so they all read one document. The
    editor's masking (``_mask_header_values``) and its masked-value restore still compose
    with plain ``SafeLoader``: a header only this loader reads has every line masked whole
    there, which is never less masking than before. The subagent list reads the
    ``description`` of such a header with this loader, with the line masks added
    (``config_write_subagents._list_agents``, TASK-584). Never evaluates anything.
    """

    def scan_plain_spaces(self, indent: int, start_mark: yaml.Mark) -> list[str] | None:
        """Read a run of spaces and tabs after a plain scalar's text as YAML 1.2 does."""
        length = 0
        while self.peek(length) in " \t":
            length += 1
        if "\t" not in self.prefix(length):
            return super().scan_plain_spaces(indent, start_mark)  # PyYAML's own reading
        whitespaces = self.prefix(length)
        self.forward(length)
        if self.peek() in _YAML_LINE_BREAKS:
            # White space at the end of a line is dropped; PyYAML folds the line break.
            return super().scan_plain_spaces(indent, start_mark)
        # In-line white space: kept when more of the value follows, and a `#` after it
        # starts a comment (scan_plain checks for one).
        return [whitespaces]

    def scan_block_scalar_indicators(
        self, start_mark: yaml.Mark
    ) -> tuple[bool | None, int | None]:
        """Read a block scalar's indicators as PyYAML does, and accept a tab after them."""
        begin = self.pointer
        try:
            return super().scan_block_scalar_indicators(start_mark)
        except ScannerError:
            if self.peek() != "\t":
                raise
        # PyYAML read valid indicators and stopped at the tab, which YAML 1.2 reads as white
        # space. The indicators are the (at most two) characters it moved past. Every input
        # of this loader is a `str`, which the Reader holds whole in `buffer`, so the slice
        # never spans a refill.
        indicators = self.buffer[begin : self.pointer]
        chomping = True if "+" in indicators else False if "-" in indicators else None
        digits = [char for char in indicators if char.isdigit()]
        return chomping, int(digits[0]) if digits else None

    def scan_block_scalar_ignored_line(self, start_mark: yaml.Mark) -> None:
        """Skip spaces and tabs after a block scalar's indicators, then read as PyYAML does."""
        while self.peek() in " \t":
            self.forward()
        super().scan_block_scalar_ignored_line(start_mark)

    def compose_scalar_node(self, anchor: Any) -> yaml.ScalarNode:
        """Compose a scalar as PyYAML does, and record the tag it was written with, if any."""
        written = self.peek_event().tag
        node = super().compose_scalar_node(anchor)
        if written is not None:
            setattr(node, _EXPLICIT_TAG_ATTR, written)
        return node


def load_frontmatter(header: str) -> object:
    """Load ``header`` with :class:`FrontmatterLoader`, the same way ``yaml.load`` does.

    The loader is a ``SafeLoader``, so it builds only plain YAML types and refuses a
    ``!!python/...`` tag. ``yaml.load`` with it is safe, but CodeQL trusts only the stock
    safe loaders there (py/unsafe-deserialization), so this builds the loader directly.
    """
    loader = FrontmatterLoader(header)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


class _FlowDepthCap:
    """A scanner mixin that stops at a flow collection past :data:`MAX_NESTING_DEPTH`.

    The stop is in the scanner, so it reads quotes, comments and block scalars exactly as
    the parse does, and the cost of reaching it is linear. Raises
    :class:`FlowNestingTooDeepError`, a :class:`yaml.YAMLError`, so a caller that already
    treats a YAML error as "does not parse" fails closed on it unchanged.
    """

    flow_level: int

    def fetch_flow_collection_start(self, TokenClass: type[yaml.Token]) -> None:  # noqa: N803
        """Refuse the collection that would open past the cap, then scan as PyYAML does."""
        if self.flow_level >= MAX_NESTING_DEPTH:
            raise FlowNestingTooDeepError(self.get_mark())  # type: ignore[attr-defined]
        super().fetch_flow_collection_start(TokenClass)  # type: ignore[misc]


class _FlowDepthLoader(_FlowDepthCap, FrontmatterLoader):
    """:class:`FrontmatterLoader` with the depth cap: it reads tabs as the parse does."""


class SafeFlowDepthLoader(_FlowDepthCap, yaml.SafeLoader):
    """Plain ``SafeLoader`` with the depth cap, for a check that must read as before TASK-485.

    The editor views decide whether a header loads as they did before
    :class:`FrontmatterLoader`, so they build the retry text with this loader
    (``list_loader`` of :func:`_cli_retry_text`).
    """


def refuse_deep_flow(header: str, *, what: str, line_offset: int) -> None:
    """Refuse (422) a header whose flow collections nest past :data:`MAX_NESTING_DEPTH`.

    One forward pass of the scanner (:class:`_FlowDepthLoader`), before anything parses the
    header. A scanner error ends the pass, as it ends every parse of the same text at the
    same place, so the parse reports that error itself. A parser error does not end it, so
    the pass also refuses a deep part after one, which a parse would never reach. That
    refuses more, never less. Positions only in the message.
    """
    try:
        for _token in yaml.scan(header, Loader=_FlowDepthLoader):
            pass
    except FlowNestingTooDeepError as exc:
        raise InvalidCandidateError(
            f"{what} is nested too deeply: its '[...]' or '{{...}}' values go more than "
            f"{MAX_NESTING_DEPTH} levels deep (line {exc.mark.line + 1 + line_offset}). "
            "Flatten them"
        ) from exc
    except yaml.YAMLError:
        return


def exceeds_nesting_depth(value: Any) -> bool:
    """Whether ``value`` nests dicts and lists more than :data:`MAX_NESTING_DEPTH` deep.

    The outermost container is level 1. Iterative, so it answers for any depth
    ``json.loads`` builds, and it stops at the first container past the cap.
    """
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > MAX_NESTING_DEPTH:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


#: Line breaks to YAML 1.1 (PyYAML) but ordinary characters to YAML 1.2 (the CLI): NEL,
#: LINE SEPARATOR and PARAGRAPH SEPARATOR. A header with one reads as different keys in the
#: two: ``tools: Read # c<LS>disallowedTools: Bash`` hides the denylist from the CLI.
_YAML11_ONLY_LINE_BREAKS = ("\x85", "\u2028", "\u2029")


def _has_enclosing_alias(root: yaml.Node) -> bool:
    """Whether composed ``root`` holds an alias to a node that encloses it.

    PyYAML loads ``a: &a {<<: *a}`` (its ``flatten_mapping`` deletes the merge key before it
    follows it); the CLI's YAML 1.2 loader refuses it ("Merge key cannot reference an
    enclosing node"). Iterative, like :func:`_merge_expands_beyond`, so it adds no stack
    frames, and each node is walked once, so a shared alias costs nothing extra.
    """
    on_path: set[int] = set()
    done: set[int] = set()
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, leaving = stack.pop()
        if leaving:
            on_path.discard(id(node))
            done.add(id(node))
            continue
        if id(node) in on_path:
            return True
        if id(node) in done or not isinstance(node, yaml.CollectionNode):
            continue
        on_path.add(id(node))
        stack.append((node, True))
        if isinstance(node, yaml.MappingNode):
            stack.extend((part, False) for pair in node.value for part in pair)
        else:
            stack.extend((child, False) for child in node.value)
    return False


def _has_merge_key(root: yaml.Node) -> bool:
    """Whether any mapping in composed ``root`` has a merge key, however it is spelled.

    ``<<``, ``!!merge x``, the verbatim ``!<tag:yaml.org,2002:merge>`` and a ``%``-escaped
    tag all compose to the merge tag, so the composed graph is checked, not the text.
    Iterative, and each node is walked once.
    """
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, yaml.CollectionNode) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                if key_node.tag == _YAML_MERGE_TAG:
                    return True
                stack.extend((key_node, value_node))
        else:
            stack.extend(node.value)
    return False


class Yaml12Unknown:
    """A scalar :func:`yaml12_view` does not resolve: one with an explicit tag but ``!!str``.

    Claude Code's YAML 1.2 loader may read ``!!bool yes`` or ``!!int 010`` differently from
    PyYAML, and there is no way to ask it. A surface that type-checks a field fails closed
    on this object, because it is neither a string, a number nor a boolean.
    """

    def __repr__(self) -> str:
        """Return a fixed label: the scalar text stays out of any message (invariant 4)."""
        return "<explicitly tagged YAML value>"


#: YAML 1.2 core-schema plain scalars (https://yaml.org/spec/1.2.2/#1032-tag-resolution).
_YAML12_NULL_RE = re.compile(r"(?:~|null|Null|NULL)?")
_YAML12_BOOLS = {"true": True, "True": True, "TRUE": True}
_YAML12_BOOLS.update({"false": False, "False": False, "FALSE": False})
_YAML12_INT_RE = re.compile(r"[-+]?[0-9]+")
# A sign is allowed on octal: the core schema has none, but Claude Code's YAML 1.2 loader
# reads `-0o17` and `+0o7` as numbers (probed on 2.1.318 in TASK-479: each made an inline
# MCP server invalid, as a number does). Signed hex was not probed, so it stays a string
# here, which makes PyYAML's int reading of `-0x1F` a mismatch: refused, failing closed.
_YAML12_OCT_RE = re.compile(r"[-+]?0o[0-7]+")
_YAML12_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_YAML12_FLOAT_RE = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
_YAML12_INF_RE = re.compile(r"[-+]?\.(?:inf|Inf|INF)")
_YAML12_NAN_RE = re.compile(r"\.(?:nan|NaN|NAN)")
_YAML_STR_TAG = "tag:yaml.org,2002:str"
#: The resolver ``SafeLoader`` composes with, to tell an implicit tag from an explicit one.
_RESOLVER = yaml.resolver.Resolver()


def js_integer(digits: str) -> int | None:
    """Return the integer a JavaScript number holds for decimal ``digits``, or None.

    ``digits`` is an optional sign and ASCII digits (as ``parseInt`` reads them). A
    JavaScript number is a double, so a value past the double range is ``Infinity``, which
    ``Number.isInteger`` rejects: None. Never calls ``int()`` on more digits than a double can
    hold, so Python's 4300-digit conversion limit cannot raise ``ValueError`` here (a 500 on
    the write and on every read of the stored file, Greptile on PR 1810).
    """
    sign = "-" if digits.startswith("-") else ""
    unsigned = digits[1:] if digits.startswith(("+", "-")) else digits
    significant = unsigned.lstrip("0") or "0"
    if len(significant) > 309:  # 1.8e308 has 309 digits: anything longer is Infinity
        return None
    value = int(sign + significant)
    try:
        float(value)
    except OverflowError:
        return None
    return value


# ---------------------------------------------------------------------------
# How the CLI's JavaScript reads a frontmatter value (TASK-483): one copy, so the Skills
# and subagent surfaces cannot drift apart. Each module aliases these names.
# ---------------------------------------------------------------------------

#: The characters JavaScript's ``trim`` and ``\s`` match (WhiteSpace and LineTerminator).
#: Python's ``str.strip`` differs: it also strips ``\x1c``-``\x1f`` and ``\x85``, and it
#: keeps the BOM, ``\ufeff``.
JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
#: JavaScript ``parseInt(s, 10)``: optional leading whitespace, an optional sign, then the
#: longest run of ASCII digits; anything after the digits is ignored.
JS_PARSE_INT_RE = re.compile(f"[{JS_WHITESPACE}]*([+-]?[0-9]+)")
#: The effort levels and the one alias the CLI's effort reader accepts (``dq`` in 2.1.318,
#: ``hZ`` in 2.1.330: the same reader).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_ALIASES = {"med": "medium"}
#: Below this, every integer is exact as a JavaScript number (``Number.MAX_SAFE_INTEGER``).
_JS_SAFE_INTEGER = 2**53


def js_parse_int(text: str) -> int | None:
    """Return what JavaScript ``parseInt(text, 10)`` returns, or None for ``NaN``/``Infinity``."""
    match = JS_PARSE_INT_RE.match(text)
    # Bounded: int() on 5000 digits raises ValueError (Greptile on PR 1810).
    return js_integer(match.group(1)) if match else None


def _js_number_text(value: float) -> str:
    """Return JavaScript's ``String()`` of a number that is not a small whole number."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    sign = "-" if value < 0 else ""
    # repr() gives the shortest round-tripping digits, as JavaScript does; only the layout
    # differs (Number::toString, ECMA-262 6.1.6.1.20).
    digits_tuple = Decimal(repr(abs(value))).normalize().as_tuple()
    digits = "".join(str(d) for d in digits_tuple.digits)
    # The caller passes only a finite value that is not zero, so the exponent is an int.
    point = len(digits) + int(digits_tuple.exponent)  # the decimal point follows this many
    if len(digits) <= point <= 21:
        # A whole number past 2**53: JavaScript keeps only the shortest round-trip digits.
        return sign + digits + "0" * (point - len(digits))
    if 0 < point <= 21:
        return sign + digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return sign + "0." + "0" * (-point) + digits
    mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
    power = point - 1
    return f"{sign}{mantissa}e{'+' if power > 0 else '-'}{abs(power)}"


def js_string(value: Any) -> str:
    """Return JavaScript's ``String(value)`` for a value YAML can produce.

    Raises ``TypeError`` for a value JavaScript never sees from the CLI's YAML loader (a
    PyYAML date, ``bytes``, a set or an explicitly tagged value), so the caller can refuse
    the field instead of guessing what Claude Code reads.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, int):
        try:
            as_float = float(value)
        except OverflowError:
            return "Infinity" if value > 0 else "-Infinity"
        return str(value) if abs(value) < _JS_SAFE_INTEGER else _js_number_text(as_float)
    if isinstance(value, float):
        if value.is_integer() and abs(value) < _JS_SAFE_INTEGER:
            return str(int(value))
        return _js_number_text(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # Array.prototype.toString: join with ",", null and undefined become "".
        return ",".join("" if item is None else js_string(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    raise TypeError(type(value).__name__)


def cli_tool_entries(items: list[str]) -> list[str]:
    """Split tool-list strings into entries the way the 2.1.318 CLI does (its ``fu``).

    A comma or a space ends an entry unless it is inside parentheses, so
    ``Agent(worker, researcher), Read`` is two entries. Nothing is resolved against a tool
    registry.
    """
    entries: list[str] = []
    for item in items:
        current, in_parens = "", False
        for char in item:
            if char == "(":
                in_parens = True
                current += char
            elif char == ")":
                in_parens = False
                current += char
            elif char in ", " and not in_parens:
                if current.strip(JS_WHITESPACE):
                    entries.append(current.strip(JS_WHITESPACE))
                current = ""
            elif current or char.strip(JS_WHITESPACE):
                current += char
        if current.strip(JS_WHITESPACE):
            entries.append(current.strip(JS_WHITESPACE))
    return entries


def cli_effort(value: Any) -> str | int | None:
    """Return the effort the CLI reads from ``value``, or None when it ignores it.

    A port of the CLI's effort reader (``dq`` in 2.1.318, ``hZ`` in 2.1.330). A number must
    be a whole number, and any whole number counts. Anything else is stringified
    (:func:`js_string`, so a list joins and ``[high]`` reads as high) and lowercased (not
    trimmed), mapped through the alias table, and matched against the level names. Failing
    that, ``parseInt`` decides, so ``"3 tokens"`` is ``3``.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            float(value)  # past the double range JavaScript holds Infinity: ignored
        except OverflowError:
            return None
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    try:
        text = js_string(value)
    except TypeError:
        return None
    lowered = text.lower()
    level = EFFORT_ALIASES.get(lowered, lowered)
    if level in EFFORT_LEVELS:
        return level
    return js_parse_int(lowered)


def _yaml12_scalar(node: yaml.ScalarNode) -> Any:
    """Return the value a YAML 1.2 core-schema loader gives the scalar ``node``."""
    implicit = _RESOLVER.resolve(
        yaml.ScalarNode, node.value, (node.style is None, node.style is not None)
    )
    # An explicit `!!str` on text that YAML 1.1 also resolves to a string (`!!str 1e3`) has
    # the implicit tag, so only FrontmatterLoader's mark tells it apart (TASK-485).
    written = getattr(node, _EXPLICIT_TAG_ATTR, None)
    if written == "!":
        # The non-specific tag: always a string in YAML 1.2 (`! 5` is "5"), where PyYAML
        # resolves the text as if it were plain, even when it is quoted.
        return node.value
    explicit_str = node.tag == _YAML_STR_TAG and written is not None
    if node.tag != implicit or explicit_str:
        # An explicit tag. `!!str` reads the same in both versions; any other tag is refused
        # by whichever surface checks the field.
        return node.value if node.tag == _YAML_STR_TAG else Yaml12Unknown()
    text = node.value
    if node.style is not None:
        return text  # quoted, literal or folded: a string in both versions
    if _YAML12_NULL_RE.fullmatch(text):
        return None
    if text in _YAML12_BOOLS:
        return _YAML12_BOOLS[text]
    if _YAML12_INT_RE.fullmatch(text):
        # Past the double range JavaScript holds Infinity; float() has no digit limit.
        whole = js_integer(text)
        return float(text) if whole is None else whole
    if _YAML12_OCT_RE.fullmatch(text) or _YAML12_HEX_RE.fullmatch(text):
        sign = -1 if text.startswith("-") else 1
        digits = text.lstrip("+-")
        # Bases 8 and 16 have no digit limit. Past the double range a JavaScript number is
        # Infinity, and every later reader of this value assumes a double. That Bun.YAML
        # builds a number here, not a BigInt or a string, is an assumption: nobody probed it.
        value = sign * int(digits[2:], 8 if digits[1] == "o" else 16)
        try:
            float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
        return value
    if _YAML12_FLOAT_RE.fullmatch(text) or _YAML12_INF_RE.fullmatch(text):
        return float(text.replace(".inf", "inf").replace(".Inf", "inf").replace(".INF", "inf"))
    if _YAML12_NAN_RE.fullmatch(text):
        return float("nan")
    return text


def _yaml12_node(root: yaml.Node, *, what: str) -> Any:
    """Build the YAML 1.2 value of ``root``, one value per composed node, iteratively.

    ``what`` names the document in a refusal, as in the seam (``SKILL.md frontmatter``).

    Two passes, neither recursive, so a 1500-link ``<<`` chain or a deep nesting adds no
    stack frames: a depth-first walk lists every collection node once, children before
    parents (an alias resolves to the same node, so a shared anchor is listed once and an
    alias pyramid costs its node count, not its path count); then each collection is filled
    in that order, so a merge source is complete before the mapping that merges it.
    """
    if isinstance(root, yaml.ScalarNode):
        return _yaml12_scalar(root)
    memo: dict[int, Any] = {}
    order: list[yaml.CollectionNode] = []
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, leaving = stack.pop()
        if leaving:
            order.append(node)  # type: ignore[arg-type]
            continue
        if not isinstance(node, yaml.CollectionNode) or id(node) in memo:
            continue
        memo[id(node)] = [] if isinstance(node, yaml.SequenceNode) else {}
        stack.append((node, True))
        children = (
            node.value
            if isinstance(node, yaml.SequenceNode)
            else [part for pair in node.value for part in pair]
        )
        stack.extend((child, False) for child in reversed(children))

    def value_of(node: yaml.Node) -> Any:
        """Return a scalar's YAML 1.2 value, or the already-built value of a collection."""
        if isinstance(node, yaml.ScalarNode):
            return _yaml12_scalar(node)
        return memo[id(node)]  # a collection: composing yields no other node kind

    for node in order:
        built = memo[id(node)]
        if isinstance(node, yaml.SequenceNode):
            built.extend(value_of(child) for child in node.value)
            continue
        merged: dict[Any, Any] = {}
        own: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == _YAML_MERGE_TAG:
                sources = (
                    value_node.value if isinstance(value_node, yaml.SequenceNode) else [value_node]
                )
                # The first source wins a clash, as in PyYAML's flatten_mapping, so the
                # sources are applied last to first. Each source is a mapping: PyYAML's load
                # already refused any other merge.
                for source in reversed(sources):
                    merged.update(value_of(source))
                continue
            key = value_of(key_node)
            if isinstance(key, (dict, list)):
                # PyYAML's load refuses such a key in a plain mapping, but `!!omap` and
                # `!!pairs` build their pairs without hashing it (review on PR 1810).
                raise InvalidCandidateError(
                    f"{what} has a list or a mapping as a key, which Claude Code "
                    "reads differently. Use a plain key"
                )
            own[key] = value_of(value_node)
        built.update(merged)
        built.update(own)
    return memo[id(root)]


_YAML_TYPED_TAGS = frozenset(
    {"tag:yaml.org,2002:bool", "tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}
)


def _same_js_scalar(a: Any, b: Any) -> bool:
    """Whether two scalars are the same JavaScript value: a boolean, or one number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return False


def _first_nested_yaml11_number(root: yaml.Node) -> yaml.Node | None:
    """Return the first NESTED scalar PyYAML reads as a boolean or number and YAML 1.2 does not.

    The YAML 1.1-only spellings: ``yes``/``no``/``on``/``off`` (strings to YAML 1.2),
    ``010`` (8 to PyYAML, 10 to YAML 1.2), ``0b101``, ``1_000`` and ``1:30`` (strings to
    YAML 1.2), and an explicit ``!!bool``/``!!int``/``!!float`` tag. Also the other way
    round: a plain ``1e3``, ``1.0e3`` or ``0o17`` is a string to PyYAML and a number to
    YAML 1.2. A plain ``null``/``~`` or empty value is null to both and is not a mismatch.
    Generic on purpose: it looks at every scalar below the top-level fields, mapping keys
    included, without a list of which nested fields are booleans or numbers (a frontmatter
    ``hooks`` entry's ``async``, ``once`` or ``timeout``, an inline MCP server's ``env``).
    Top-level values are left to each surface, because there the fields differ: a skill's
    ``user-invocable: yes`` means true to the CLI as well, since its boolean reader takes
    the string ``yes``.
    Iterative, and each node is visited once.
    """
    constructor = yaml.constructor.SafeConstructor()
    seen: set[tuple[int, bool]] = set()
    # Levels: 0 is the root mapping (or a `<<` source merged into it), 1 is a top-level key
    # or value, 2 is anything nested below that. Only level-2 scalars are checked.
    stack: list[tuple[yaml.Node, int]] = [(root, 0)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, yaml.ScalarNode):
            if level == 2 and node.tag in _YAML_TYPED_TAGS:
                loaded = constructor.construct_object(node)
                if not _same_js_scalar(loaded, _yaml12_scalar(node)):
                    return node
            elif level == 2 and node.tag == _YAML_STR_TAG and node.style is None:
                # A plain `1e3`, `1.0e3` or `0o17` is a string to PyYAML and a number to the
                # CLI: the same mismatch, the other way round.
                if not isinstance(_yaml12_scalar(node), str):
                    return node
            continue
        if (id(node), level == 0) in seen:
            continue
        seen.add((id(node), level == 0))
        if isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                if level == 0 and key_node.tag == _YAML_MERGE_TAG:
                    sources = (
                        value_node.value
                        if isinstance(value_node, yaml.SequenceNode)
                        else [value_node]
                    )
                    stack.extend((source, 0) for source in sources)
                    continue
                child = 1 if level == 0 else 2
                stack.append((key_node, child))
                stack.append((value_node, child))
        else:  # a sequence: composing yields no other collection
            stack.extend((child, 2) for child in node.value)
    return None


#: JavaScript's ``\s`` (WhiteSpace and LineTerminator), as the body of a regex class.
_JS_SPACE_CLASS = r"\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
#: One line the CLI's re-quote pass (its ``Bm``) looks at: ``/^([a-zA-Z_-]+):\s+(\S.*)$/``.
#: JavaScript's ``.`` stops at a line terminator, so a line that still ends in ``\r`` (a
#: CRLF file split on ``\n``) never matches, and the CLI leaves it alone.
_CLI_REQUOTE_LINE_RE = re.compile(
    rf"([a-zA-Z_-]+):[{_JS_SPACE_CLASS}]+([^{_JS_SPACE_CLASS}][^\n\r\u2028\u2029]*)"
)
#: The characters that make the CLI put a value in quotes (its ``jm``).
_CLI_REQUOTE_SPECIAL_RE = re.compile(r"[{}\[\]*&#!|>%@`]|: ")
#: Tabs at the start of a line, which the CLI's retry turns into two spaces each. JavaScript's
#: multiline ``^`` also matches after a lone ``\r`` (and after LS and PS, which the seam
#: refuses before this runs).
_CLI_LEADING_TABS_RE = re.compile(r"(?:\A|(?<=\n)|(?<=\r))\t+")


def _is_yaml11_only_syntax_error(exc: yaml.YAMLError) -> bool:
    r"""Whether ``exc`` is PyYAML refusing syntax that YAML 1.2 accepts.

    Then the CLI's first parse succeeds where PyYAML's fails, so the header must not take
    the retry: the CLI reads it as written, and the retry would quote its values into other
    strings. The seam refuses such a header instead. The known cases, each checked against
    eemeli/yaml (YAML 1.2): a second anchor of one name (YAML 1.2 does not require unique
    anchors), an anchor or alias name with a character other than letters, digits, ``_``
    and ``-`` (``&a.b``, ``&é``), a flow item that starts with ``:`` (``[:a]``), and a tab
    after a quoted value or a ``:`` (``"Bash"\t# note``: PyYAML cannot start a token there,
    YAML 1.2 reads the tab as white space and the ``#`` as a comment). A tab after an
    unquoted value loads (:class:`FrontmatterLoader`). A tab used as indentation is refused
    by both, and that one does take the retry (which turns it into spaces). A tab after a
    block scalar's indicators (``name: |<TAB>``) loads too (:class:`FrontmatterLoader`); it
    counts here for the plain ``SafeLoader`` reads of the editor views
    (:func:`_is_tab_in_block_header`).
    """
    if isinstance(exc, ComposerError):
        return exc.problem == "second occurrence"
    if isinstance(exc, ScannerError):
        if exc.context in ("while scanning an anchor", "while scanning an alias"):
            return True
        return _is_tab_after_content(exc) or _is_tab_in_block_header(exc)
    if isinstance(exc, ParserError):
        return (
            exc.context == "while parsing a flow node"
            and exc.problem == "expected the node content, but found ':'"
        )
    return False


def _is_tab_after_content(exc: ScannerError) -> bool:
    """Whether PyYAML stopped at a tab that has something other than blanks before it."""
    mark = exc.problem_mark
    if exc.context != "while scanning for the next token" or mark is None or mark.buffer is None:
        return False
    if "'\\t'" not in (exc.problem or ""):
        return False
    line_start = mark.buffer.rfind("\n", 0, mark.pointer) + 1
    return mark.buffer[line_start : mark.pointer].strip(" \t") != ""


#: The rest of a block scalar's header line that YAML 1.2 accepts after a tab: more spaces
#: and tabs, an optional comment, then the line break (PyYAML's buffer ends in ``\0``).
_BLOCK_HEADER_TAB_TAIL_RE = re.compile(
    f"\t[ \t]*(?:#[^\0{_YAML_LINE_BREAKS}]*)?[\0{_YAML_LINE_BREAKS}]"
)


def _is_tab_in_block_header(exc: ScannerError) -> bool:
    """Whether PyYAML stopped at a tab after a block scalar's indicators that YAML 1.2 reads.

    Only white space and a comment may follow on that line; any other text is refused by
    both versions (TASK-573).
    """
    mark = exc.problem_mark
    if exc.context != "while scanning a block scalar" or mark is None or mark.buffer is None:
        return False
    return _BLOCK_HEADER_TAB_TAIL_RE.match(mark.buffer, mark.pointer) is not None


def _is_yaml_list(text: str, *, loader: type[yaml.SafeLoader]) -> bool:
    """Whether ``text`` alone parses as a YAML list (the CLI's ``Array.isArray(G0(w))``).

    Composes only, never constructs, so a merge-key pyramid in the value costs nothing here
    (the seam's pair cap runs later, on the whole header). A duplicate anchor counts as a
    list, as it is to YAML 1.2: the value then stays unquoted, the retry text fails to
    compose, and the seam refuses the header as written. A value nested past
    :data:`MAX_NESTING_DEPTH` raises :class:`FlowNestingTooDeepError`: no answer is safe.
    """
    try:
        return isinstance(yaml.compose(text, Loader=loader), yaml.SequenceNode)
    except FlowNestingTooDeepError:
        raise
    except yaml.YAMLError as exc:
        return _is_yaml11_only_syntax_error(exc)


def _cli_retry_text(header: str, *, list_loader: type[yaml.SafeLoader]) -> str:
    """Return the text the CLI parses when its first YAML parse fails (its ``SMn`` retry).

    A port of ``Bm`` plus the tab fix: each top-level ``key: value`` line whose value holds
    a YAML indicator (``[``, ``{``, ``#``, ``: ``, ...) gets the value wrapped in double
    quotes, unless the value is already quoted or is a flow list; then every run of leading
    tabs becomes two spaces per tab. So ``argument-hint: [filename] [format]``, which is not
    valid YAML, reads as the string ``[filename] [format]``.

    ``list_loader`` decides whether a ``[...]`` value is a list. It is keyword-required with
    no default: the seam passes ``_FlowDepthLoader``, and the editor views pass
    :class:`SafeFlowDepthLoader`, so each builds the retry text its own reading needs.
    """
    lines = []
    for line in header.split("\n"):
        match = _CLI_REQUOTE_LINE_RE.fullmatch(line)
        if match is not None:
            key, value = match.groups()
            quoted = (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            )
            flow_list = (
                value.startswith("[")
                and value.endswith("]")
                and _is_yaml_list(value, loader=list_loader)
            )
            if not quoted and not flow_list and _CLI_REQUOTE_SPECIAL_RE.search(value):
                escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                line = f'{key}: "{escaped}"'
        lines.append(line)
    return _CLI_LEADING_TABS_RE.sub(lambda tabs: "  " * len(tabs.group()), "\n".join(lines))


def _yaml12_key(node: yaml.ScalarNode) -> object:
    """Return the JavaScript property name a YAML 1.2 loader gives the key ``node``.

    ``1``, ``01``, ``0x1`` and ``1.0`` are all ``"1"``; ``null`` and ``~`` are ``"null"``; an
    explicitly tagged key the view cannot read gets a unique object, so it never collides.
    """
    value = _yaml12_scalar(node)
    if isinstance(value, Yaml12Unknown):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        # A JavaScript number is a double: 2**53 + 1 and 2**53 are one key there. An int here
        # fits a double (`_yaml12_scalar` reads a longer decimal, octal or hex number as
        # float Infinity), and a NaN key never gets here (the seam refused it as
        # JSON-unsafe before this check runs).
        number = float(value)
        if math.isinf(number):
            return "Infinity" if number > 0 else "-Infinity"
        if number.is_integer() and abs(number) < 1e21:
            return str(int(number))
        return repr(number)
    return str(value)


def _duplicate_key(root: yaml.Node) -> yaml.Node | None:
    """Return a mapping key that repeats in its mapping, by either YAML reading, or None.

    Two keys collide when PyYAML reads them as one key (``1`` and ``01``, ``1`` and
    ``true``: a Python dict merges them, last one wins) or when YAML 1.2 does (``1`` and
    ``1.0``, ``null`` and ``~``, ``yes`` and ``"yes"``: a strict YAML 1.2 parser refuses the
    header). A second ``<<`` merge key in one mapping counts too. Either way the two
    readings may differ, so the seam refuses it. Iterative, and each node is walked once.
    """
    constructor = yaml.constructor.SafeConstructor()
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, yaml.CollectionNode) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            pyyaml_keys: set[object] = set()
            yaml12_keys: set[object] = set()
            merges = 0
            for key_node, value_node in node.value:
                if key_node.tag == _YAML_MERGE_TAG:
                    merges += 1
                    if merges > 1:
                        return key_node
                elif isinstance(key_node, yaml.ScalarNode):
                    # Read each key as PyYAML's `construct_mapping` does: it retags a `=` or
                    # `!!value` key as a string first, and constructing it as it stands
                    # raises ConstructorError (Greptile on PR 1810).
                    loaded = (
                        key_node.value
                        if key_node.tag == _YAML_VALUE_TAG
                        else constructor.construct_object(key_node)
                    )
                    as_yaml12 = _yaml12_key(key_node)
                    if loaded in pyyaml_keys or as_yaml12 in yaml12_keys:
                        return key_node
                    pyyaml_keys.add(loaded)
                    yaml12_keys.add(as_yaml12)
                stack.extend((key_node, value_node))
        else:
            stack.extend(node.value)
    return None


def _yaml12_refuses(text: str, root: yaml.Node | None) -> tuple[int, int] | None:
    """Return the (line, column) of syntax PyYAML accepts and YAML 1.2 refuses, or None.

    The CLI's first parse then fails, so it reads the retry text, or no fields at all, or
    it reads another value, while PyYAML's reading is what this tier would check. The known
    cases, checked against eemeli/yaml (YAML 1.2):

    * a lone carriage return (a line break to PyYAML; eemeli refuses the header). A carriage
      return at the very end is the CRLF closing fence's (:func:`frontmatter_header`) and is
      fine;
    * a ``#`` right after any token, with no space before it: after a quoted value, a
      ``]``/``}``, or a ``[``, ``{`` or ``,`` inside a flow collection (``[a,#c``). This also
      refuses a few spellings both read alike (``{a:#c 1}``), which only refuses more;
    * a quoted value that continues on a line starting at column 0;
    * a key that repeats in its mapping (:func:`_duplicate_key`).

    ``text`` already composed (to ``root``, which the seam passes in so it composes once),
    so scanning it cannot fail.
    """
    body = text[:-1] if text.endswith("\r") else text
    lone_cr = re.search(r"\r(?!\n)", body)
    if lone_cr is not None:
        # The first lone CR: every `\r` before it is part of a `\r\n`, so `\n` counts lines.
        at = lone_cr.start()
        return body.count("\n", 0, at), at - (body.rfind("\n", 0, at) + 1)
    for token in yaml.scan(text, Loader=FrontmatterLoader):
        end = token.end_mark
        # Zero-width tokens (stream, block start and end) sit before a comment line, not on
        # it, and a token that ends at a line start (a block scalar) is followed by a comment
        # LINE, which both versions read alike.
        ends_inline = end.index > token.start_mark.index and end.column > 0
        if ends_inline and text.startswith("#", end.index):
            return end.line, end.column
        if not isinstance(token, yaml.ScalarToken):
            continue
        if not token.plain and end.line != token.start_mark.line:
            raw = text[token.start_mark.index : end.index]
            if any(line[:1] not in ("", " ", "\t", "\r") for line in raw.split("\n")[1:]):
                return token.start_mark.line, token.start_mark.column
    duplicate = None if root is None else _duplicate_key(root)
    if duplicate is not None:
        return duplicate.start_mark.line, duplicate.start_mark.column
    return None


#: The tokens after which a ``?`` in a flow collection starts an entry.
_FLOW_ENTRY_STARTS = (yaml.FlowMappingStartToken, yaml.FlowSequenceStartToken, yaml.FlowEntryToken)
#: What may follow a ``?`` that starts a flow entry for YAML 1.2 to read it as a key marker.
_FLOW_KEY_FOLLOWERS = frozenset(" \t\r\n,[]{}")


#: Characters that end an anchor or alias name to YAML 1.1 (PyYAML) but not to YAML 1.2.
#: YAML 1.2 ends a name only at white space, a line break or one of ``,[]{}`` (checked
#: against eemeli/yaml), so ``&https://x/a hello`` is the anchor ``https://x/a`` on
#: ``hello`` to the CLI and the anchor ``https`` on ``://x/a hello`` to PyYAML (TASK-573).
_YAML11_ONLY_ANCHOR_ENDS = "?:%@`"


class _AnchorNameEndError(yaml.YAMLError):
    """An anchor or alias name that PyYAML ends at a :data:`_YAML11_ONLY_ANCHOR_ENDS` character."""

    def __init__(self, mark: yaml.Mark, char: str) -> None:
        """Record where the character is and which one it is (one of five fixed ones)."""
        super().__init__(f"anchor or alias name ends at {char!r}")
        self.mark = mark
        self.char = char


class _AnchorNameLoader(FrontmatterLoader):
    """:class:`FrontmatterLoader` that stops at an anchor or alias name the two versions split."""

    def scan_anchor(self, TokenClass: type[yaml.Token]) -> yaml.Token:  # noqa: N803
        """Scan the name as PyYAML does, then stop when YAML 1.2 reads a longer name."""
        token = super().scan_anchor(TokenClass)
        if self.peek() in _YAML11_ONLY_ANCHOR_ENDS:
            raise _AnchorNameEndError(self.get_mark(), self.peek())
        return token


class _VersionSplit(NamedTuple):
    """Where YAML 1.1 and 1.2 read a header's tokens differently (:func:`_version_split`)."""

    #: True for an anchor or alias name, False for a ``?`` in a flow collection.
    anchor: bool
    line: int
    column: int
    #: The character that ends the anchor name for PyYAML only, or ``?``. One of five fixed
    #: punctuation marks, so a message may name it (invariant 4).
    char: str


def _version_split(text: str) -> _VersionSplit | None:
    """Return the first token that YAML 1.1 and the CLI's YAML 1.2 split, or None.

    One scan of the tokens finds two kinds, and the first one the scan reaches is returned:

    * **A ``?`` in a flow collection** (TASK-530). PyYAML (YAML 1.1) reads every ``?``
      inside ``{...}`` or ``[...]`` as the marker of an explicit key, so an unquoted value
      ends there. YAML 1.2 reads it as a key marker only where it starts an entry and a
      space, a line break or a flow indicator follows it. Anywhere else the ``?`` is text.
      So ``{url: https://h/p?k=v}`` is one url to YAML 1.2 and not valid YAML to PyYAML,
      and ``[a, ?b]`` is ``['a', '?b']`` to YAML 1.2 and ``['a', {'b': None}]`` to PyYAML.
      The position is the ``?``.
    * **An anchor or alias name that PyYAML ends early** (TASK-573): one followed by a
      character in :data:`_YAML11_ONLY_ANCHOR_ENDS`. After a ``:`` or a ``?`` PyYAML reads
      the rest as another value: ``description: &https://x/a hello`` is ``://x/a hello``
      to PyYAML and ``hello`` to the CLI. After ``%``, ``@`` or a backquote PyYAML fails,
      and the CLI reads the header as written, so a retry text would be wrong as well. An
      alias is the same: ``{*a: 1}`` has the key ``1`` to PyYAML and an unknown alias
      ``a:`` to YAML 1.2. The position is that character.

    Each reading was checked against eemeli/yaml. Either way the CLI and this tier would
    read different documents. Scans tokens only, never composes, and one pass serves both
    checks, so a save scans no more than before TASK-573. A scanner error before such a
    token ends the scan with None, and the parse reports that error itself.
    """
    depth = 0
    previous: yaml.Token | None = None
    try:
        for token in yaml.scan(text, Loader=_AnchorNameLoader):
            if isinstance(token, (yaml.FlowMappingStartToken, yaml.FlowSequenceStartToken)):
                depth += 1
            elif isinstance(token, (yaml.FlowMappingEndToken, yaml.FlowSequenceEndToken)):
                depth -= 1
            elif (
                depth
                and isinstance(token, yaml.KeyToken)
                and token.end_mark.index > token.start_mark.index  # a `?`, not an implicit key
            ):
                after = text[token.end_mark.index : token.end_mark.index + 1]
                if not isinstance(previous, _FLOW_ENTRY_STARTS) or (
                    after and after not in _FLOW_KEY_FOLLOWERS
                ):
                    return _VersionSplit(
                        False, token.start_mark.line, token.start_mark.column, "?"
                    )
            previous = token
    except _AnchorNameEndError as exc:
        return _VersionSplit(True, exc.mark.line, exc.mark.column, exc.char)
    except yaml.YAMLError:
        return None
    return None


def cli_frontmatter_text(header: str) -> str:
    """Return the frontmatter text Claude Code actually parses: ``header``, or its retry text.

    The CLI's loader (``Rd`` → ``SMn``, 2.1.318) parses the header, and only when that fails
    parses :func:`_cli_retry_text` of it instead. This does the same, with PyYAML's composer
    standing in for the CLI's first parse: a header that composes is used as written. Only a
    SYNTAX failure takes the retry; a header that composes but fails to construct (an unknown
    tag, say) keeps its own text, so its rejection stands. When the retry text does not
    compose either, the header is returned unchanged and its own error is the one reported.
    Every consumer that composes a frontmatter header must compose THIS text, so that the
    checks and the CLI read one document.

    Syntax that YAML 1.2 accepts and PyYAML refuses never takes the retry
    (:func:`_is_yaml11_only_syntax_error`); the seam refuses it. Syntax that PyYAML accepts
    and YAML 1.2 refuses is refused by the seam where it is known (:func:`_yaml12_refuses`).
    Known and not handled (follow-ups): a duplicate key, which a strict YAML 1.2 parser may
    refuse, and a flow collection that continues at column 0. Other differences may exist:
    this is a port checked against a stand-in parser, not Bun.YAML itself.

    A header whose flow collections nest past :data:`MAX_NESTING_DEPTH` raises
    :class:`FlowNestingTooDeepError` (a :class:`yaml.YAMLError`), so the caller's compose
    of the returned text never pays for that depth (TASK-502). A retry text, or a value in
    it, nested that deep returns the header, which then fails its parse where it did here.
    """
    try:
        yaml.compose(header, Loader=_FlowDepthLoader)
        return header
    except RecursionError:
        return header  # too deep to check; the seam maps the same error on its own parse
    except FlowNestingTooDeepError:
        raise
    except yaml.YAMLError as exc:
        if _is_yaml11_only_syntax_error(exc):
            return header
    try:
        retry = _cli_retry_text(header, list_loader=_FlowDepthLoader)
        yaml.compose(retry, Loader=_FlowDepthLoader)
    except (yaml.YAMLError, RecursionError):
        return header
    return retry


def yaml12_view(header: str, *, what: str) -> Any:
    """Return ``header`` as Claude Code's YAML 1.2 loader reads it, for comparison only.

    Clauster loads frontmatter with PyYAML, which reads YAML 1.1. The CLI (2.1.318) loads it
    with ``Bun.YAML``, which reads YAML 1.2, so some plain scalars differ: ``yes`` and ``on``
    are booleans to PyYAML and strings to the CLI, ``010`` is 8 to PyYAML and 10 to the CLI,
    ``1e3`` is a string to PyYAML and a number to the CLI, and ``2024-01-01`` is a date to
    PyYAML and a string to the CLI. This composes the header with PyYAML (structure is the
    same in both) and resolves every plain scalar by the YAML 1.2 core schema instead. A
    surface compares what the CLI reads from this view with what it reads from the PyYAML
    value, and refuses the field when the two differ.

    Call it only on a header that :func:`load_frontmatter_yaml` already accepted: that is what
    bounds the nesting depth, the alias expansion and the merge expansion. Mapping keys keep
    their YAML type here; the caller turns them into JavaScript property names. An explicitly
    tagged scalar other than ``!!str`` becomes a :class:`Yaml12Unknown`. Never evaluates
    anything. ``RecursionError`` is mapped to :class:`InvalidCandidateError` like the seam's,
    and so is a list or mapping key. A caller runs it inside :func:`refuse_check_failures`,
    so a node shape this view reads differently from PyYAML is a refusal, never a crash.
    The header goes through :func:`cli_frontmatter_text` first, as in the seam. ``what``
    names the document in those refusals, as the seam's ``what`` does.
    """
    try:
        root = yaml.compose(cli_frontmatter_text(header), Loader=FrontmatterLoader)
        return None if root is None else _yaml12_node(root, what=what)
    except RecursionError as exc:
        raise InvalidCandidateError(f"{what} is nested too deeply to parse") from exc


def _yaml_error_where(exc: yaml.YAMLError, line_offset: int = 0, *, block_name: str) -> str:
    """Describe *where* a ``YAMLError`` happened, using nothing derived from the document.

    The rejection message reaches the browser — ``list_skills`` surfaces it as a skill's
    ``frontmatter_error`` — so it must satisfy invariant 4. Interpolating ``str(exc)`` did
    not: PyYAML writes the offending token into the message **prose** for at least three
    shapes, where it sits mid-line with no key anchor::

        found undefined alias 'sk-live-…'
        found duplicate anchor 'sk-live-…'; first occurrence …
        could not determine a constructor for the tag '!sk-live-…'

    :func:`redact_secret_lines` is line-anchored (it masks a ``key: value`` whose KEY looks
    secret-shaped), so it cannot reach a bare mid-line payload. Verified: all three survive
    it unmasked. A credential pasted into frontmatter therefore reached the dashboard.

    So this builds the message from the exception's **positions only** — the integer
    ``.line``/``.column`` off a mark, or ``ReaderError.position``, plus PyYAML's own class as
    the category (``ScannerError``, ``ComposerError``, …). Nothing here is derived from the
    document text, which makes it fail-closed by construction rather than by a predicate that
    has to be right about every message PyYAML will ever emit. Masking the quoted run instead
    was considered and rejected: an unquoted token in a future release would leak, and an
    unanchored sweep over the prose over-masks the useful part — the same dead end #1379
    records.

    ⚠️ **Only ``.line`` and ``.column`` are safe to touch on a mark.** A ``yaml.error.Mark``
    is an object, not an offset: it holds ``.buffer`` — the WHOLE document — and its
    ``__str__``/``get_snippet()`` render a source snippet. Interpolating the mark itself
    (``f"{mark}"``) would re-leak everything this function exists to withhold.

    ``line_offset`` shifts the reported line so it names the line in the FILE, not in the
    header slice: :func:`load_frontmatter_yaml`'s callers hand it ``FRONTMATTER_RE.group(1)``,
    which begins after the opening ``---`` fence. Without it every message pointed one line
    above the fault, and with the prose gone that number is all the operator has.

    ``block_name`` names the coordinate space the ``ReaderError`` branch counts characters in,
    and is **keyword-required with no default** so a new caller cannot inherit a wrong one:
    ``ops.run_doctor`` parses a whole ``clauster.yml`` (#1395), where "of the frontmatter
    block" would name a thing the file does not have.

    The cost is the ``problem`` phrase. The operator still gets the category, the position,
    and ``content`` in the editor beside it. Positions are reported 1-based to match PyYAML's
    own ``str()`` and any editor.
    """
    kind = type(exc).__name__
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        # Defence, not a live alternative: every error `safe_load` can raise sets
        # `problem_mark` (scanner/parser/composer/constructor all use the 4-arg
        # MarkedYAMLError form). The short-arg raises live in the emitter/representer/
        # serializer/resolver, which `safe_load` never touches.
        mark = getattr(exc, "context_mark", None)
    if mark is not None:
        where = f"line {mark.line + 1 + line_offset}, column {mark.column + 1}"
        other = getattr(exc, "context_mark", None)
        if other is not None and (other.line, other.column) != (mark.line, mark.column):
            # `context_mark` means different things per shape and this seam deliberately does
            # not know which error it is holding — that is what makes it trustworthy. For an
            # unterminated quote it is where the construct opened; for a duplicate anchor it is
            # the FIRST occurrence. So the label is shape-neutral: "started at" would be a lie
            # on the duplicate-anchor shape, which is one of the three this fix exists for.
            # Both numbers are the ones the operator needs either way.
            line, column = other.line + 1 + line_offset, other.column + 1
            where += f" (see also line {line}, column {column})"
        return f" ({kind} at {where})"
    position = getattr(exc, "position", None)
    if isinstance(position, int):
        # `ReaderError` is the real no-mark shape, and not hypothetical: a control character
        # pasted into frontmatter (terminal output, an escape sequence) raises it. It carries
        # a plain character offset instead of a mark — positions-only by definition.
        #
        # Named as an offset into whatever `block_name` says was handed to `safe_load`, which
        # for the frontmatter callers is the header SLICE and not the file: `.position` indexes
        # that string, and `line_offset` cannot convert it — the shift is the length of the
        # opening fence, which varies (`---\n` vs `---\r\n`, plus the trailing whitespace
        # `FRONTMATTER_RE` tolerates) and this seam does not see it. Saying which coordinate
        # space it is beats sending an operator counting from the top of the file a few
        # characters wrong. `run_doctor` hands over a whole file, so it says so.
        return f" ({kind} at character {position} of the {block_name})"
    return f" ({kind})"


def _json_unsafe(node: Any) -> str | None:
    """Reason ``node`` cannot cross the JSON response path, or ``None`` if it can.

    ``safe_load`` builds four scalar shapes that pass every parse and structural guard and
    then raise on the route's serializer — the response body is
    ``json.dumps(jsonable_encoder(obj), allow_nan=False, ensure_ascii=False).encode("utf-8")``
    (Starlette's ``JSONResponse``) — or, for a huge int in KEY position, inside
    :func:`redact_secrets`' ``str(k)`` before any serializer runs (#1415):

    * a non-finite float (``.nan``/``.inf``/``-.inf``): ``allow_nan=False`` makes ``json.dumps``
      raise ``ValueError``.
    * an int whose decimal length exceeds :func:`sys.get_int_max_str_digits`: ``str(int)``
      raises, felling both ``json.dumps`` and ``redact_secrets``' key stringification. A hex
      literal reaches this size where the same value in decimal is refused by ``safe_load``
      itself. Measured by ``bit_length``, never by ``str(node)``, because forming that string
      is the raise this guard avoids — the estimate (``log10(2)`` as a ratio of integers,
      rounded up) is never short, like :func:`_scalar_chars`, at the cost of refusing an int
      of exactly the limit's digit count on the rare bit-length that rounds up by one. When
      the limit is DISABLED (``get_int_max_str_digits()`` returns ``0``), ``str(int)`` never
      raises, so no int is refused.
    * a ``str`` holding a lone surrogate code point (U+D800 to U+DFFF): JSON accepts it, but
      the ``.encode("utf-8")`` of the response body raises ``UnicodeEncodeError``.
    * ``!!binary`` bytes that are not valid UTF-8: ``jsonable_encoder`` raises
      ``UnicodeDecodeError`` decoding them for the response.
    """
    if isinstance(node, bool):
        return None  # a bool is an int subclass, and serializes fine
    if isinstance(node, float):
        if not math.isfinite(node):
            return "a non-finite float (.nan/.inf) that JSON cannot represent"
        return None
    if isinstance(node, int):
        limit = sys.get_int_max_str_digits()
        if limit and node.bit_length() * 30_103 // 100_000 + 1 > limit:
            return "an integer too large for the interpreter to serialize"
        return None
    if isinstance(node, str):
        try:
            node.encode()
        except UnicodeEncodeError:
            return "a string with a lone surrogate that UTF-8 cannot encode"
        return None
    if isinstance(node, bytes):
        try:
            node.decode()
        except UnicodeDecodeError:
            return "a !!binary value whose bytes are not valid UTF-8"
        return None
    return None


def _first_json_unsafe(value: Any) -> str | None:
    """First :func:`_json_unsafe` reason among ``value``'s scalars, KEYS included, or None.

    Walks keys as well as values (:func:`_emitted_children`) so a huge int in a ``?``-explicit
    or ``!!omap`` KEY — which reaches ``str(k)`` in :func:`redact_secrets` before any
    serializer, and whose ``?`` syntax bypasses PyYAML's 1024-character simple-key cap
    (#1415) — is refused too, not only a value-position one.

    Iterative, and runs after :func:`_is_self_referential`, for the same reason as
    :func:`_expands_beyond`: the acyclic structure bounds the walk, and ``seen`` keeps a
    shared (aliased) subtree from being re-walked.
    """
    seen: set[int] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, _YAML_CONTAINERS):
            if id(node) in seen:
                continue
            seen.add(id(node))
            stack.extend(_emitted_children(node))
            continue
        if (reason := _json_unsafe(node)) is not None:
            return reason
    return None


#: What a check on an already-parsed header can raise when PyYAML's own loader and the
#: check read a node differently: the classes the parse itself can raise (see
#: :func:`load_frontmatter_yaml`), plus a number past a double (``OverflowError``) and a
#: value of a type the check did not expect (``TypeError``).
_CHECK_FAILURES = (
    yaml.YAMLError,
    ValueError,
    OverflowError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
)


@contextlib.contextmanager
def refuse_check_failures(what: str) -> Iterator[None]:
    """Turn a crash in a check of a parsed frontmatter header into a refusal.

    The checks that compare PyYAML's reading with the CLI's walk the composed node tree
    themselves, so a node shape PyYAML's loader treats specially can make one raise after the
    parse catch: a 500 on the write, on the editor read, and on every listing that holds the
    file (three rounds of Greptile on PR 1810). Every such check runs inside this, and
    :class:`InvalidCandidateError` passes through unchanged. Fails closed: it only turns a
    crash into a refusal. The message names the class only, never the payload, which can
    quote the document (invariant 4). A WARNING log line records the class and the stack
    frames, so a real bug in a check leaves a trace; it leaves out the exception message
    for the same reason.
    """
    try:
        yield
    except InvalidCandidateError:
        raise
    except RecursionError as exc:
        raise InvalidCandidateError(f"{what} is nested too deeply to check") from exc
    except _CHECK_FAILURES as exc:
        # format_tb gives the frames only (file, line, code), never str(exc).
        _log.warning(
            "a check of %s raised %s and was refused; stack:\n%s",
            what,
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)).rstrip(),
        )
        raise InvalidCandidateError(
            f"{what} has YAML this editor cannot compare with what Claude Code reads "
            f"({type(exc).__name__}). Quote the unusual keys and values, or remove them"
        ) from exc


def _refuse_after_load(
    header: str, root: yaml.Node | None, value: Any, *, what: str, line_offset: int
) -> None:
    """Refuse a parsed header no consumer can walk, or one the CLI reads differently.

    The post-load half of :func:`load_frontmatter_yaml`, which documents each rejection;
    it runs inside :func:`refuse_check_failures`.
    """
    if _is_self_referential(value):
        # Well-formed YAML that no consumer can finish walking — see :func:`_is_self_referential`.
        # Rejecting here is the fail-closed direction: it stops the write, so such a document
        # never reaches disk. A document an EARLIER release wrote still reads back — `_read_agent`,
        # `_list_agents` and `list_skills` each catch this error around the parse and degrade the
        # derived frontmatter field while still surfacing `content`, so the operator can see and
        # repair the file. That is why no second guard is needed in `redact_secrets`.
        raise InvalidCandidateError(f"{what} contains a self-referential YAML alias")
    if _expands_beyond(value, MAX_EXPANDED_CHARS):
        # Acyclic, so the check above passes it, and a few hundred bytes long, so every byte
        # cap passes it — but a `&a`/`*a` pyramid expands to more than any consumer can walk or
        # serialize (#1393). Same fail-closed shape and same degradation on read as the cycle
        # rejection above; see :func:`_expands_beyond` for why memoizing the consumers is not
        # enough on its own.
        # Names the cap, like every sibling cap on this tier (`content is N bytes, over the
        # M byte cap`). The counted SIZE is deliberately not named: `_expands_beyond`
        # short-circuits the moment it passes the limit, so it does not have one to report,
        # and finishing the count to produce a nicer message is the work this guard exists to
        # refuse. Nothing here comes from the document — invariant 4.
        raise InvalidCandidateError(
            f"{what} expands past the {MAX_EXPANDED_CHARS} character cap through its YAML aliases"
        )
    if (reason := _first_json_unsafe(value)) is not None:
        # Parses and fits every size guard, but a scalar in it cannot cross the JSON
        # response path (#1415): the route would 500 where this tier's contract is 422.
        # Rejecting at the seam covers KEY positions too, which a coerce-just-before-the-
        # response fix misses — a huge int in a key hits `str(k)` in `redact_secrets` before
        # any serializer. The reason is a static class label, never the offending scalar —
        # invariant 4.
        raise InvalidCandidateError(f"{what} contains {reason}")
    if (where := _yaml12_refuses(header, root)) is not None:
        # Positions only — invariant 4.
        raise InvalidCandidateError(
            f"{what} has syntax at line {where[0] + 1 + line_offset}, column {where[1] + 1} "
            "that YAML 1.1 and the YAML 1.2 that Claude Code reads see differently: a lone "
            "carriage return, a '#' with no space before it, a space or tab before a '#' "
            "inside a value, a quoted value that goes on at column 0, or a repeated key"
        )
    if root is not None and isinstance(value, (dict, list)):
        # The graph composed above; the load already bounded nesting, aliases and merges.
        # Positions only in the message, never the scalar — invariant 4.
        nested = _first_nested_yaml11_number(root)
        if nested is not None:
            mark = nested.start_mark
            raise InvalidCandidateError(
                f"{what} has a nested value at line {mark.line + 1 + line_offset}, column "
                f"{mark.column + 1} that YAML 1.1 reads as a boolean or a number and the YAML "
                "1.2 that Claude Code reads does not, or not as the same number (yes, on, "
                "010, 0b101, 1_000 and 1:30 are such spellings, and so is a number past "
                "the range of a JavaScript number, about 1.8e308). Quote it, or write true, "
                "false or a plain decimal inside that range"
            )


def _refuse_version_split(text: str, *, what: str, line_offset: int) -> None:
    """Refuse (422) ``text`` when :func:`_version_split` finds a token the two versions split.

    Positions, and for an anchor one of five fixed punctuation marks, only (invariant 4).
    """
    split = _version_split(text)
    if split is None:
        return
    where = f"line {split.line + 1 + line_offset}, column {split.column + 1}"
    if split.anchor:
        raise InvalidCandidateError(
            f"{what} has an anchor ('&name') or an alias ('*name') whose name is followed "
            f"by '{split.char}' at {where}. YAML 1.1 ends the name there and the YAML 1.2 "
            "that Claude Code reads keeps the character in the name, so the two read "
            "different values. Put a space after the name, or quote the value"
        )
    raise InvalidCandidateError(
        f"{what} has a '?' at {where} inside a '{{...}}' or '[...]' value. YAML 1.1 reads "
        "it as the start of a key and the YAML 1.2 that Claude Code reads as text, for "
        "example in a url with a query such as '?k=v'. Put the value in quotes"
    )


def load_frontmatter_yaml(header: str, *, what: str, line_offset: int = 0) -> Any:
    """``safe_load`` a frontmatter ``header``, mapping every failure to a rejection.

    The shared YAML seam behind both ``parse_frontmatter`` implementations, for the same
    reason :data:`FRONTMATTER_RE` is shared: each surface names itself via ``what``
    (``"frontmatter"`` / ``"SKILL.md frontmatter"``) but the *contract* — only
    :class:`InvalidCandidateError` escapes — is enforced in one place.

    ``safe_load`` never evaluates the document (no ``python/object`` construction), but
    the composer and ``SafeConstructor`` can raise outside :class:`yaml.YAMLError`, and
    each escape used to reach the route as a 500 on a path documented to fail as a 422:

    * ``RecursionError`` — deeply-nested flow collections overflow the composer before it
      can raise ``YAMLError`` (#1326). Flow nesting is now refused before the parse, so
      deep block nesting is what can still reach it.
    * A resolvable **explicit tag** whose scalar does not fit it (#1354): ``!!int x`` and
      ``!!float x`` raise ``ValueError``, ``!!bool x`` a ``KeyError``, ``!!timestamp x``
      an ``AttributeError`` (``construct_yaml_timestamp`` calls ``.groupdict()`` on an
      unchecked ``re.match``), and an **empty or all-underscore scalar** under ``!!int``
      / ``!!float`` an ``IndexError`` — both constructors index the scalar before
      parsing it. Every *other* tag already fails as a ``ConstructorError``, which is a
      ``YAMLError``. Caught only around the ``safe_load`` call itself, so nothing beyond
      the parse is swallowed. The checks that walk the composed tree themselves run inside
      :func:`refuse_check_failures`, which maps the same classes (and ``OverflowError`` and
      ``TypeError``) to a refusal that names the class.

    The bullets record where each class was SEEN, not a proof of exhaustiveness — the
    fuzz harness (``fuzz/parse_frontmatter_fuzzer.py``) is what hunts for members this
    tuple is still missing; a new one belongs in the tuple below, not in a wider
    blanket ``except``.

    All of them are the same structural verdict — we could not parse the header, so we
    refuse to act on it. Fails closed: this only ever converts a crash into a rejection,
    never a rejection into an accept.

    One rejection comes before any parse: flow collections nested past
    :data:`MAX_NESTING_DEPTH` (:func:`refuse_deep_flow`), because each parse of such a
    header costs its size times its depth, and one save parses it many times (TASK-502).

    Three rejections are NOT parse failures. A header that parses fine but builds a
    self-referential structure (:func:`_is_self_referential`) is refused after the load,
    because no consumer can finish walking it; so is one that parses fine but expands past
    :data:`MAX_EXPANDED_CHARS` through its aliases (:func:`_expands_beyond`), because no
    consumer can finish serializing it; and so is one that parses fine but holds a scalar
    the JSON response path cannot represent (:func:`_first_json_unsafe`), because that
    scalar would 500 the route where this tier's contract is 422 (#1415).

    Six more rejections come from the CLI, not from PyYAML (TASK-449.6). PyYAML reads YAML
    1.1 and the CLI's loader (2.1.318) reads YAML 1.2, behind its own fence regex. A header
    the two would read differently is refused, because this tier would then check one
    document while Claude Code runs another. The sixth is a nested boolean or number with a
    YAML 1.1-only spelling (:func:`_first_nested_yaml11_number`); the other five are:

    * a NEL, LINE SEPARATOR or PARAGRAPH SEPARATOR (:data:`_YAML11_ONLY_LINE_BREAKS`), a line
      break to YAML 1.1 only;
    * the text ``---`` anywhere in the header: the CLI ends the frontmatter at the first
      ``---`` it finds, even mid-line, where :data:`FRONTMATTER_RE` needs a fence line;
    * a ``?`` inside a flow collection that YAML 1.2 reads as text and PyYAML as a key
      marker (:func:`_version_split`), such as an unquoted url with a query string;
    * an anchor or alias name followed by a character that ends it for PyYAML only
      (:func:`_version_split` too), such as ``&https://x/a hello`` (TASK-573);
    * an alias to a node that encloses it, through a merge key (``a: &a {<<: *a}``). PyYAML
      drops that merge without a word; the CLI's loader refuses the whole header and then
      reads every field from a re-quoted copy.

    ``line_offset`` is added to any line number the rejection reports, so a caller passing a
    slice of a larger file can have the message name the line in the FILE. Both
    ``parse_frontmatter`` implementations pass ``1``: they hand us ``FRONTMATTER_RE.group(1)``,
    which begins after the opening ``---`` fence — exactly one line in.
    """
    refuse_deep_flow(header, what=what, line_offset=line_offset)
    for char in _YAML11_ONLY_LINE_BREAKS:
        if char in header:
            # The code point only, never the text around it — invariant 4.
            raise InvalidCandidateError(
                f"{what} contains U+{ord(char):04X}, a line break to YAML 1.1 but not to the "
                "YAML 1.2 that Claude Code reads. Remove it"
            )
    if "---" in header:
        raise InvalidCandidateError(
            f"{what} contains '---' before its closing fence. Claude Code ends the "
            "frontmatter at the first '---', even in the middle of a line or in quotes. "
            "Reword it"
        )
    # Before the retry text: the CLI reads such a header as written when YAML 1.2 can, and
    # only YAML 1.2 can tell. So refuse it, even where the CLI would take the retry and read
    # it alike (TASK-530, TASK-573).
    _refuse_version_split(header, what=what, line_offset=line_offset)
    # The text the CLI parses: the header itself, or its re-quoted, tab-fixed retry when the
    # header is not valid YAML (TASK-449.6). Every check below reads that same text. Line
    # numbers do not move, so a mark still names the line in the file; a column after a
    # re-quoted value or a replaced tab can be off by the characters the retry added.
    try:
        # In the try: a header nested past the cap raises a YAMLError here. The scan at the
        # top refuses it first, and this keeps it a 422 if that order ever changes.
        written, header = header, cli_frontmatter_text(header)
        if header != written:
            # The scan of the written header stops at its first scanner error, and the retry
            # quotes only top-level values: a split nested below that error reaches the CLI's
            # YAML 1.2 in the retry text, so that text is checked too (TASK-573).
            _refuse_version_split(header, what=what, line_offset=line_offset)
        # A merge key flattens at *construction* time, so — unlike the alias pyramid #1393
        # whose blow-up is post-parse — a merge-key pyramid detonates inside ``safe_load``
        # itself, before any post-parse guard can run (#1417). Compose the node graph first
        # (linear, no flattening) and refuse a mapping that would flatten past the pair cap.
        # Not gated on a `<<` in the text any more (TASK-449.6): `!!merge x :`, the verbatim
        # `!<tag:yaml.org,2002:merge>` and a `%`-escaped tag are merge keys too. Every walk
        # below reads this one composed graph. ``compose`` raises the same
        # ``YAMLError``/``RecursionError`` ``safe_load`` would, mapped below.
        root = yaml.compose(header, Loader=FrontmatterLoader)
        with refuse_check_failures(what):
            if root is not None and _merge_expands_beyond(root, MAX_MERGE_EXPANDED_PAIRS):
                raise InvalidCandidateError(
                    f"{what} expands past the {MAX_MERGE_EXPANDED_PAIRS} pair cap "
                    f"through its YAML merge keys"
                )
            # Only a merge key can hide such an alias: without one, an alias to an enclosing
            # node is a cycle, and `_is_self_referential` refuses it after the load, with its
            # own message.
            if root is not None and _has_enclosing_alias(root) and _has_merge_key(root):
                raise InvalidCandidateError(
                    f"{what} has an alias to a node that encloses it, which the YAML 1.2 "
                    "that Claude Code reads refuses. Remove the self-reference"
                )
        value = load_frontmatter(header)
    except yaml.YAMLError as exc:
        raise InvalidCandidateError(
            f"{what} is not valid YAML"
            f"{_yaml_error_where(exc, line_offset, block_name='frontmatter block')}"
        ) from exc
    except RecursionError as exc:
        raise InvalidCandidateError(f"{what} is nested too deeply to parse") from exc
    except (ValueError, KeyError, AttributeError, IndexError) as exc:
        # The class name ONLY — never the exception's payload. PyYAML embeds the offending
        # scalar in the unfitting-value shapes ("KeyError('<the value>')"), and this message is
        # surfaced to the browser as a skill's ``frontmatter_error``, so echoing it would
        # put a credential pasted into a frontmatter value straight onto the dashboard:
        # :func:`redact_secret_lines` scans line-anchored ``key: value`` pairs, and a bare
        # payload sits mid-line where that scanner cannot reach it.
        #
        # The ``YAMLError`` branch above no longer interpolates ``exc`` either (#1369): it
        # used to, on the theory that its mark re-emits the source line with its key intact
        # for the redactor to mask — the common shape, but not a guarantee. PyYAML also
        # writes the token into message *prose* ("found undefined alias 'X'", duplicate
        # anchor, unknown tag), mid-line and unreachable by the line-anchored scanner. Both
        # branches are now positions-and-class-name only; see :func:`_yaml_error_where`.
        raise InvalidCandidateError(
            f"{what} has a YAML tag its value does not satisfy ({type(exc).__name__})"
        ) from exc
    with refuse_check_failures(what):
        _refuse_after_load(header, root, value, what=what, line_offset=line_offset)
    return value


def load_settings_json_obj(raw: bytes) -> dict[str, Any]:
    """Parse ``raw`` bytes as a JSON object, returning ``{}`` for empty/whitespace.

    Shared by the child surfaces to parse an existing settings/config file before
    merging into it. A non-object or malformed JSON is a structural error (→ caller
    maps to 422): we will not overwrite a file we could not parse.
    """
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        # The position only: the codec's own message quotes the offending byte, and the
        # dashboard now shows this detail in the load banner (TASK-512).
        raise InvalidCandidateError(
            f"existing settings file is not valid UTF-8 (at byte {exc.start})"
        ) from exc
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidCandidateError(f"existing settings file is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        # Deeply-nested JSON overflows CPython's recursive scanner and raises RecursionError
        # on every supported interpreter, and RecursionError is not a ValueError — so
        # without this arm it escapes the handler above and leaves this function raising
        # outside its documented contract. (The scanner's message changed from "maximum
        # recursion depth exceeded" on <=3.13 to "Stack overflow" on 3.14+, but not the
        # type, so this arm is needed on every version.) Fail closed as the same structural
        # error: we still refuse to overwrite it.
        raise InvalidCandidateError(
            "existing settings file is nested too deeply to parse"
        ) from exc
    except ValueError as exc:
        # json builds an int literal with int(<digits>), which raises a plain ValueError
        # (NOT a JSONDecodeError, though JSONDecodeError subclasses it) once the decimal length
        # passes sys.get_int_max_str_digits(). It escaped the handler above and left this
        # function raising outside its documented contract, 500ing the read route where this
        # tier's contract is 422 (#1449). Fail closed as the same structural rejection. Class
        # name only, never `exc`: its message names the digit count, and this string is surfaced
        # to the browser, so echoing it would put a huge value pasted into settings.json onto the
        # dashboard (invariant 4). It is the parse-time twin of the _first_json_unsafe int reason.
        raise InvalidCandidateError(
            "existing settings file contains an integer too large for the interpreter to serialize"
        ) from exc
    if not isinstance(data, dict):
        raise InvalidCandidateError("existing settings file is not a JSON object")
    if (reason := _first_json_unsafe(data)) is not None:
        # Parses and is an object, but a scalar in it cannot cross the JSON response path
        # (#1449): a non-finite float — the bare NaN/Infinity/-Infinity literals json accepts by
        # default AND an overflowing magnitude like 1e400 that parses straight to inf — or a
        # lone-surrogate string the response body's UTF-8 encode rejects. Either 500s the read
        # route where this tier's contract is 422. Same class and same guard PR 1448 welded onto
        # the YAML seam (:func:`load_frontmatter_yaml`); JSON keys are always strings, so the
        # KEY-position huge int that motivated the walk there cannot occur here. The reason is a
        # static class label, never the offending scalar — invariant 4.
        raise InvalidCandidateError(f"existing settings file contains {reason}")
    return data


def render_json(data: dict[str, Any]) -> str:
    """Render ``data`` as pretty JSON with a trailing newline (matches CLI style).

    Fail closed on a non-finite number (``inf``, ``-inf``, ``NaN``): ``json.dumps`` would
    write ``Infinity``/``NaN``, which is not JSON, and the next read of the file (by
    Clauster or by Claude Code) would refuse it whole. ``allow_nan=False`` makes that an
    :class:`InvalidCandidateError` (→ 422) raised before the atomic writer replaces the
    file, so nothing is written. Every settings-file surface renders through here: hooks,
    MCP (project ``.mcp.json``), skill overrides, settings and permissions.
    """
    try:
        return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError as exc:
        raise InvalidCandidateError(
            "the config holds a number JSON cannot store (Infinity or NaN)"
        ) from exc


def project_settings_path(project_dir: Path) -> Path:
    """Return the project-scope settings file path (``<project>/.claude/settings.json``)."""
    return project_dir / ".claude" / "settings.json"


def project_local_settings_path(project_dir: Path) -> Path:
    """Return the local-scope settings file path (``<project>/.claude/settings.local.json``).

    Mirrors :func:`project_settings_path` for the third (local) scope: a real file
    that is **you, this project only** — never shared, never committed (see
    :func:`ensure_gitignored`, which the local-scope writers call *before* their write,
    since that write drops a secret-bearing ``.bak``). Same stale-hash / atomic-write
    discipline as the project file.
    """
    return project_dir / ".claude" / "settings.local.json"


def ensure_gitignored(
    project_dir: Path, relative_path: str, *, ignore_backup_sibling: bool = False
) -> None:
    """Idempotently append ``relative_path`` to ``<project_dir>/.gitignore``.

    Mirrors Claude Code's own behavior: a project-local file (``.claude/settings.local
    .json``, ``CLAUDE.local.md``) is private to the operator and must never be
    accidentally committed.

    **Call order depends on whether the writer takes a backup.** The four
    ``settings.local.json`` writers call this **before** their write: that write drops a
    ``<name>.bak`` holding the PREVIOUS (unredacted) ``env`` values, so an ignore that
    failed afterwards would leave a secret-bearing file trackable. Ignoring first is the
    fail-closed order, at the cost of a failed write (stale-hash 409, malformed-JSON 422)
    leaving a ``.gitignore`` entry for a file that was not created — harmless, and this
    call is exact-line idempotent so the later successful write is a no-op here.
    :func:`clauster.claude_md.write_local` legitimately still calls this *after* its write,
    because its writer takes no backup and so has no such window. Shape validation
    (:func:`validate_candidate`) runs before either order, so a 422 for a malformed
    candidate still never reaches ``.gitignore``.

    ``ignore_backup_sibling`` additionally ignores the ``<relative_path>.bak``
    sibling. The backup-taking JSON writers reach
    :func:`~clauster.claude_json._atomic_write_json`, which — on an overwrite — drops
    a one-time ``<name>.bak`` holding the *previous* file contents beside the target.
    For the secret-bearing ``settings.local.json`` that snapshot can carry the prior
    ``env`` map (API keys and the like), so ignoring only the file itself lets the
    plaintext backup be committed and pushed. Ignoring the sibling up front closes
    that gap before the ``.bak`` is ever created. Callers whose writer takes no backup
    (``CLAUDE.local.md`` is replaced without one) leave this off, so no phantom
    ``.bak`` entry is added for a file that never exists.

    Idempotent: an entry already covered by an existing rule or exact line
    (surrounding whitespace ignored) is left untouched — no redundant append, and
    the existing content is never rewritten or reordered (only ever appended to).
    A missing ``.gitignore`` is created. An ancestor directory rule (e.g. ``/.claude``,
    ``.claude/``, ``.claude``, or ``foo/``) or an exact match skips the append as a
    no-op (#1484).
    """
    gitignore = project_dir / ".gitignore"
    try:
        existing = gitignore.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    wanted = [relative_path]
    if ignore_backup_sibling:
        wanted.append(relative_path + ".bak")
    missing = [entry for entry in wanted if not _is_gitignored_by_existing_rules(entry, existing)]
    if not missing:
        return
    with gitignore.open("a", encoding="utf-8") as fh:
        if existing and not existing.endswith("\n"):
            fh.write("\n")
        for entry in missing:
            fh.write(entry + "\n")


def _is_gitignored_by_existing_rules(relative_path: str, existing_content: str) -> bool:
    """Check whether ``relative_path`` is already covered by a rule in ``existing_content``.

    Conservative, not a full gitignore engine: only returns True when an
    existing rule clearly covers the target without being overridden by a
    subsequent negation (``!``) rule. When in doubt or if an override might
    leave the path tracked, returns False so the caller can safely append (#1484).

    Recognizes:
    - Exact line matches (with or without a leading slash, surrounding whitespace ignored).
    - Ancestor directory rules (e.g. ``/.claude``, ``.claude/``, ``.claude``, ``foo/``, ``a/b/``).
    - Basename wildcards (e.g. ``*.bak``).
    - Negation lines (``!pattern``) that un-ignore the target path.
    """
    norm_target = relative_path.replace("\\", "/").strip().lstrip("/")
    if not norm_target:
        return False

    parts = norm_target.split("/")
    filename = parts[-1]
    dir_components = set(parts[:-1])

    is_ignored = False

    def _rule_matches(rule_text: str, *, negation: bool = False) -> bool:
        """Return whether one gitignore rule matches the normalized target path."""
        clean_rule = rule_text.lstrip("/")
        if clean_rule == norm_target:
            return True

        clean_dir = rule_text.rstrip("/")
        if rule_text.startswith("/"):
            anchored_dir = rule_text[1:].rstrip("/")
            if norm_target == anchored_dir or norm_target.startswith(anchored_dir + "/"):
                return True
        elif "/" in clean_dir:
            if norm_target == clean_dir or norm_target.startswith(clean_dir + "/"):
                return True
        else:
            if clean_dir in dir_components or norm_target == clean_dir:
                return True

        # Basename wildcard (no slash in rule, e.g. *.bak, *.json)
        if "/" not in rule_text and fnmatch.fnmatchcase(filename, rule_text):
            return True

        # Path-based wildcard (contains a slash, e.g. .claude/*.json, **/settings.local.json).
        # Only trust it for a NEGATION. `fnmatch` drops git's leading-slash anchor and its `*`
        # crosses `/`, so a POSITIVE slash-wildcard can report coverage git does not give -- e.g.
        # `/*.json` is root-only in git, but `fnmatch` matches `.claude/settings.local.json` --
        # which would wrongly SKIP the append and leave a secret-bearing file tracked (#1484). A
        # negation match only CLEARS `is_ignored`, so over-matching there just appends, the safe
        # direction; a positive slash-wildcard over-appends instead, which is also safe.
        if negation and "/" in rule_text:
            if fnmatch.fnmatchcase(norm_target, clean_rule):
                return True
            if "/**/" in clean_rule and fnmatch.fnmatchcase(
                norm_target, clean_rule.replace("/**/", "/")
            ):
                return True
            if clean_rule.startswith("**/"):
                sub_pattern = clean_rule[3:]
                if (
                    fnmatch.fnmatchcase(norm_target, sub_pattern)
                    or fnmatch.fnmatchcase(filename, sub_pattern)
                    or (
                        "/**/" in sub_pattern
                        and (
                            fnmatch.fnmatchcase(norm_target, sub_pattern.replace("/**/", "/"))
                            or fnmatch.fnmatchcase(filename, sub_pattern.replace("/**/", "/"))
                        )
                    )
                ):
                    return True

        return False

    for line in existing_content.splitlines():
        raw_rule = line.strip()
        if not raw_rule or raw_rule.startswith("#"):
            continue

        rule = raw_rule.replace("\\", "/")
        if rule.startswith("!"):
            neg_rule = rule[1:].strip()
            if _rule_matches(neg_rule, negation=True):
                is_ignored = False
        else:
            if _rule_matches(rule):
                is_ignored = True

    return is_ignored


def write_settings_subtree(
    path: Path,
    subtree_key: str,
    incoming: Any,
    expected_hash: str | None,
    *,
    merge: Callable[[Any, Any], Any] | None = None,
) -> None:
    """Locked write of a named subtree of a settings/config JSON file, fail-closed.

    Shared writer used by the child config-write surfaces (MCP #688, permissions #689,
    hooks #690) to avoid duplicating the stale-hash / parse / merge / render pipeline:

    1. Under the lock, read the current bytes.
    2. Stale-hash guard (→ 409 :class:`StaleConfigWriteError`): a ``None`` hash is the
       legitimate first-write path; an existing file refuses an unguarded overwrite.
    3. Parse the bytes (→ 422 :class:`InvalidCandidateError` on malformed JSON).
    4. Merge: if ``merge`` is given, call ``merge(incoming, current[subtree_key])`` so
       the MCP surface can run :func:`merge_redacted` (keep-stored sentinel handling);
       otherwise set ``current[subtree_key] = incoming`` directly.
    5. Atomic replace via the shared :func:`~clauster.claude_json.locked_replace_json_file`
       machinery (``flock`` + ``.bak`` + ``mkstemp`` + ``os.replace``).

    The caller must have already run the capability gate, type-the-name confirm, path
    containment, and structural validation — this helper trusts an already-validated
    ``incoming``.
    """

    def _mutate(current_bytes: bytes) -> dict[str, Any]:
        """Check the expected hash, then merge ``incoming`` into the target subtree."""
        if expected_hash is None:
            if current_bytes:
                raise StaleConfigWriteError(f"{path.name} already exists; a hash is required")
        elif hash_bytes(current_bytes) != expected_hash:
            raise StaleConfigWriteError("config file changed on disk since it was loaded")
        current = load_settings_json_obj(current_bytes)
        stored = current.get(subtree_key)
        current[subtree_key] = merge(incoming, stored) if merge is not None else incoming
        return current

    locked_replace_json_file(path, _mutate, render=render_json)
