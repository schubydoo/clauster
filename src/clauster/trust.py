"""Workspace-trust writer (spec §11 RESOLVED + guardrail).

A bridge refuses to spawn in an untrusted directory. Trust lives in
``~/.claude.json`` under ``projects[<key>].hasTrustDialogAccepted``, where ``<key>`` is
the resolved absolute path in the CLI's key form
(:func:`~clauster.claude_json.claude_project_key`: forward slashes on Windows).
A git repository needs its OWN key — Claude Code 2.1.232+ no longer honors a parent
grant for nested repos — while a non-repo directory still inherits from a trusted
ancestor (see :func:`clauster.discovery._trust_state_against_resolved`). Clauster's
trust actions each set the flag for exactly one project key.

The ``claude`` CLI writes this same file concurrently. The hardened locked
read-modify-write that guards it — advisory ``flock`` + atomic replace + one-time
``.bak`` — lives in :mod:`clauster.claude_json` (factored out so the config-write
trust tier shares the identical primitive). This module keeps its own narrow gate
(set exactly one key) and runs it through the shared
:func:`~clauster.claude_json.update_claude_json` transaction.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePath

from . import claude_json as _claude_json
from .claude_json import claude_project_key, update_claude_json
from .discovery import CLAUDE_JSON, _load_trusted_paths, trust_state_for
from .models import TrustState

__all__ = [
    "CLAUDE_JSON",
    "ensure_remote_control_enabled",
    "is_trusted",
    "migrate_legacy_trust",
    "trust_directory",
]


def is_trusted(path: Path, claude_json: Path = CLAUDE_JSON) -> bool:
    """Whether ``path`` (or an ancestor) has accepted the Claude trust dialog."""
    return trust_state_for(path, _load_trusted_paths(claude_json)) is TrustState.TRUSTED


def trust_directory(path: Path, claude_json: Path = CLAUDE_JSON) -> None:
    r"""Atomically set ``hasTrustDialogAccepted=true`` for ``path`` only.

    Mutates exactly one key under the shared locked, atomic, one-time-``.bak``
    transaction (:func:`~clauster.claude_json.update_claude_json`) so a concurrent CLI
    writer never sees a half-written file and clauster's own overlapping writers can't
    lose each other's updates. Idempotent. A ``claude_json`` that exists but is not a
    JSON object raises :class:`~clauster.claude_json.ClaudeJsonUnparseable` and is left
    unchanged. The key is the CLI's form (:func:`~clauster.claude_json.claude_project_key`),
    so on Windows it is ``C:/proj``, never ``C:\proj`` (TASK-618).
    """
    resolved = claude_project_key(path.resolve())

    def _set_trust(data: dict) -> None:
        """Mark the resolved path trust-accepted, creating the projects entry if absent."""
        projects = data.get("projects")
        if not isinstance(projects, dict):
            projects = {}
            data["projects"] = projects
        entry = projects.get(resolved)
        if not isinstance(entry, dict):
            entry = {}
            projects[resolved] = entry
        entry["hasTrustDialogAccepted"] = True

    update_claude_json(claude_json, _set_trust)


def _accepted(entry: object) -> bool:
    """Whether a ``projects`` entry records an accepted trust dialog."""
    return isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True


def _migrate_legacy_grants(projects: object, resolved: PurePath, *, is_git_repo: bool) -> bool:
    r"""Copy the one legacy backslash-keyed grant the trust gate relied on for ``resolved``.

    Before TASK-618 clauster wrote Windows keys as ``C:\proj``, which the ``claude`` CLI
    never reads, but clauster's own gate still counts (a Windows path compares equal
    across separators and case). This copies a grant only when the CLI does not already
    see one, and only the grant the gate used: a git repository's own key (a parent grant
    does not count for a repo), otherwise the nearest of ``resolved`` and its ancestors.
    So no directory gains trust the gate did not rely on, a wider ancestor grant is not
    turned on when a nearer one suffices, and the legacy entry stays as it is. The copy
    goes under the resolved spelling, the key :func:`trust_directory` writes.

    Legacy keys are compared as written, not resolved: a key that only resolves to the
    path (a junction, an 8.3 name) passes the gate but is not copied, which fails closed
    (the CLI then asks). A ``projects`` that is not a dict holds no grant. Returns whether
    a key changed. Pure (no I/O), so a POSIX test can drive it with ``PureWindowsPath``
    input; call it only where the Windows key form applies.
    """
    if not isinstance(projects, dict):
        return False
    levels = [resolved] if is_git_repo else [resolved, *resolved.parents]
    if any(_accepted(projects.get(claude_project_key(level))) for level in levels):
        return False  # the CLI already sees a grant the gate counts
    flavour = type(resolved)
    legacy = {flavour(raw) for raw, entry in projects.items() if "\\" in raw and _accepted(entry)}
    for level in levels:  # nearest first: the grant the gate relied on
        if level in legacy:
            key = claude_project_key(level)
            target = projects.get(key)
            if not isinstance(target, dict):
                target = {}
                projects[key] = target
            target["hasTrustDialogAccepted"] = True
            return True
    return False


def migrate_legacy_trust(path: Path, claude_json: Path = CLAUDE_JSON) -> bool:
    r"""On Windows, copy a legacy ``C:\proj`` trust grant for ``path`` to ``C:/proj``.

    A no-op that does no I/O off Windows, where the key form never changed. On Windows,
    the legacy grant the trust gate relied on for ``path`` is copied under the CLI's key
    in one locked transaction (:func:`_migrate_legacy_grants`), so a spawn that passed
    clauster's gate on a legacy key is not stopped at the CLI's trust prompt. No
    directory gains trust the gate did not already count for ``path``, and the legacy
    entry is never deleted or edited. Returns whether a write landed.

    A read-only first pass decides whether there is anything to copy, with the same
    lenient parse as the trust gate, so a spawn with no legacy grant takes no lock and
    never fails here. Only when a grant needs copying does the strict locked read run: a
    file it refuses raises :class:`~clauster.claude_json.ClaudeJsonUnparseable` and is
    left unchanged.
    """
    if not _claude_json._is_windows():
        return False
    resolved = path.resolve()
    is_git_repo = (path / ".git").exists()  # the same repo test as the gate
    try:
        snapshot = json.loads(claude_json.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False  # the gate reads such a file as trusting nothing; nothing to copy
    projects = snapshot.get("projects") if isinstance(snapshot, dict) else None
    if not _migrate_legacy_grants(projects, resolved, is_git_repo=is_git_repo):
        return False

    def _migrate(data: dict) -> bool | None:
        """Copy the grant again under the lock, signalling no-write if none is needed now."""
        changed = _migrate_legacy_grants(data.get("projects"), resolved, is_git_repo=is_git_repo)
        return None if changed else False

    return update_claude_json(claude_json, _migrate)


# Top-level ~/.claude.json flags that record the operator already acknowledged
# remote control, so `claude remote-control` skips its one-time interactive
# "Enable Remote Control? (y/n)" prompt (which a detached-stdin bridge can never
# answer — empirically verified 2026-05-31).
_REMOTE_CONTROL_FLAGS = ("hasUsedRemoteControl", "remoteDialogSeen")


def ensure_remote_control_enabled(claude_json: Path = CLAUDE_JSON) -> bool:
    """Atomically set the remote-control acknowledgment flags in ``claude_json``.

    Returns True if a write landed — including when a missing file is created from empty
    state — and False only when both flags were already set. An existing file that
    cannot be read (e.g. ``PermissionError``) propagates its ``OSError``, and one that is
    not a JSON object raises :class:`~clauster.claude_json.ClaudeJsonUnparseable`; either
    way nothing is written. Runs through the same shared locked, atomic temp+replace +
    one-time ``.bak`` transaction as :func:`trust_directory`, since the ``claude`` CLI
    writes this file too. Idempotent.
    """

    def _set_flags(data: dict) -> bool | None:
        """Set every remote-control ack flag, signalling no-write when all are already set."""
        if all(data.get(flag) is True for flag in _REMOTE_CONTROL_FLAGS):
            return False  # already acknowledged — signal "nothing to write"
        for flag in _REMOTE_CONTROL_FLAGS:
            data[flag] = True
        return None

    return update_claude_json(claude_json, _set_flags)
