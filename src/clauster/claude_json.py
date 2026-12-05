"""Shared locked read-modify-write of ``~/.claude.json`` (the trust/config-write primitive).

The ``claude`` CLI, the workspace-trust writer (:mod:`clauster.trust`), and the
config-write trust tier (#347/#687) all read-modify-write the **same**
``~/.claude.json``. This module owns the one hardened machinery they share so a
second, subtly-different JSON writer never gets hand-rolled:

* **Atomic replace** (unique ``mkstemp`` temp + ``os.replace``) so no reader ever
  sees a half-written file, and every key clauster doesn't touch is preserved.
* **An advisory ``flock``** (:func:`_locked`) held across the whole
  read-modify-write, so the read and the replace are one critical section.
  Without it two writers can interleave read → read → write → write and the
  second silently clobbers the first's change (a lost update). The lock fully
  serializes clauster's own concurrent writers and shrinks the window against the
  CLI to the near-zero gap between our read-under-lock and replace. (The CLI does
  not take this lock, so it cannot be eliminated entirely — but the atomic
  replace keeps even a lost update from corrupting the file.)
* **A one-time ``.bak``** taken before the first modification.

This was factored verbatim out of :mod:`clauster.trust` (behavior-preserving) so
both trust and config-write build their per-operation mutation on the identical
primitive. :func:`update_claude_json` is the subtree-merge entry: a caller mutates
only its own subtree in place and every other key is preserved — never serialize a
whole-file blob over the top.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePath

from . import atomicio

_log = logging.getLogger("clauster.claude_json")


def _is_posix() -> bool:
    """Return whether POSIX file-mode semantics apply (False on Windows).

    A seam over ``os.name == "posix"`` so the non-POSIX atomic-write branch is testable on
    a POSIX host without monkeypatching ``os.name`` itself (which would break ``tempfile``).
    """
    return os.name == "posix"


def _is_windows() -> bool:
    """Return whether the ``claude`` CLI's Windows project-key form applies.

    A seam over ``sys.platform == "win32"`` so a POSIX test can drive the Windows key
    form by patching THIS, instead of ``sys.platform`` (an interpreter-wide singleton).
    """
    return sys.platform == "win32"


def claude_project_key(resolved: PurePath) -> str:
    r"""Return the ``~/.claude.json`` ``projects`` key the ``claude`` CLI uses for a path.

    Mirrors the CLI's own key function (2.1.337): on Windows it replaces every ``\``
    with ``/`` (``C:\proj`` → ``C:/proj``), elsewhere the path string is the key as is.
    The CLI then looks the key up exactly, so a ``C:\proj`` key is never read there
    (TASK-618). ``resolved`` must already be resolved; this does no I/O. A POSIX key is
    ``str(resolved)`` byte for byte, even when a file name holds a literal ``\``.
    """
    key = str(resolved)
    return key.replace("\\", "/") if _is_windows() else key


@contextlib.contextmanager
def _locked(claude_json: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock for a read-modify-write of ``claude_json``.

    Two layers, taken in the project-wide order (in-process first, cross-process second,
    so these writers can never deadlock against the CLAUDE.md / config-file ones):

    * :func:`atomicio.inproc_path_lock` serializes THIS process's own concurrent writers
      of the same file on every OS — the only guard on Windows, where ``fcntl.flock`` is
      unavailable.
    * :func:`atomicio.cross_process_lock` adds the POSIX advisory ``flock`` that also
      serializes *other* clauster processes. Its lock file lives in the deployment state
      dir (:func:`atomicio.configure_lock_dir`), keyed by the target's realpath — the same
      primitive the CLAUDE.md and config-file writers already use (#915). It is
      deliberately NOT a ``<file>.lock`` sidecar beside the target: for a project
      ``.claude/settings.json`` or ``.mcp.json`` that artifact landed inside the user's
      git-tracked tree (#1171). The lock file is never unlinked — deleting it is the
      ``flock``+``unlink`` inode race the pattern exists to avoid.

    Keying by the state dir narrows the cross-process guarantee to ONE deployment: two
    clauster deployments with different ``state_dir``s writing the same file no longer
    mutually exclude (the accepted #915 trade-off — clauster is single-deployment by
    design). Where no lock dir is configured the flock is skipped with a one-time WARNING
    — degraded loudly, never silently — and the in-process lock still holds. Neither case
    can corrupt the file: the atomic replace in :func:`_atomic_write_json` is independent
    of the lock. (Neither lock coordinates with the ``claude`` CLI, which takes no lock —
    that's the atomic replace + the caller's external-edit hash guard's job.)
    """
    with atomicio.inproc_path_lock(claude_json), atomicio.cross_process_lock(claude_json):
        yield


