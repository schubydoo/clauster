"""Headless write CLI commands over the shared engine facade (#775, Slice B).

``start`` and ``stop`` drive :class:`~clauster.engine.ClausterEngine` to spawn and
stop bridges with **no web server running** — the same
:meth:`~clauster.runner.SessionRunner.spawn_detailed` / ``stop`` the dashboard
routes call, so a headless launch gets the identical per-mode policy, singleton
cap, and option validation. Each builds a private engine (context-managed so its
runner's persistence is disposed), first performs the **read-only** ``hydrate``
reattach so the in-memory registry is current (spawn's idempotency check and
stop's id-resolve both read it), prints the resulting instance (or ``--json``) to
**stdout**, sends diagnostics to **stderr**, and returns an exit code.

Exit codes mirror the read commands and the route's HTTP mapping: ``0`` ok, ``2``
for a request that can't be attempted (unknown project, untrusted directory, bad
option — the caller must change the request), ``1`` for a spawn clauster attempted
but could not complete (capacity cap, launch failure, or a new bridge that ended in
``error``). ``send`` (a hosted turn) is not here — see the module docstring of
:mod:`clauster.engine`. Lazy-imported by ``__main__`` so the hot ``run`` path never
pays for it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import TYPE_CHECKING, Any

from .cli_read import ambiguous_id_message
from .config import removed_sandbox_note
from .engine import ClausterEngine
from .models import InstanceStatus
from .runner import (
    BridgeFolderUnanswered,
    InvalidSpawnOption,
    NotTrusted,
    PermissionModeNotAllowed,
    SpawnError,
    UnknownProject,
)

if TYPE_CHECKING:
    from .config import ClausterConfig, PermissionMode, ResumeMode, SpawnMode
    from .models import RemoteControlInstance
    from .runner import SpawnOutcome


def _print_json(obj: Any) -> None:
    """Dump ``obj`` as indented JSON to stdout (``Path``/enum coerced via ``str``)."""
    print(json.dumps(obj, indent=2, default=str))


def _print_start_failure(instance: RemoteControlInstance) -> None:
    """Print why a new bridge ended in ``error`` to stderr, on one line (TASK-515).

    ``error_detail`` is already redacted and bounded where it is stored. It can hold several
    lines of bridge output, so its whitespace is collapsed for a single diagnostic line.
    The ``clauster logs`` hint prints only when the log has content: a launch that failed
    before the process ran wrote none, and the hint would lead to empty output.
    """
    short_id = instance.instance_id[:8]
    reason = " ".join((instance.error_detail or "").split()) or "no reason was captured"
    print(
        f"clauster: bridge {short_id} ({instance.project}) failed to start: {reason}",
        file=sys.stderr,
    )
    log_path = instance.bridge_raw_log_path or instance.bridge_debug_log_path
    try:
        has_log = log_path is not None and log_path.stat().st_size > 0
    except OSError:
        has_log = False
    if has_log:
        print(f"clauster: read its log with: clauster logs {short_id}", file=sys.stderr)


def cmd_start(
    config: ClausterConfig,
    project: str,
    *,
    spawn_mode: SpawnMode | None,
    permission_mode: PermissionMode | None,
    resume_mode: ResumeMode | None,
    custom_name: str | None,
    sandbox: str | None,
    trust: bool,
    as_json: bool,
) -> int:
    """Start (or hand back an already-live) bridge for ``project``; print the instance.

    ``sandbox`` is the removed ``--sandbox`` option: it still parses so an old script keeps
    working, but any value is ignored with a warning on stderr (see
    ``config.SANDBOX_REMOVED_NOTE``). The warning comes first, so a failed start still says so.
    """
    sandbox_note = removed_sandbox_note(sandbox)
    if sandbox_note is not None:
        print(f"warning: --sandbox: {sandbox_note}", file=sys.stderr)

    async def _go() -> SpawnOutcome:
        """Reattach to live bridges, then start (or hand back) the one for ``project``."""
        with ClausterEngine(config) as engine:
            await engine.hydrate()  # read-only reattach so the idempotency check sees live bridges
            return await engine.start(
                project,
                spawn_mode=spawn_mode,
                permission_mode=permission_mode,
                resume_mode=resume_mode,
                custom_name=custom_name,
                trust=trust,
            )

    try:
        outcome = asyncio.run(_go())
    except NotTrusted as exc:
        # A precondition the operator can fix — point them at --trust rather than
        # trusting implicitly (the dashboard makes trust an explicit action too).
        print(f"clauster: {exc} Pass --trust to accept it first.", file=sys.stderr)
        return 2
    except (UnknownProject, InvalidSpawnOption, PermissionModeNotAllowed) as exc:
        # Unknown target / bad option / forbidden permission mode — the request itself
        # is wrong (the route's 404/422/403), so nothing was attempted.
        print(f"clauster: {exc}", file=sys.stderr)
        return 2
    except SpawnError as exc:
        # clauster tried and could not: the bridge cap (CapacityExceeded) or a genuine
        # launch failure — both SpawnError subclasses that aren't a bad-request above.
        print(f"clauster: could not start bridge: {exc}", file=sys.stderr)
        return 1

    instance = outcome.instance
    # The restart route's test for a failed launch: a NEW row that ended in ERROR.
    failed = outcome.created and instance.status is InstanceStatus.ERROR
    if as_json:
        _print_json(
            {
                **instance.model_dump(mode="json"),
                "created": outcome.created,
                "reason": outcome.reason,
                "warnings": outcome.warnings,
            }
        )
        if failed:
            _print_start_failure(instance)
        return 1 if failed else 0
    if failed:
        print(
            f"failed to start {instance.instance_id[:8]} ({instance.project}) "
            f"mode={instance.resume_mode} status={instance.status.value}"
        )
    elif outcome.created:
        print(
            f"started {instance.instance_id[:8]} ({instance.project}) "
            f"mode={instance.resume_mode} status={instance.status.value}"
        )
    else:
        # Nothing launched — an already-live instance came back (singleton cap /
        # idempotent resume). Say so, with the runner's reason, so it isn't mistaken
        # for a fresh start.
        print(
            f"already running: {instance.instance_id[:8]} ({instance.project}) "
            f"status={instance.status.value}" + (f" — {outcome.reason}" if outcome.reason else "")
        )
    for warning in outcome.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if failed:
        _print_start_failure(instance)
    return 1 if failed else 0


def cmd_stop(config: ClausterConfig, identity: str, *, as_json: bool) -> int:
    """Stop the bridge resolved from ``identity``; print the stopped instance."""
    # Carries the "several bridges match" diagnostic out of the engine block, since the
    # registry it is derived from is disposed on exit (#1099).
    ambiguous: list[str | None] = [None]

    async def _go() -> RemoteControlInstance | None:
        """Hydrate the registry, then stop ``identity``, noting an ambiguous match on miss."""
        with ClausterEngine(config) as engine:
            await engine.hydrate()  # populate the registry so the identity resolves
            stopped = await engine.stop(identity)
            if stopped is None:
                ambiguous[0] = ambiguous_id_message(engine, identity)
            return stopped

    try:
        instance = asyncio.run(_go())
    except UnknownProject as exc:
        # The instance resolved but its project has since vanished (the route's 404).
        print(f"clauster: {exc}", file=sys.stderr)
        return 2
    except (OSError, BridgeFolderUnanswered) as exc:
        # Signalling the bridge / reaping its keeper failed (dead or reused pid, revoked
        # perms), or the project folder did not answer (TASK-610). Surface it and exit 1
        # (tried but could not) rather than leaking a traceback past the documented
        # failure path.
        print(f"clauster: could not stop {identity!r}: {exc}", file=sys.stderr)
        return 1
    if instance is None:
        print(ambiguous[0] or f"clauster: no managed instance: {identity!r}", file=sys.stderr)
        return 2
    if as_json:
        _print_json(instance.model_dump(mode="json"))
        return 0
    print(
        f"stopped {instance.instance_id[:8]} ({instance.project}) status={instance.status.value}"
    )
    return 0
