"""Instance/bridge registry, lifecycle, and hosted-channel routes (#1156).

These routes back the dashboard's instances surface and the hosted (claustrum
stream-json) channel, which share the ``/api/instances/{id}`` URL space and so
move together. They read the live bridge registry (instances, external working
sessions, the compact widget summary), start and stop and resume and forget a
managed bridge or a hosted session, render a session QR code, and drive a hosted
conversation (send a turn, answer a parked permission request).

Handlers read collaborators through the typed accessors in
:mod:`clauster.dependencies` (``RunnerDep``, ``HostedDep``, ``ConfigDep``,
``EngineDep``, ``HostedChannelDep``) rather than closing over ``create_app``.
Project-name resolution reuses :func:`clauster.routes._common.resolve_project_path`
and :func:`clauster.routes._common.list_projects`, so the traversal defense
(:func:`clauster.discovery.is_valid_project_name`) has a single home.

The hosted spawn path fails closed: it resolves the project first, validates the
permission mode, mirrors the project's ``allow_bypass_permissions`` ceiling
(:func:`clauster.routes._common.enforce_bypass_ceiling`), and refuses an untrusted
workspace with a 409 before any daemon spawn (invariants 1 and 2). Hosted resume
re-applies the same ceiling to the row's stored mode against the current config, so a
ceiling tightened after the spawn is honored (#1524). That shared helper
defers to the single :meth:`ClausterConfig.bypass_denied` decision and shares its
:meth:`ClausterConfig.bypass_denied_detail` message, so no channel can diverge.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import logging
import re
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, TypeVar, cast

import segno
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .. import __version__, claude_cli, environments, pointers
from ..config import PERMISSION_MODES, removed_sandbox_note
from ..dependencies import (
    ConfigDep,
    EngineDep,
    HostedChannelDep,
    HostedDep,
    RunnerDep,
)
from ..engine import ambiguity_hint
from ..hosted import NO_PROJECT_RESUME_DETAIL, HostedAgentMayBeRunning, HostedSessionError
from ..hosted_transport import HostedTransportError
from ..models import InstanceStatus, RemoteControlInstance, WorkingSession
from ..redact import redact_for_disk
from ..runner import (
    BridgeFolderUnanswered,
    InstanceStillLive,
    InvalidSpawnOption,
    PermissionModeNotAllowed,
    SpawnError,
    UnknownProject,
)
from ..trust import is_trusted
from ._common import enforce_bypass_ceiling, list_projects, resolve_project_path

if TYPE_CHECKING:
    from pathlib import Path

    from ..config import ClausterConfig, PermissionMode
    from ..engine import ClausterEngine
    from ..hosted import HostedManager
    from ..hosted_channel import HostedChannel
    from ..hosted_transport import HostedTransport
    from ..runner import SessionRunner

logger = logging.getLogger(__name__)

# The shape of a cloud environment id. Checked before one goes into an archive URL path.
_ENV_ID_RE = re.compile(r"env_[A-Za-z0-9]+")

router = APIRouter()

# Result type for _spawn_or_http: both the create and resume routes await a
# SpawnOutcome (#778, #1145) — same exception mapping.
_SpawnT = TypeVar("_SpawnT")


def _unresolved_bridge(
    runner: SessionRunner, instance_id: str, not_found_detail: str
) -> HTTPException:
    """Build the error for a bridge reference that didn't resolve (#1099, #1150).

    ``409`` when the reference was ambiguous, ``404`` when nothing matched at all. They are
    genuinely different answers: "no such bridge" versus "several, say which" — and the
    operator can act on the second only if told the candidates. Mirrors the ``ambiguous``
    reply ``session_status`` already returns on the MCP side.

    Two shapes reach the 409: an id **prefix** matching several bridges (#1099), and a bare
    **project name** matching several instances (#1150). The first regresses nothing —
    prefixes never resolved before, so that input used to 404. The second is a deliberate
    change: ``DELETE /api/instances/alpha`` with two ``alpha`` rows used to return 200 by
    silently picking the last-registered one, and now refuses rather than act on the row
    the operator did not mean. The caller passes the whole ``not_found_detail`` rather than
    a fragment so each route keeps its existing 404 wording byte-for-byte — the sites were
    never consistent about quoting the id, and normalizing that here would be an unrelated
    visible change riding along.
    """
    candidates, kind = runner.bridge_id_ambiguity(instance_id)
    if candidates:
        hint = ambiguity_hint(kind)
        return HTTPException(
            status_code=409,
            detail=(f"ambiguous {instance_id!r} — matches {', '.join(candidates)}; {hint}"),
        )
    return HTTPException(status_code=404, detail=not_found_detail)


async def _spawn_or_http(coro: Awaitable[_SpawnT]) -> _SpawnT:
    """Await a spawn/resume coroutine, mapping its exceptions to HTTP codes.

    Shared by the create and resume routes so the mapping lives in one place.
    Generic over the coroutine's result; both routes now await a
    :class:`~clauster.runner.SpawnOutcome` (#778, #1145).
    """
    try:
        return await coro
    except UnknownProject as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidSpawnOption as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PermissionModeNotAllowed as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SpawnError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _spawn_body(
    instance: RemoteControlInstance,
    *,
    created: bool,
    reason: str | None = None,
    warnings: list[str] | None = None,
) -> dict:
    """Serialize a spawn response: the instance plus additive outcome keys (#778).

    The instance's own fields stay at the top level (existing clients read
    ``status``/``session_url`` etc. straight off the body); ``created`` /
    ``reason`` / ``warnings`` are additive so pre-#778 clients ignore them.
    """
    return {
        **instance.model_dump(mode="json"),
        "created": created,
        "reason": reason,
        "warnings": warnings or [],
    }


async def _hosted_prereqs(
    project: str,
    *,
    hosted_channel: HostedChannel,
    runner: SessionRunner,
    config: ClausterConfig,
    engine: ClausterEngine,
) -> tuple[HostedTransport, Path, str]:
    """Resolve (transport, trusted project path, claude binary) for a hosted op.

    Shared by hosted spawn and resume; raises the same HTTP errors the spawn path
    has always used (503 no transport / 503 binary missing, 409 untrusted directory).

    The transport is the one ``hosted.transport`` selects (TASK-611.4), from
    :meth:`HostedChannel.connect`. For claustrum that is :meth:`ClaustrumDaemon.ensure`,
    never the cached ``daemon.client``: ensure pings the cached connection and replaces a
    dead one, so a spawn after the daemon closed an idle connection does not write into a
    dead socket (TASK-518). It runs last, after the cheap checks, because it may spawn a
    daemon. A stream keeper that cannot run here (Windows) is refused first, with its
    reason, and never falls back to claustrum.
    """
    reason = hosted_channel.unavailable()
    if reason is not None:
        raise HTTPException(
            status_code=503, detail=redact_for_disk(f"hosted channel unavailable: {reason}")
        )
    path = await resolve_project_path(project, engine)
    if not await asyncio.to_thread(is_trusted, path, runner.claude_json):
        raise HTTPException(
            status_code=409,
            detail=f"directory not trusted: {path}. Use the Trust action first.",
        )
    try:
        binary = await asyncio.to_thread(claude_cli.resolve_binary, config.claude.binary)
    except claude_cli.ClaudeNotFound as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        client = await hosted_channel.connect(hosted_channel.selected)
    except HostedTransportError as exc:
        # connect() names the daemon and wraps its OSError (state dir, token file).
        raise HTTPException(
            status_code=503,
            detail=redact_for_disk(f"hosted channel unavailable: {exc}"),
        ) from exc
    return client, path, binary


async def _spawn_hosted(
    project: str,
    permission_mode: str | None,
    *,
    hosted: HostedManager,
    hosted_channel: HostedChannel,
    runner: SessionRunner,
    config: ClausterConfig,
    engine: ClausterEngine,
) -> RemoteControlInstance:
    """Start a hosted (claustrum stream-json) session for ``project``."""
    # Confirm the project exists first so a missing name 404s instead of leaking a 403
    # from the ceiling, then gate the effective mode before any daemon/trust/spawn work.
    await resolve_project_path(project, engine)
    pm = permission_mode or config.instance_defaults.permission_mode
    # Validate the mode before any daemon/spawn work — parity with the bridge channel
    # (runner rejects an unknown mode pre-argv). Not exploitable (list-argv, no
    # injection), but an unknown mode is a client error: 422, not a 502 from a daemon
    # spawn that fails downstream.
    if pm not in PERMISSION_MODES:
        raise HTTPException(
            status_code=422,
            detail=f"invalid permission_mode {pm!r}; expected one of {PERMISSION_MODES}",
        )
    enforce_bypass_ceiling(config, project, pm)
    client, path, binary = await _hosted_prereqs(
        project, hosted_channel=hosted_channel, runner=runner, config=config, engine=engine
    )
    try:
        return await hosted.spawn(
            client,
            project=project,
            label=f"hosted:{project}",
            cwd=str(path),
            claude_binary=binary,
            permission_mode=cast("PermissionMode", pm),
        )
    except HostedSessionError as exc:
        # BEFORE `HostedTransportError`, which it subclasses. A `HostedSessionError` from the
        # engine is a precondition the caller got wrong, not a daemon fault — and
        # "hosted spawn failed" at 502 reads as the daemon being down, sending the
        # operator to the wrong place. `_resume_hosted` already orders the two this way.
        # Not dead code: it is also the mapping for `start`'s "already started". Both
        # of its causes are unreachable from here today — this route passes no
        # `resume_uuid` (#1392) and `_spawn_session` mints a fresh session each call —
        # so the arm is what keeps the mapping right the day either changes.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HostedTransportError as exc:
        # Redacted: the daemon's text can echo the spawn's argv, paths or env (TASK-538).
        raise HTTPException(
            status_code=502, detail=redact_for_disk(f"hosted spawn failed: {exc}")
        ) from exc


async def _resume_hosted(
    hosted_id: str,
    instance: RemoteControlInstance,
    *,
    hosted: HostedManager,
    hosted_channel: HostedChannel,
    runner: SessionRunner,
    config: ClausterConfig,
    engine: ClausterEngine,
) -> RemoteControlInstance:
    """Resume a lost/ended hosted session by id, respawning with ``--resume <uuid>``.

    ``instance`` is the row the route already fetched. Refuses with 404 when the row's
    project no longer exists, then with 403 when the row's stored permission mode is
    ``bypassPermissions`` or ``inherit`` and the project's current
    ``allow_bypass_permissions`` ceiling forbids it. Maps the engine's
    :class:`HostedSessionError` (unknown / still-running / no-uuid / malformed-uuid /
    no-project) to 409 and a daemon spawn failure to 502.
    """
    if not instance.project:
        # BEFORE `_hosted_prereqs`, which resolves the project path: a row whose saved
        # record degraded on `project` carries `project=""`, and an empty name 404s there
        # as "project '' not found" — which reads as "that project is gone" and sends the
        # operator looking in the wrong place. `_resume_locked` refuses it too, but only
        # a caller that is not this route would ever reach that guard (#1381).
        raise HTTPException(status_code=409, detail=NO_PROJECT_RESUME_DETAIL)
    # Re-apply the bypass ceiling against the CURRENT config (#1524): `hosted.resume`
    # respawns with the mode stored on the old row, and the ceiling may have been
    # tightened since that row was spawned. Same order as `_spawn_hosted` — existence
    # first so a gone project 404s rather than leaking a 403, then the ceiling, before
    # any daemon/trust/spawn work.
    await resolve_project_path(instance.project, engine)
    enforce_bypass_ceiling(config, instance.project, instance.permission_mode)
    client, path, binary = await _hosted_prereqs(
        instance.project,
        hosted_channel=hosted_channel,
        runner=runner,
        config=config,
        engine=engine,
    )
    try:
        return await hosted.resume(client, hosted_id, cwd=str(path), claude_binary=binary)
    except HostedSessionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HostedTransportError as exc:
        # Redacted, as the spawn's 502 is (TASK-538).
        raise HTTPException(
            status_code=502, detail=redact_for_disk(f"hosted resume failed: {exc}")
        ) from exc


# ----- registry read surfaces: instances, hosted, widget, sessions ---------------------------
@router.get("/api/instances")
async def api_instances(runner: RunnerDep) -> list[RemoteControlInstance]:
    """Every managed bridge, one row per instance (registration order).

    A project may contribute several rows (#778): at most one *live* standard
    (server-mode) bridge, plus any number of stopped/resumable standard rows and
    any number of interactive (pty) sessions. The cap is on live bridges, not on
    rows — a fresh spawn mints a new ``instance_id``, so stopped standard rows
    accumulate until they are forgotten.

    Group client-side by ``project`` and key rows by ``instance_id`` — ``project``
    is not unique. Keying a client collection by ``project`` silently drops rows
    and was #1143.
    """
    return runner.list_instances()


@router.get("/api/hosted")
async def api_hosted(hosted: HostedDep) -> list[RemoteControlInstance]:
    """Hosted (claustrum stream-json) sessions, each status-synced to its live session.

    Kept separate from ``/api/instances`` (project-keyed bridges): hosted
    sessions live in their own ``HostedManager`` registry, are keyed by a
    client-chosen id, and there may be several per project. The dashboard's
    hosted panel polls this; empty list when the channel is unused. Auth-gated
    by the guard middleware like every other ``/api/*`` route.

    Each poll also judges the orphan rows again, so a row whose agent exited stops
    saying "still running" (TASK-556).
    """
    await hosted.recheck_orphans()
    instances = hosted.list_instances()
    # Debounced (no-op when unchanged): refresh the persisted reattach cursors on
    # the dashboard's poll cadence, so a restart replays from a recent daemon seq.
    await hosted.persist()
    return instances


@router.get("/api/widget")
async def api_widget(runner: RunnerDep, engine: EngineDep) -> dict:
    """Compact dashboard-widget summary (e.g. Homepage/Homarr custom API widgets).

    Returns a small, stable, flat JSON shape sourced entirely from live runner
    state plus the project list — the same data the dashboard already renders, so
    nothing here is computed or invented beyond what's observable.

    Shape::

        {
            "projects_total": int,                # discovered projects under projects_root
            "bridges": {<InstanceStatus>: int},   # every status key present, 0 when none
            "running_total": int,                 # == bridges["running"]
            "version": str,                       # clauster package version
        }

    Read-only and auth-gated by the guard middleware like every other ``/api/*``
    route. NB: a Homepage-style scraper hitting an auth-enabled deploy still needs
    to supply auth / network reachability itself — that's not solved here (same
    follow-up as the metrics endpoints).
    """
    instances = runner.list_instances()
    # Enumerate the enum so every status key is always present (0 when none),
    # giving the widget a stable schema regardless of the current bridge mix.
    by_status = {status.value: 0 for status in InstanceStatus}
    for inst in instances:
        by_status[inst.status.value] += 1
    projects = await list_projects(engine)
    return {
        "projects_total": len(projects),
        "bridges": by_status,
        "running_total": by_status[InstanceStatus.RUNNING.value],
        "version": __version__,
    }


@router.get("/api/sessions")
async def api_sessions(runner: RunnerDep) -> dict[str, list[WorkingSession]]:
    """External (unmanaged) working sessions grouped by project name (bug #4)."""
    return runner.external_sessions_by_project()


@router.get("/api/sessions/tracked")
async def api_sessions_tracked(runner: RunnerDep) -> dict[str, list[WorkingSession]]:
    """Live working sessions owned by each managed bridge, keyed by instance (#570).

    A standard ``claude remote-control`` bridge is multi-session; this exposes
    every live session under it (not just the starter) so the dashboard can list
    them. Driven by the same ``agents --json`` reconcile join as ``/api/sessions``
    — no new poll. pty (single-session) bridges simply map to their one session.
    """
    return runner.tracked_sessions_by_instance()


@router.get("/api/sessions/orphaned")
async def api_sessions_orphaned(runner: RunnerDep) -> dict[str, list[WorkingSession]]:
    """Sessions still running after their standard bridge crashed, by instance (TASK-562)."""
    return runner.orphaned_sessions_by_instance()


@router.get("/api/sessions/adoptable")
async def api_sessions_adoptable(runner: RunnerDep) -> list[str]:
    """Project names whose live external session is a standard bridge safe to adopt (#330).

    The dashboard gates its per-project Adopt affordance on this list — a pty
    (flag-form) external bridge is excluded (unsafe to adopt; see runner.adopt).
    Off-loaded to a thread (filesystem + ``psutil``). Auth-gated by the guard
    middleware like every other ``/api/*`` route.
    """
    return sorted(await asyncio.to_thread(runner.adoptable_external_projects))


# ----- bridge lifecycle: spawn, stop, resume, forget -----------------------------------------
@router.post("/api/instances", status_code=201)
async def api_spawn(
    body: dict,
    response: Response,
    runner: RunnerDep,
    hosted: HostedDep,
    hosted_channel: HostedChannelDep,
    config: ConfigDep,
    engine: EngineDep,
) -> dict:
    """Start a bridge/session; 201 when launched, 200 when an existing one was reused.

    The body is the instance plus outcome keys (#778): ``created`` is False —
    with ``reason`` — when the standard-singleton cap returned the already-live
    standard bridge instead of launching a second one; ``warnings`` carries
    non-blocking advisories (an interactive pty session launched without a
    worktree risks conflicting concurrent edits).

    ``channel`` (default ``"remote-control"``) picks the subsystem: ``"hosted"``
    short-circuits to the claustrum stream-json path (always 201, ``created``
    True), and any other value is a 422. Only the remote-control branch can
    return the 200/``created`` False singleton outcome.
    """
    project = body.get("project")
    if not isinstance(project, str) or not project:
        raise HTTPException(status_code=422, detail="body must include a 'project' string")
    spawn_mode = body.get("spawn_mode")
    permission_mode = body.get("permission_mode")
    resume_mode = body.get("resume_mode")
    # Optional custom bridge/session display name (#780) — --name for a standard
    # bridge in place of the project name. Blank/omitted keeps today's default;
    # runner.spawn_detailed validates it (length/control chars) before any spawn
    # side effect, surfaced here as a 422 via _spawn_or_http's InvalidSpawnOption
    # mapping.
    name = body.get("name")
    # The removed per-launch sandbox option (#780, see config.SANDBOX_REMOVED_NOTE). An old
    # client may still send `sandbox`: any value is accepted and ignored, never a 422, and
    # the caller gets the note as a warning so the ignored request is not silent.
    sandbox_note = removed_sandbox_note(body.get("sandbox"))
    if sandbox_note is not None:
        logger.warning("POST /api/instances: %s", sandbox_note)
    extra_warnings = [sandbox_note] if sandbox_note is not None else []
    # Optional past-conversation fork for a pty launch (#303) — the transcripts
    # API's session uuid, spawned as `--resume <uuid> --fork-session`. Format,
    # pty-only, and revive-exclusivity rules are enforced by runner.spawn_detailed
    # BEFORE any spawn side effect (InvalidSpawnOption → 422 via _spawn_or_http);
    # here we only type-gate like the sibling optional fields.
    resume_session_id = body.get("resume_session_id")
    channel = body.get("channel", "remote-control")
    for field, value in (
        ("spawn_mode", spawn_mode),
        ("permission_mode", permission_mode),
        ("resume_mode", resume_mode),
        ("name", name),
        ("resume_session_id", resume_session_id),
        ("channel", channel),
    ):
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{field} must be a string")
    if channel == "hosted":
        return _spawn_body(
            await _spawn_hosted(
                project,
                permission_mode,
                hosted=hosted,
                hosted_channel=hosted_channel,
                runner=runner,
                config=config,
                engine=engine,
            ),
            created=True,
            warnings=extra_warnings,
        )
    if channel != "remote-control":
        raise HTTPException(status_code=422, detail=f"unknown channel: {channel!r}")
    outcome = await _spawn_or_http(
        runner.spawn_detailed(
            project,
            spawn_mode=spawn_mode,
            permission_mode=permission_mode,
            resume_mode=resume_mode,
            custom_name=name,
            resume_session_id=resume_session_id,
        )
    )
    if not outcome.created:
        # Nothing was launched — the existing live instance came back. 200, not
        # 201: no resource was created, and `reason` says why.
        response.status_code = 200
    return _spawn_body(
        outcome.instance,
        created=outcome.created,
        reason=outcome.reason,
        warnings=[*outcome.warnings, *extra_warnings],
    )


@router.get("/api/instances/{instance_id}")
async def api_instance(
    instance_id: str, runner: RunnerDep, hosted: HostedDep
) -> RemoteControlInstance:
    """Return one bridge or hosted instance by id, or by the project name old clients send."""
    # Also accepts a raw instance_id / hosted id (#777; the #778 API split moves
    # fully to ids).
    resolved = runner.resolve_bridge_id(instance_id)
    instance = (
        runner.get_instance(resolved) if resolved is not None else None
    ) or hosted.get_instance(instance_id)
    if instance is None:
        raise _unresolved_bridge(runner, instance_id, f"no such instance: {instance_id}")
    return instance


@router.post("/api/instances/{instance_id}/message", status_code=202)
async def api_hosted_message(instance_id: str, body: dict, hosted: HostedDep) -> dict:
    """Send one user turn to a hosted session (the conversation input path)."""
    text = body.get("text")
    if not isinstance(text, str) or not text:
        raise HTTPException(status_code=422, detail="body must include a non-empty 'text' string")
    if hosted.get_instance(instance_id) is None:
        raise HTTPException(status_code=404, detail=f"no such hosted session: {instance_id}")
    try:
        await hosted.send(instance_id, text)
    except HostedSessionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/api/instances/{instance_id}/permissions/{request_id}", status_code=202)
async def api_hosted_permission(
    instance_id: str, request_id: str, body: dict, hosted: HostedDep
) -> dict:
    """Answer a parked tool-permission request on a hosted session (CL-5).

    The engine parks every tool-permission ``control_request`` and waits
    (fail-closed) until something answers — this is that explicit human gate.
    ``decision`` is ``"allow"`` or ``"deny"`` (a deny may carry a short
    ``message``), mapped to the SDK ``can_use_tool`` response ``{"behavior": …}``.
    """
    decision = body.get("decision")
    if decision not in ("allow", "deny"):
        raise HTTPException(status_code=422, detail="decision must be 'allow' or 'deny'")
    if hosted.get_instance(instance_id) is None:
        raise HTTPException(status_code=404, detail=f"no such hosted session: {instance_id}")
    if decision == "allow":
        response: dict = {"behavior": "allow"}
    else:
        message = body.get("message")
        response = {
            "behavior": "deny",
            "message": message if isinstance(message, str) and message else "Denied by operator",
        }
    try:
        await hosted.respond(instance_id, request_id, response)
    except HostedSessionError as exc:
        # Already answered, or no such parked request — not in a state to answer.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.delete("/api/instances/{instance_id}")
async def api_stop(
    instance_id: str, runner: RunnerDep, hosted: HostedDep, hosted_channel: HostedChannelDep
) -> RemoteControlInstance:
    """Stop the identified session, whether it is a hosted one or a managed bridge.

    A hosted ERROR row's agent is ended first, over the transport it ran under; when that
    cannot happen, or the row is still reattaching, the stop is refused with 409 (TASK-539).
    A reconnect that retired the session while the stop waited also answers 409, since
    the row still shows; only a row that is gone answers 404.
    """
    if hosted.get_instance(instance_id) is not None:
        # A live hosted session stops cleanly; one with no live session (an orphan
        # that survived a daemon restart, or an already-dead row) is killed/cleaned
        # up by id — kill_orphan, not stop, since stop requires a live session.
        connect = hosted_channel.connect
        try:
            if hosted.session(instance_id) is not None:
                return await hosted.stop(instance_id, connect=connect)
            return await hosted.kill_orphan(instance_id, connect=connect)
        except HostedAgentMayBeRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except HostedSessionError as exc:
            if hosted.get_instance(instance_id) is not None:
                # The row stays, but a reconnect retired its session while the stop
                # waited on the row's lock (local review of PR 1858): not a 404.
                raise HTTPException(
                    status_code=409, detail=f"stop refused: {_SESSION_RETIRED_MEANWHILE}"
                ) from exc
            # The row vanished between the existence check and the awaited call
            # (concurrent stop/reattach) — treat as gone, not a 500.
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    resolved = runner.resolve_bridge_id(instance_id)
    if resolved is None:
        raise _unresolved_bridge(runner, instance_id, f"no managed instance: {instance_id!r}")
    try:
        return await runner.stop(resolved)
    except UnknownProject as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BridgeFolderUnanswered as exc:  # a hung project folder (TASK-610)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/instances/{instance_id}/resume")
async def api_resume(
    instance_id: str,
    runner: RunnerDep,
    hosted: HostedDep,
    hosted_channel: HostedChannelDep,
    config: ConfigDep,
    engine: EngineDep,
) -> dict:
    """Re-spawn a stopped/crashed bridge or hosted session into its prior conversation.

    Bridges reuse their stored spawn/permission modes; a hosted session respawns
    a fresh daemon process with ``--resume <claude_session_uuid>`` (CL-7). Before a
    standard bridge starts, a last session that was archived or deleted is cleared from
    the bridge pointer when no other session in its environment is open.

    The body is the instance plus the same additive outcome keys the create route
    returns (#778): ``created`` is False — with ``reason`` — when nothing was
    revived, because the standard-singleton cap handed back the already-live bridge
    for that project instead, or because an interactive (pty) target was already
    live. A caller that ignores ``created`` reports a resume that never happened as
    success (#1145). The body's ``instance_id`` is usually a *different* bridge, but
    the pty path hands back the target itself — so comparing ids is not a substitute
    for reading ``created``.
    """
    hosted_instance = hosted.get_instance(instance_id)
    if hosted_instance is not None:
        return _spawn_body(
            await _resume_hosted(
                instance_id,
                hosted_instance,
                hosted=hosted,
                hosted_channel=hosted_channel,
                runner=runner,
                config=config,
                engine=engine,
            ),
            created=True,
        )
    resolved = runner.resolve_bridge_id(instance_id)
    if resolved is None:
        raise _unresolved_bridge(
            runner, instance_id, f"no managed instance to resume: {instance_id!r}"
        )
    try:
        outcome = await _spawn_or_http(runner.resume_detailed(resolved))
        return _spawn_body(
            outcome.instance,
            created=outcome.created,
            reason=outcome.reason,
            warnings=outcome.warnings,
        )
    except HTTPException as exc:
        # Only a genuine spawn failure (SpawnError -> 409) means the bridge tried to
        # come back and could not — that is the case worth a #541 reconnect-failed
        # notification. A 404 (the instance vanished / unknown), 422 (bad spawn option)
        # or 403 (permission-mode) is a precondition error, not a failed reconnect, so
        # it must NOT notify (#652). Fire only for 409, then re-raise unchanged.
        if exc.status_code == 409:
            runner.notify_app_event(
                "reconnect-failed",
                "clauster: reconnect failed",
                f"Resuming the bridge for {instance_id!r} failed.",
            )
        raise


# How long a Direct Session restart watches the new process before it reports success
# (TASK-459). The daemon answers the spawn before the child can fail, and a stream-json agent
# sends no frame until its first turn, so an early exit is the only startup signal there is.
# A binary that dies at start (the likeliest failure after an update) exits well inside this.
_HOSTED_RESTART_GRACE_SECONDS = 3.0
_HOSTED_RESTART_POLL_SECONDS = 0.1
# Names the replacement Direct Session on a restart that failed after the resume retired
# the old row, so a client can attach the error to the card that still exists.
_REPLACEMENT_HEADER = "X-Clauster-Replacement-Id"
# The 409 of a hosted restart whose session failed while the restart prepared to stop it,
# and whose kill the daemon confirmed: nothing runs, so Resume continues the conversation.
_RESTART_SESSION_ENDED = (
    "restart refused: the session failed while the restart prepared to stop it, so it is "
    "no longer running; use Resume to continue the conversation"
)
# The 409 when a reconnect retired the session while a restart or stop waited (a failed
# rebind, or a reconnect that failed). No kill may have reached the agent, so this names no
# agent state: the card shows it, and Resume or Kill ends a surviving agent first.
_SESSION_RETIRED_MEANWHILE = (
    "the session lost its daemon connection while this request waited; the card shows its "
    "state, and its agent may still run. Use Resume, or Kill for an orphan"
)


def _restart_failed(stage: str, exc: HTTPException) -> HTTPException:
    """Re-raise a resume failure of a restart with the stage named in the detail.

    The stop already ran, so the row is now STOPPED, not in its old state. The detail says
    so, which keeps the operator from reading a failed restart as "nothing happened".
    """
    return HTTPException(
        status_code=exc.status_code,
        detail=f"restart: the {stage} stopped, but it did not start again: {exc.detail}",
        headers=exc.headers,
    )


async def _restart_hosted(
    instance_id: str,
    instance: RemoteControlInstance,
    *,
    hosted: HostedManager,
    hosted_channel: HostedChannel,
    runner: SessionRunner,
    config: ClausterConfig,
    engine: ClausterEngine,
) -> dict:
    """Stop a hosted session, then resume its conversation as a new daemon process.

    Every precondition the resume checks (project, usable conversation id, bypass ceiling,
    trust, binary, daemon) runs BEFORE the stop, so a restart that cannot succeed refuses
    with the live session intact. A session still starting has no conversation id yet, so
    it is refused too: stopping it would end a conversation that nothing can resume.

    Only a live, running session restarts. A row with no running session (an orphan, an
    ended or ERROR row, or a row a restore pass is still reattaching, which reads
    STARTING) is refused with 409 and pointed at Resume, whose own kill-first path
    handles it. Stopping such a row by its pid would mark it stopped while its agent can
    still run, so the resume then skips the daemon kill of an ERROR row (TASK-539,
    review of PR 1848).
    """
    session = hosted.session(instance_id)
    if session is None or session.status != InstanceStatus.RUNNING:
        raise HTTPException(
            status_code=409,
            detail=(
                "restart refused: this session is not running (it ended, or it is still "
                "starting or being reattached). Restart works only on a running session; "
                "use Resume for an ended one"
            ),
        )
    if not instance.project:
        raise HTTPException(status_code=409, detail=NO_PROJECT_RESUME_DETAIL)
    if not instance.claude_session_uuid_usable:
        raise HTTPException(
            status_code=409,
            detail=(
                "restart refused: this session has no usable conversation id yet, so it "
                "could not resume after the stop"
            ),
        )
    await resolve_project_path(instance.project, engine)
    enforce_bypass_ceiling(config, instance.project, instance.permission_mode)
    await _hosted_prereqs(
        instance.project,
        hosted_channel=hosted_channel,
        runner=runner,
        config=config,
        engine=engine,
    )
    try:
        # The session can have failed during the awaits above: an ERROR one is ended over
        # the transport it ran under first, or the stop refuses (TASK-539, TASK-611.4).
        stopped = await hosted.stop(instance_id, connect=hosted_channel.connect)
    except HostedAgentMayBeRunning as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HostedSessionError as exc:
        if hosted.get_instance(instance_id) is not None:
            # A reconnect retired the session during the awaits above (a failed rebind or
            # reconnect), so the stop found no session, but the row is still on the card.
            raise HTTPException(
                status_code=409, detail=f"restart refused: {_SESSION_RETIRED_MEANWHILE}"
            ) from exc
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    # `HostedSession.stop` can return without the agent having exited: its last wait after
    # the kill timed out (still RUNNING), or the daemon link dropped during the signal
    # (ERROR, the signal may never have arrived). Resuming then would run a second agent on
    # the same conversation. Go on only from a terminal STOPPED or CRASHED.
    if stopped.status not in (InstanceStatus.STOPPED, InstanceStatus.CRASHED):
        session = hosted.session(instance_id)
        if stopped.status == InstanceStatus.ERROR and session is not None and session.agent_ended:
            # The session failed during the awaits above, and the stop's kill-first path
            # ended its agent (the daemon confirmed the kill). Nothing runs any more, but
            # the row stays an ERROR row, so Resume, not this restart, continues it.
            raise HTTPException(status_code=409, detail=_RESTART_SESSION_ENDED)
        raise HTTPException(
            status_code=502,
            detail="restart: the stop did not complete; the session may still be running",
        )
    try:
        fresh = await _resume_hosted(
            instance_id,
            stopped,
            hosted=hosted,
            hosted_channel=hosted_channel,
            runner=runner,
            config=config,
            engine=engine,
        )
        await _await_hosted_start(hosted, fresh)
    except HTTPException as exc:
        # Every failure here comes after the stop: the session ended and did not come back.
        runner.notify_app_event(
            "reconnect-failed",
            "clauster: reconnect failed",
            f"Restarting the hosted session {instance_id!r} failed.",
        )
        raise _restart_failed("hosted session", exc) from exc
    return _spawn_body(
        hosted.get_instance(fresh.claustrum_process_id or "") or fresh, created=True
    )


async def _await_hosted_start(hosted: HostedManager, fresh: RemoteControlInstance) -> None:
    """Watch a resumed Direct Session for its grace window; raise 409 if it exits in it.

    ``hosted.resume`` returns once the daemon accepted the spawn, and the process exit is
    seen later by the stream pump. Without this wait, a new ``claude`` that dies at start is
    reported as a successful restart.
    """
    key = fresh.claustrum_process_id or ""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HOSTED_RESTART_GRACE_SECONDS
    while True:
        row = hosted.get_instance(key)
        if row is not None and row.status in (
            InstanceStatus.STOPPED,
            InstanceStatus.CRASHED,
            InstanceStatus.ERROR,
        ):
            # The resume already retired the old row, so name the replacement: the
            # dashboard shows this error on the replacement's card, not on a card that is gone.
            raise HTTPException(
                status_code=409,
                detail=row.error_detail
                or f"the new process failed at start ({row.status.value}); read the session log",
                headers={_REPLACEMENT_HEADER: key},
            )
        if loop.time() >= deadline:
            return
        await asyncio.sleep(_HOSTED_RESTART_POLL_SECONDS)


async def _restart_bridge(
    instance_id: str,
    *,
    runner: SessionRunner,
    config: ClausterConfig,
    engine: ClausterEngine,
    force: bool = False,
) -> dict:
    """Stop a managed bridge, then resume it through its own mode's path.

    ``runner.stop`` and ``runner.resume_detailed`` are the same calls the Stop and Resume
    routes make, so a pty bridge comes back with ``--continue`` and a standard bridge with
    ``claude remote-control`` in the same folder. The two modes never share a path. The
    resume resolves the ``claude`` binary again, so the new process runs the release now on
    disk. The project, its trust, the bypass ceiling and the binary are checked BEFORE the
    stop, so the predictable failures refuse with the bridge still running.

    ``force`` is Force restart (standard bridges only, gated on
    ``instance_defaults.allow_force_restart``). After the stop it archives the bridge's own
    cloud environment, deletes its bridge pointer, and starts the bridge with
    ``--no-create-session-in-dir``, so it registers a new environment and starts no session.
    The archive is needed because a SIGINT'd same-dir bridge stays registered and the server
    refuses a second registration for the folder; the pointer goes too, or the next plain
    start reuses and revives the archived environment (both seen live on claude 2.1.327).
    The row type, the recorded environment id and the credentials are checked before the
    stop. A failed archive (other than 404, already gone) stops there: the row stays STOPPED
    and the new bridge is not started.

    A new process that fails at start does not raise from the resume: it comes back as an
    ERROR row. That is turned into an error here, so a crash of the new ``claude`` release is
    never reported as a successful restart.
    """
    resolved = runner.resolve_bridge_id(instance_id)
    if resolved is None:
        raise _unresolved_bridge(
            runner, instance_id, f"no managed instance to restart: {instance_id!r}"
        )
    instance = runner.get_instance(resolved)
    if instance is None:
        raise HTTPException(status_code=404, detail=f"no managed instance: {instance_id!r}")
    path = await resolve_project_path(instance.project, engine)
    if not await asyncio.to_thread(is_trusted, path, runner.claude_json):
        raise HTTPException(
            status_code=409,
            detail=f"directory not trusted: {path}. Use the Trust action first.",
        )
    enforce_bypass_ceiling(config, instance.project, instance.permission_mode)
    try:
        await asyncio.to_thread(claude_cli.resolve_binary, config.claude.binary)
    except claude_cli.ClaudeNotFound as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    env_client: environments.EnvironmentsClient | None = None
    env_id = instance.environment_id
    if force:
        env_client = await _force_restart_preflight(instance, runner)
    try:
        await runner.stop(resolved)
    except UnknownProject as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BridgeFolderUnanswered as exc:  # a hung project folder (TASK-610)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    identity: dict[str, str] = {}
    if env_client is not None and env_id is not None:
        # Read before the discard deletes the file: the replacement pointer needs it (TASK-561).
        identity = await asyncio.to_thread(
            pointers.reusable_identity, path, claude_projects_dir=runner.claude_projects_dir
        )
        await _discard_bridge_environment(env_client, env_id, path, runner)
    try:
        outcome = await _spawn_or_http(runner.resume_detailed(resolved, create_session=not force))
        if outcome.created and outcome.instance.status is InstanceStatus.ERROR:
            raise HTTPException(
                status_code=409,
                detail=outcome.instance.error_detail
                or "the new process did not start; read the bridge log",
            )
    except HTTPException as exc:
        if exc.status_code == 409:
            runner.notify_app_event(
                "reconnect-failed",
                "clauster: reconnect failed",
                f"Restarting the bridge for {instance_id!r} failed.",
            )
        raise _restart_failed("bridge", exc) from exc
    warnings = list(outcome.warnings)
    if force and outcome.created:
        warning = await _write_reuse_pointer(outcome.instance, path, runner, identity=identity)
        if warning is not None:
            warnings.append(warning)
    return _spawn_body(
        outcome.instance,
        created=outcome.created,
        reason=outcome.reason,
        warnings=warnings,
    )


async def _write_reuse_pointer(
    instance: RemoteControlInstance,
    path: Path,
    runner: SessionRunner,
    *,
    identity: dict[str, str],
) -> str | None:
    """Write the pointer a Force-restarted bridge never writes itself; return a warning.

    Without it a clauster restart reattaches the live bridge as STARTING forever (connect
    facts come from a live pointer), and a later plain start cannot reuse the environment.
    Needs the environment id and the boot-relative start ticks, which the CLI writes as
    ``procStart``; a host without ticks (macOS, Windows) gets the warning instead. A failed
    write never fails the restart: the bridge is already running.
    """
    env_id = instance.environment_id
    if not env_id or instance.bridge_pid is None or instance.bridge_start_ticks is None:
        return (
            "the bridge runs without a bridge pointer; after a Clauster restart its row "
            "shows Starting until you stop it"
        )
    try:
        await asyncio.to_thread(
            pointers.write_reuse_pointer,
            path,
            environment_id=env_id,
            pid=instance.bridge_pid,
            proc_start=str(instance.bridge_start_ticks),
            identity=identity,
            claude_projects_dir=runner.claude_projects_dir,
        )
    except OSError as exc:
        logger.warning("could not write the bridge pointer for %s: %s", instance.project, exc)
        return (
            "could not write the bridge pointer; after a Clauster restart the row shows Starting"
        )
    return None


async def _force_restart_preflight(
    instance: RemoteControlInstance, runner: SessionRunner
) -> environments.EnvironmentsClient:
    """Refuse a Force restart that cannot finish, before anything is stopped.

    Force restart archives an environment, which only a standard bridge with a recorded
    ``environment_id`` has, and it needs the claude login to call the environments API.
    The row must be RUNNING: a stopped row's recorded id can name an environment that a
    later bridge in the same folder reused and still serves (a plain start revives the id
    in the pointer), and archiving it would pull that live bridge's environment away.
    """
    if instance.resume_mode != "standard":
        raise HTTPException(
            status_code=409,
            detail="Force restart is for Server Mode (standard) bridges only; use Restart.",
        )
    if instance.status is not InstanceStatus.RUNNING:
        raise HTTPException(
            status_code=409,
            detail=f"Force restart needs a running bridge; this one is {instance.status.value}.",
        )
    if not instance.environment_id or not _ENV_ID_RE.fullmatch(instance.environment_id):
        raise HTTPException(
            status_code=409,
            detail="no cloud environment is recorded for this bridge; use Restart.",
        )
    credentials_path = runner.claude_json.parent / ".claude" / ".credentials.json"
    try:
        creds = await asyncio.to_thread(
            environments.load_credentials,
            credentials_path,
            runner.claude_json,
            now_ms=int(time.time() * 1000),
        )
    except environments.CredentialsError as exc:
        raise HTTPException(
            status_code=503,
            detail=redact_for_disk(f"Force restart needs the claude login: {exc}"),
        ) from exc
    return environments.EnvironmentsClient(creds)


async def _discard_bridge_environment(
    client: environments.EnvironmentsClient, env_id: str, path: Path, runner: SessionRunner
) -> None:
    """Archive a stopped bridge's environment and delete its pointer (Force restart).

    Runs after the stop. A 404 means the environment is already gone, which is the goal.
    Any other failure raises with the "stopped, but it did not start again" detail, so the
    new bridge is never started against an environment that still holds the folder. The
    detail goes through ``redact_for_disk``: an ``env_`` id is a bearer credential.

    A pointer that names a live bridge is refused BEFORE the archive: some other bridge
    serves the folder, and its environment must not be archived from under it.
    """
    pointer = await asyncio.to_thread(
        pointers.pointer_for_project, path, runner.claude_projects_dir
    )
    if pointer is not None and await asyncio.to_thread(pointers.is_live, pointer):
        raise _restart_failed(
            "bridge",
            HTTPException(
                status_code=409,
                detail="another live bridge owns this folder's bridge pointer; "
                "its environment was not archived",
            ),
        )
    try:
        await asyncio.to_thread(client.archive_environment, env_id)
    except environments.EnvironmentsAPIError as exc:
        if exc.status != 404:
            raise _archive_failed(exc) from exc
    except (OSError, http.client.HTTPException) as exc:
        # The transport raises these unwrapped (timeouts, TLS, a dropped connection).
        raise _archive_failed(exc) from exc
    try:
        await asyncio.to_thread(
            pointers.remove_pointer, path, claude_projects_dir=runner.claude_projects_dir
        )
    except (pointers.PointerStillLive, OSError) as exc:
        raise _restart_failed(
            "bridge",
            HTTPException(
                status_code=409,
                detail=redact_for_disk(f"could not remove its bridge pointer: {exc}"),
            ),
        ) from exc


def _archive_failed(exc: Exception) -> HTTPException:
    """Build the redacted 502 for a Force restart whose environment archive failed."""
    return _restart_failed(
        "bridge",
        HTTPException(
            status_code=502,
            detail=redact_for_disk(f"could not archive its cloud environment: {exc}"),
        ),
    )


async def _restart_row(
    instance_id: str,
    request: Request,
    *,
    runner: SessionRunner,
    hosted: HostedManager,
    hosted_channel: HostedChannel,
    config: ClausterConfig,
    engine: ClausterEngine,
    force: bool,
) -> dict:
    """Run one restart of a row under the per-row single-flight slot (Restart and Force)."""
    in_flight: set[str] = request.app.state.restarts_in_flight
    hosted_instance = hosted.get_instance(instance_id)
    if force and hosted_instance is not None:
        raise HTTPException(
            status_code=409,
            detail="Force restart is for Server Mode (standard) bridges only; use Restart.",
        )
    # The hosted key is the process id, not the path id: the manager also accepts the
    # instance_id, and two aliases of one row must share one slot.
    key = (
        hosted_instance.claustrum_process_id or instance_id
        if hosted_instance is not None
        else runner.resolve_bridge_id(instance_id)
    )
    if key is not None and key in in_flight:
        raise HTTPException(status_code=409, detail="a restart of this row is already running")
    if key is not None:
        in_flight.add(key)
    try:
        if hosted_instance is not None:
            return await _restart_hosted(
                instance_id,
                hosted_instance,
                hosted=hosted,
                hosted_channel=hosted_channel,
                runner=runner,
                config=config,
                engine=engine,
            )
        return await _restart_bridge(
            instance_id, runner=runner, config=config, engine=engine, force=force
        )
    finally:
        if key is not None:
            in_flight.discard(key)


@router.post("/api/instances/{instance_id}/restart")
async def api_restart(
    instance_id: str,
    request: Request,
    runner: RunnerDep,
    hosted: HostedDep,
    hosted_channel: HostedChannelDep,
    config: ConfigDep,
    engine: EngineDep,
) -> dict:
    """Stop a bridge or hosted session and start it again with the same settings (TASK-459).

    The usual reason is a Claude Code update: a running process keeps the old ``claude``
    binary until it is restarted. Each row type follows its own stop and resume path:

    - a **pty** bridge resumes the same conversation (``--continue``);
    - a **standard** bridge reconnects in the same folder, and its live remote sessions end.
      If its last session was archived or deleted and no other session in its environment
      is open, that session is cleared from the bridge pointer first, so the bridge starts
      one new session;
    - a **hosted** session resumes its conversation as a new daemon process (a new id).

    The body is the resume body (the instance plus ``created`` / ``reason`` / ``warnings``).
    A failure after the stop keeps the stop (the row is STOPPED) and names that in the
    error detail. Single-flight per row: a second restart of the same row while one runs
    is refused with 409.
    """
    return await _restart_row(
        instance_id,
        request,
        runner=runner,
        hosted=hosted,
        hosted_channel=hosted_channel,
        config=config,
        engine=engine,
        force=False,
    )


@router.post("/api/instances/{instance_id}/force-restart")
async def api_force_restart(
    instance_id: str,
    request: Request,
    runner: RunnerDep,
    hosted: HostedDep,
    hosted_channel: HostedChannelDep,
    config: ConfigDep,
    engine: EngineDep,
) -> dict:
    """Restart a standard bridge in a new cloud environment, with no pre-created session.

    Off unless ``instance_defaults.allow_force_restart`` is true (403 otherwise). It shares
    the Restart single-flight slot. See :func:`_restart_bridge` for the archive and pointer
    steps, and why each one is needed. It skips the dead-session check of a plain Restart.
    """
    if not config.instance_defaults.allow_force_restart:
        raise HTTPException(
            status_code=403,
            detail="Force restart is off. Set instance_defaults.allow_force_restart: true.",
        )
    return await _restart_row(
        instance_id,
        request,
        runner=runner,
        hosted=hosted,
        hosted_channel=hosted_channel,
        config=config,
        engine=engine,
        force=True,
    )


@router.post("/api/instances/{instance_id}/forget")
async def api_forget(
    instance_id: str, runner: RunnerDep, hosted: HostedDep, hosted_channel: HostedChannelDep
) -> dict:
    """Drop a stopped/crashed session's record so it leaves the Recent/resumable list.

    Both bridges and hosted sessions persist a record that survives a Stop (so they
    stay Resumable); forget removes it to start fresh. Fail closed: a still-live
    session is refused with 409 (Stop/Kill it first), and an unknown id is 404. The
    one process forget ends is a hosted ERROR row's agent, which may still run: it is
    killed first, over the transport it ran under, or the forget is refused with 409
    (TASK-539).
    """
    hosted_instance = hosted.get_instance(instance_id)
    try:
        if hosted_instance is not None:
            # A known hosted id can only fail here as "still live" or "the agent may
            # still run" -> 409 (unknown hosted ids are None above and fall through to
            # the bridge runner).
            await hosted.forget(instance_id, connect=hosted_channel.connect)
        else:
            # Refuse an ambiguous prefix BEFORE the verbatim fallback below: `or
            # instance_id` would otherwise hand `forget` the raw prefix, and the
            # operator would get a bare 404 for an id that names several real
            # bridges rather than being told which (#1099).
            if runner.bridge_id_candidates(instance_id):
                raise _unresolved_bridge(runner, instance_id, f"no such instance: {instance_id}")
            # Accept the project name the current client sends as well as a raw
            # instance_id (#777); fall back to the id verbatim so a purely-persisted
            # (not-yet-materialized) record still reaches runner.forget's own lookup.
            await runner.forget(runner.resolve_bridge_id(instance_id) or instance_id)
    except UnknownProject as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (InstanceStillLive, HostedSessionError, BridgeFolderUnanswered) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": instance_id, "forgotten": True}


# ----- session QR codes ----------------------------------------------------------------------
@router.get("/api/instances/{instance_id}/qr")
async def api_instance_qr(instance_id: str, runner: RunnerDep) -> Response:
    """SVG QR for the primary deep link (feature 5) — scan to open on mobile."""
    resolved = runner.resolve_bridge_id(instance_id)
    instance = runner.get_instance(resolved) if resolved is not None else None
    if instance is None:
        raise _unresolved_bridge(runner, instance_id, f"no such instance: {instance_id}")
    target = instance.session_url or instance.url
    if not target:
        raise HTTPException(status_code=409, detail="no session URL available yet")
    buf = io.BytesIO()
    segno.make(target, error="m").save(buf, kind="svg", scale=4, border=2)
    return Response(content=buf.getvalue(), media_type="image/svg+xml")