class ClaudeJsonUnparseable(ValueError):
    """``~/.claude.json`` exists but is not a JSON object, so Clauster will not write it.

    Raised before any write, so the file stays byte-identical: the file is Claude's, not
    ours, and a write would have replaced it with only the keys the caller touches. A
    ``ValueError`` so a caller that already treats a bad ``~/.claude.json`` as a
    ``ValueError`` keeps doing so. The message names the path and the reason, never the
    file's content.
    """

    def __init__(self, path: Path, reason: str) -> None:
        """Build the operator-facing message from ``path`` and a content-free ``reason``."""
        super().__init__(
            f"{path} exists but is not a valid JSON object ({reason}). Clauster did not "
            "change it. Repair the file or restore it from a backup, then try again."
        )


class ClaudeJsonNotFinite(ValueError):
    """An update would write a number ``~/.claude.json`` cannot keep; nothing was written.

    That is ``Infinity``, ``NaN`` or an int past the double range. JSON has no ``Infinity`` or
    ``NaN``: ``json.dumps`` writes them as bare words, and the next read of the file, by
    Clauster or by Claude Code, would refuse it whole (TASK-484). Such an int renders, but
    the CLI reads it as ``Infinity`` and the reader refuses it (TASK-583). Raised before
    the backup and the replace, so the file stays byte-identical. Only the caller's ``mutate``
    can add such a number, because :func:`_read_claude_json` refuses a file that already
    holds one (or a number it would read as one). The message names the path, never a value.
    """

    def __init__(self, path: Path) -> None:
        """Build the operator-facing message from ``path``."""
        super().__init__(
            f"Clauster did not change {path}: the update holds a number that JSON cannot "
            "store (Infinity, NaN or a number past the double-precision range)."
        )


class _NonFiniteNumber(Exception):
    """``json.loads`` met a number Clauster cannot write back (not a ``ValueError`` on purpose).

    A ``ValueError`` from a parse hook would fall into the reader's generic "cannot be
    parsed" arm; this keeps the reason specific.
    """


def _refuse_constant(_name: str) -> float:
    """``parse_constant`` hook: refuse ``Infinity``/``-Infinity``/``NaN``, which are not JSON."""
    raise _NonFiniteNumber


def _parse_float(text: str) -> float:
    """``parse_float`` hook: refuse a valid JSON number past the double range, such as ``1e400``.

    ``float()`` reads it as ``inf``, which no JSON writer can write back as it was: the old
    render wrote the bare word ``Infinity`` and broke the file for the CLI.
    """
    value = float(text)
    if math.isinf(value):
        raise _NonFiniteNumber
    return value


def _parse_int(text: str) -> int:
    """``parse_int`` hook: refuse an integer literal past the double range (400 digits, say).

    Python keeps it exact, but the CLI's ``JSON.parse`` reads it as ``Infinity`` and its next
    save of the file writes ``null`` in its place (TASK-583). ``parse_float`` never sees such a
    literal, because it has no fraction or exponent. A literal over Python's 4300-digit limit
    still raises ``ValueError`` from ``int()``, which the reader's generic arm reports.
    """
    value = int(text)
    try:
        float(value)
    except OverflowError:
        raise _NonFiniteNumber from None
    return value


def _read_claude_json(claude_json: Path) -> tuple[str | None, dict]:
    """Return ``(raw_text, parsed_dict)`` for ``claude_json``.

    ``raw_text`` is the verbatim on-disk content (for the one-time backup), or ``None``
    when the file is missing. Only a missing file starts from empty state (no backup).
    A file that exists but is not a JSON object raises :class:`ClaudeJsonUnparseable`:
    undecodable bytes, malformed or truncated JSON, a >4300-digit int literal, an
    ``Infinity``/``NaN`` literal (Python's parser accepts it, JSON and the CLI do not), a
    number past the double range such as ``1e400`` (valid JSON, but Python reads it as
    ``inf`` and no JSON writer can write it back as it was) or an integer literal past it
    (the CLI reads it as ``Infinity`` and saves ``null``), nesting too deep for the
    parser, or a valid-JSON non-object root. A read error
    (``PermissionError``) propagates unchanged. Either way the caller writes nothing.
    """
    try:
        raw = claude_json.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, {}
    except UnicodeDecodeError as exc:
        # A broader OSError (e.g. PermissionError on a file that *does* exist) is
        # deliberately NOT caught: it propagates as itself.
        raise ClaudeJsonUnparseable(claude_json, "it is not UTF-8 text") from exc
    # Degrading any of these to {} used to replace the whole file with only the keys the
    # caller touched, and skip the backup: every other project, trust grant and account
    # key was lost (#1600).
    try:
        data = json.loads(
            raw,
            parse_constant=_refuse_constant,
            parse_float=_parse_float,
            parse_int=_parse_int,
        )
    except _NonFiniteNumber as exc:
        reason = "it holds Infinity, NaN or a number too large for Clauster to write back"
        raise ClaudeJsonUnparseable(claude_json, reason) from exc
    except json.JSONDecodeError as exc:
        reason = f"invalid JSON at line {exc.lineno} column {exc.colno}"
        raise ClaudeJsonUnparseable(claude_json, reason) from exc
    except ValueError as exc:
        # Not a JSONDecodeError: the int-digit limit raises a bare ValueError.
        raise ClaudeJsonUnparseable(claude_json, "it holds a value that cannot be parsed") from exc
    except RecursionError as exc:
        # Deep nesting overflows the recursive scanner; RecursionError is not a ValueError.
        raise ClaudeJsonUnparseable(claude_json, "it is nested too deeply to parse") from exc
    if not isinstance(data, dict):
        raise ClaudeJsonUnparseable(claude_json, "the top level is not a JSON object")
    return raw, data


def _atomic_write_claude_json(claude_json: Path, raw: str | None, data: dict) -> None:
    """Atomically replace ``claude_json`` with ``data`` rendered as ``json.dumps(indent=2)``.

    A thin wrapper over :func:`_atomic_write_json` that fixes the ``~/.claude.json`` render;
    must be called inside :func:`_locked`. The render runs first, with ``allow_nan=False``, so
    a non-finite number raises :class:`ClaudeJsonNotFinite` before the backup or the replace.
    """
    try:
        text = json.dumps(data, indent=2, allow_nan=False)
    except ValueError as exc:
        # json.dumps raises a ValueError for a circular reference too; that one is not this.
        if not str(exc).startswith("Out of range float values"):
            raise
        raise ClaudeJsonNotFinite(claude_json) from exc
    # allow_nan sees only floats. An int past the double range renders, but the reader (and
    # the CLI's JSON.parse) would then refuse the file on every later write.
    if _holds_int_past_double_range(data):
        raise ClaudeJsonNotFinite(claude_json)
    _atomic_write_json(claude_json, raw, data, lambda _d: text)


def _holds_int_past_double_range(data: object) -> bool:
    """Return whether ``data`` holds an int that ``float()`` cannot hold, at any depth.

    Iterative, so a deep document the reader accepted cannot overflow the stack here.
    """
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, int):
            try:
                float(item)
            except OverflowError:
                return True
    return False


def update_claude_json(claude_json: Path, mutate: Callable[[dict], object]) -> bool:
    """Locked read → ``mutate(data)`` → atomic replace; return whether a write landed.

    The one transaction wrapper trust and config-write share. ``mutate`` receives
    the parsed dict and edits **only its own subtree in place** (every other key is
    preserved by the atomic replace). It may signal "nothing to write" by returning
    ``False`` (e.g. an idempotent flag already set) — the write is then skipped and
    this returns ``False``. Any other return value (including ``None``) is treated
    as "changed" and the atomic write proceeds, returning ``True``. Only a missing file
    starts from empty. A file that exists but is not a JSON object raises
    :class:`ClaudeJsonUnparseable`, and a read error (e.g. ``PermissionError``)
    propagates. Both raise before ``mutate`` runs and before any write, so the file is
    never silently emptied.
    """
    with _locked(claude_json):
        raw, data = _read_claude_json(claude_json)
        if mutate(data) is False:
            return False
        _atomic_write_claude_json(claude_json, raw, data)
        return True


def locked_replace_json_file(
    path: Path, mutate: Callable[[bytes], dict], *, render: Callable[[dict], str]
) -> None:
    """Locked read-modify-write of an arbitrary JSON ``path`` (the project-file primitive).

    The project-scope twin of :func:`update_claude_json` for files that are *not*
    ``~/.claude.json`` (e.g. a project ``.mcp.json``). It reuses the identical
    hardened machinery — the advisory ``flock`` held across the whole transaction,
    the one-time ``.bak``, and the unique-``mkstemp`` + mode-preserving + atomic
    ``os.replace`` — so no second, subtly-weaker writer is hand-rolled.

    ``mutate`` receives the **verbatim current bytes** read under the lock (``b""``
    when absent) and returns the new full object to render; doing the read inside the
    lock lets the caller run an external-edit / stale-hash check against those exact
    bytes with the read and the replace as one critical section (no TOCTOU window a
    second clauster writer could slip through). ``render`` serializes the returned
    object to text. ``mutate`` may raise to abort the whole transaction before any
    write (the lock is released, nothing is replaced).
    """
    with _locked(path):
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = b""
        data = mutate(current)
        raw = current.decode("utf-8") if current else None
        _atomic_write_json(path, raw, data, render)


def _atomic_write_json(
    path: Path, raw: str | None, data: dict, render: Callable[[dict], str]
) -> None:
    """Back up ``raw`` once, then atomically replace ``path`` with ``render(data)``.

    The render-agnostic core shared by :func:`_atomic_write_claude_json` and
    :func:`locked_replace_json_file`. Must be called inside :func:`_locked`. The backup is
    best-effort: a failure is surfaced via a warning (never a silent drop) but doesn't block
    the write.

    The temp file is uniquely named (``mkstemp``), not a shared ``<file>.tmp``: when
    :func:`_locked` degrades to a no-op (Windows / lock-open failure) two writers can run
    concurrently, and a single fixed temp name lets them stomp each other's inode —
    corrupting the write or failing the second ``os.replace`` with ``FileNotFoundError``. A
    per-write temp keeps each replace atomic regardless of the lock; ``mkstemp`` in the
    target's directory keeps the replace on one filesystem. Existing file permissions are
    mirrored on POSIX so the atomic replace can't silently re-permission a token-bearing file
    (a new file keeps ``mkstemp``'s 0600); on Windows, POSIX mode bits are meaningless (ACLs).
    """
    if raw is not None:
        backup = path.with_suffix(path.suffix + ".bak")
        if not backup.exists():
            try:
                backup.write_text(raw, encoding="utf-8")
            except OSError as exc:
                _log.warning("could not write %s backup: %s", backup, exc)

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render(data))
            if _is_posix():  # pragma: skip-on-win
                try:
                    mode = stat.S_IMODE(path.stat().st_mode)
                except FileNotFoundError:
                    mode = 0o600
                os.fchmod(fh.fileno(), mode)
        atomicio.replace_with_retry(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
