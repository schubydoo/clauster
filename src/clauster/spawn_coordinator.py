"""Spawn / resume path for the bridge lifecycle — the fail-closed gate sequence (#1157).

:class:`SpawnCoordinator` is the seventh and final collaborator extracted from
:class:`~clauster.runner.SessionRunner` (issue #1157), and the security-critical one: it
owns the whole spawn/resume path — the ``claude remote-control`` (standard) and
``claude --remote-control`` under a PTY keeper (pty) launches, the pre-spawn gate
sequence that fails closed, the readiness waits, and the off-request startup watch.

Several properties here are load-bearing and preserved BYTE-FOR-BYTE from the runner:

- **Fail-closed gate order (``_spawn_locked``), unchanged.** For every launch the order
  is: (a) ``is_trusted`` check → (b) :meth:`_ensure_claude_side_settings` (the
  remote-control enable) → (c) :meth:`_enforce_bridge_cap` → (d) the deferred
  ``trust_directory`` WRITE (without ``--trust``, the Windows legacy-key copy
  ``migrate_legacy_trust``), only AFTER the last possible raise → (e) the subprocess exec
  (:meth:`_spawn_pty` for pty, the standard ``_popen`` via
  :class:`~clauster.bridge_launch.BridgeLaunch`). No raise moves after a spawn; no spawn
  happens before the trust check; the trust write stays after the cap gate.
- **Two synchronous gates.** :meth:`_gate_stale_resume` and :meth:`_enforce_bridge_cap`
  are ``def`` (NOT ``async def``) BY DESIGN — each reads loop-owned mutable state
  (``_instances`` / ``_row_backed`` / ``_persisted``) and raises on what it read, with NO
  ``await`` between the read and the decision, so a concurrent spawn cannot interleave.
  Adding an ``await`` (or making either async) silently reopens the concurrent-spawn
  window even though the caller still holds both spawn locks.
- **Two bridge modes stay separate.** The standard path (:meth:`_spawn_locked`'s
  ``_popen`` leg, :meth:`_await_ready`, :meth:`_apply_markers`) and the pty path
  (:meth:`_spawn_pty`, :meth:`_await_ready_pty`, :meth:`_apply_pty_info`) share no helper
  — different argv, different readiness logic, by design. They are NOT unified.
- **Lock order, unchanged.** :meth:`spawn_detailed` and the resume path run under
  ``registry._spawn_lock_for(name)`` then ``registry._bridge_flock(name)``, in that
  order. The coordinator does NOT own the locks: ``stop`` / ``forget`` / ``adopt`` stay on
  :class:`~clauster.runner.SessionRunner` and keep acquiring the SAME shared locks from the
  ONE :class:`~clauster.runner_state.RunnerState`.
- **Startup-watch ownership.** :meth:`_start_startup_watch` adds the watch task to the
  shared ``registry._startup_watches`` dict; :meth:`_watch_startup`'s done-callback removes
  it, identity-guarded so a replaced watch is never popped by its predecessor.
  ``SessionRunner.shutdown()`` still drains that one dict, so no watch is stranded.

All registry reads/writes go through the ONE ``RunnerState`` (``self._registry``); every
lifecycle emission goes through the ONE :class:`~clauster.record_facade.RecordFacade`
(``self._record``); the two bridge subprocess launches go through the ONE
:class:`~clauster.bridge_launch.BridgeLaunch` (``self._launch``). There is no second
registry, and nothing that ran on the event loop is moved off it.

The still-on-runner helpers this path calls but does not own — project resolution, the mode picker,
option validation, the dead-anchor clear, the log-retention prune, the redacted-mirror flush, the
poison-heal, the post-spawn enrich, the readiness parsers, the status reconciler, and the
error-detail capture — are injected as callables (the same pattern the earlier collaborators use).
``SpawnCoordinator`` keeps no ``_runner`` attribute; each injected callable is a deferring lambda
that resolves the runner's CURRENT attribute at call time, so a monkeypatched seam is honored and
no bound method is frozen at construction. The module-level exception classes,
:class:`~clauster.runner.SpawnOutcome`, and ``_normalize_custom_name`` stay on
:mod:`clauster.runner` (the façade contract) and are imported lazily inside the methods that need
them, so this module carries NO module-level ``runner`` import and the two modules do not form an
import cycle.

The runner delegates the moved methods to the single instance, preserving the exact public
signatures (and async-ness) that callers (``routes/*``, ``engine.py``, ``mcp_server.py``)
and the tests reach on the runner. :meth:`spawn`, :meth:`spawn_detailed`, :meth:`resume`,
and :meth:`resume_detailed` are the public members of that surface.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from . import bridge_log, pointers, procutil, pty_keeper, redact, rex_launcher, usage
from .bridge_launch import BridgeLaunch
from .claude_cli import ClaudeNotFound, resolve_binary
from .claude_json import ClaudeJsonUnparseable
from .config import (
    ClausterConfig,
    PermissionMode,
    ResumeMode,
    SpawnMode,
)
from .discovery import invalidate_discovery_cache, is_valid_project_name, unanswered_entries
from .field_decode import _row_int, _sidecar_notice
from .models import InstanceStatus, Project, RemoteControlInstance
from .recap import ensure_recap_hook_installed
from .record_facade import RecordFacade
from .rediscovery import Rediscovery
from .runner_state import RunnerState
from .trust import (
    ensure_remote_control_enabled,
    is_trusted,
    migrate_legacy_trust,
    trust_directory,
)

if TYPE_CHECKING:  # avoid the runner<->spawn_coordinator import cycle (runner imports us)
    from .db.stores import RexSessionStore
    from .runner import SpawnOutcome

_log = logging.getLogger("clauster.spawn_coordinator")

# How long to wait for a freshly-spawned bridge to reach its poll loop. Defined here
# because the readiness waits that read them (:meth:`_await_ready`, :meth:`_await_ready_pty`)
# moved here from the runner (#1157); ``clauster.runner`` re-exports them so
# ``from clauster.runner import _READY_TIMEOUT`` and any still-on-runner reader keep working.
_READY_TIMEOUT = 15.0
_READY_POLL_INTERVAL = 0.25
# #867 L3: a *reattach* can reach the poll loop and only THEN have its re-adopted session
# torn down as archived/deleted (#671). After readiness on a reattach (no fresh "Created
# initial session"), watch a brief grace for that poison marker before declaring RUNNING; a
# cold start skips it.
_POISON_GRACE = 4.0
# Cadence at which the post-spawn startup-watch re-reads the bridge log to detect
# a (late) environment registration or a stuck-but-alive bridge.
_STARTUP_WATCH_INTERVAL = 2.0
# Whether a pty launch may adopt the keeper pid its sidecar names (TASK-503). Off on Windows,
# where the frozen keeper stays one process and a two-process launch is unmeasured.
_ADOPT_KEEPER_CHILD = sys.platform != "win32"
# The card's reason for an Interactive Session in worktree mode whose repository has no commit
# (TASK-555). claude exits at once with "Failed to resolve base branch", which it prints only
# on its terminal, so the spawn checks for a commit first and says what is missing.
_NO_COMMIT_DETAIL = (
    "worktree mode needs a commit to branch from, and HEAD in this repository names no "
    "commit (the repository has no commit yet, or HEAD is on a branch with no commit). "
    "Make a commit, or start the session in another spawn mode."
)


def _unregistered_detail(grace: float) -> str:
    """Return Clauster's reason for a bridge still unregistered at the grace deadline."""
    return (
        f"The bridge did not register a Remote Control environment within {grace:g} seconds "
        f"(claude.startup_grace_seconds), so you cannot connect to it. A common cause is a "
        f"claude login problem: run `clauster doctor` and read the bridge debug log."
    )


def _repo_has_no_commit(path: Path) -> bool:
    """Return True only when git says that HEAD in ``path`` names no commit (TASK-555).

    ``rev-parse --verify --quiet`` exits 1, silently, for exactly that: a new repository
    before its first commit. Every other result (git missing, a timeout, a repository git
    refuses to read, exit 128) is "not known", and the spawn goes on, so claude gives its
    own answer. The check only adds a reason. It never blocks a start it cannot explain.
    """
    git = shutil.which("git")
    if git is None:
        return False
    try:
        res = subprocess.run(
            [git, "-C", str(path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            capture_output=True,
            timeout=10,
            env=procutil.child_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 1


class SpawnCoordinator:
    """Own the spawn/resume path, the fail-closed gate sequence, and the startup watch."""

    def __init__(
        self,
        *,
        config: ClausterConfig,
        registry: RunnerState,
        record: RecordFacade,
        launch: BridgeLaunch,
        rediscovery: Rediscovery,
        claude_json: Path,
        settings_json: Path,
        resolve_project: Callable[[str], Project],
        discovered: Callable[[], dict[str, Project]],
        is_pty_mode: Callable[..., bool],
        validate_spawn_options: Callable[..., None],
        live_standard_for_project: Callable[[str], RemoteControlInstance | None],
        clear_dead_anchor: Callable[[Path], Awaitable[None]],
        log_set_key: Callable[[str], str],
        prune_logs: Callable[[set[str]], None],
        unique_log_path: Callable[[str], Path],
        raw_log_path_for: Callable[[Path], Path],
        flush_redacted_mirror: Callable[[RemoteControlInstance], None],
        heal_poisoned_reattach: Callable[..., Awaitable[None]],
        post_spawn_enrich: Callable[[RemoteControlInstance, Path], Awaitable[None]],
        sidecar_path_for: Callable[[Path], Path],
        screen_sidecar_path_for: Callable[[Path], Path],
        pty_worktree_name: Callable[[RemoteControlInstance], str | None],
        read_markers: Callable[[Path], bridge_log.BridgeMarkers],
        read_sidecar: Callable[[Path], dict | None],
        reconcile_status: Callable[[RemoteControlInstance, bool], None],
        project_path: Callable[[str], Path | None],
        capture_error_detail: Callable[[RemoteControlInstance], None],
        retire_ended_starters: Callable[[], Awaitable[None]],
        crash_note: Callable[[RemoteControlInstance, int | None], Awaitable[str | None]],
        announce_crash: Callable[[RemoteControlInstance, str | None], None],
        reports_crashes: Callable[[], bool],
        rex_sessions: RexSessionStore,
    ) -> None:
        """Bind to config + the shared registry/record/launch/rediscovery and injected helpers.

        ``registry`` is the ONE :class:`~clauster.runner_state.RunnerState`, ``record`` the
        ONE :class:`~clauster.record_facade.RecordFacade`, ``launch`` the ONE
        :class:`~clauster.bridge_launch.BridgeLaunch`, and ``rediscovery`` the ONE
        :class:`~clauster.rediscovery.Rediscovery`, all built in ``SessionRunner.__init__``
        and passed by reference so every spawn write, lifecycle emission, subprocess launch,
        and cross-process reattach lands on the same source of truth. The remaining arguments
        are callables the runner still owns (or that other collaborators own, reached through
        the runner's own delegators): they are injected — never captured as back-references —
        so ``SpawnCoordinator`` holds no runner. Each is a deferring lambda that resolves the
        runner's CURRENT attribute at call time (not a bound method captured at construction),
        so a test that swaps one of them after the runner is built still intercepts the call.

        The remote-control / recap-hook latches (:attr:`_rc_setting_ensured` /
        :attr:`_recap_hook_ensured`) live here because :meth:`_ensure_claude_side_settings`,
        their only reader/writer, moved here; ``SessionRunner`` re-exposes them as proxy
        properties so the tests that assert on them still read the one copy.
        """
        self._config = config
        self._registry = registry
        self._record = record
        self._launch = launch
        self._rediscovery = rediscovery
        self._claude_json = claude_json
        self._settings_json = settings_json
        self._resolve_project = resolve_project
        self._discovered = discovered
        self._is_pty_mode = is_pty_mode
        self._validate_spawn_options = validate_spawn_options
        self._live_standard_for_project = live_standard_for_project
        self._clear_dead_anchor = clear_dead_anchor
        self._log_set_key = log_set_key
        self._prune_logs = prune_logs
        self._unique_log_path = unique_log_path
        self._raw_log_path_for = raw_log_path_for
        self._flush_redacted_mirror = flush_redacted_mirror
        self._heal_poisoned_reattach = heal_poisoned_reattach
        self._post_spawn_enrich = post_spawn_enrich
        self._sidecar_path_for = sidecar_path_for
        self._screen_sidecar_path_for = screen_sidecar_path_for
        self._pty_worktree_name = pty_worktree_name
        self._read_markers = read_markers
        self._read_sidecar = read_sidecar
        self._reconcile_status = reconcile_status
        self._project_path = project_path
        self._capture_error_detail = capture_error_detail
        self._retire_ended_starters = retire_ended_starters
        # The poll loop's crash helpers: the startup watch counts and announces a crash it
        # reconciles, because the poll loop leaves a watched STARTING row alone (TASK-545).
        self._crash_note = crash_note
        self._announce_crash = announce_crash
        self._reports_crashes = reports_crashes
        # Each project's Rex session id, for `claude.pty_launcher: rex` (TASK-636).
        self._rex_sessions = rex_sessions
        # The id each STARTING Rex row's last tab read showed, by instance id: the poll loop's
        # next read must show it again before it counts (`refresh_rex_sidecar`).
        self._rex_seen_ids: dict[str, str] = {}
        # Mark remote control as acknowledged once, before the first spawn.
        self._rc_setting_ensured = False
        # Install the resume-recap SessionStart hook once, before the first spawn.
        self._recap_hook_ensured = False
        # Keeper launches whose sidecar pid failed the adoption gate (TASK-503): the refusal
        # is logged once, and the startup watch does not re-ask on every tick. Keyed by the
        # Popen itself, never by its pid, which a later launch can reuse once it is reaped.
        self._keeper_adoption_refused: weakref.WeakSet[subprocess.Popen] = weakref.WeakSet()

    async def spawn(
        self,
        name: str,
        *,
        spawn_mode: SpawnMode | None = None,
        permission_mode: PermissionMode | None = None,
        resume_mode: ResumeMode | None = None,
        resume: bool = False,
        resume_target: RemoteControlInstance | None = None,
        custom_name: str | None = None,
        resume_session_id: str | None = None,
        trust: bool = False,
    ) -> RemoteControlInstance:
        """Spawn a bridge for ``name`` and return the instance (see :meth:`spawn_detailed`).

        Thin wrapper for callers that only need the instance; :meth:`spawn_detailed`
        additionally reports whether anything was actually launched and any
        non-blocking spawn warnings (#778). ``trust`` (#775) is forwarded unchanged.
        """
        outcome = await self.spawn_detailed(
            name,
            spawn_mode=spawn_mode,
            permission_mode=permission_mode,
            resume_mode=resume_mode,
            resume=resume,
            resume_target=resume_target,
            custom_name=custom_name,
            resume_session_id=resume_session_id,
            trust=trust,
        )
        return outcome.instance

    async def spawn_detailed(
        self,
        name: str,
        *,
        spawn_mode: SpawnMode | None = None,
        permission_mode: PermissionMode | None = None,
        resume_mode: ResumeMode | None = None,
        resume: bool = False,
        resume_target: RemoteControlInstance | None = None,
        custom_name: str | None = None,
        resume_session_id: str | None = None,
        trust: bool = False,
        create_session: bool = True,
    ) -> SpawnOutcome:
        """Spawn a new bridge for ``name`` (returning the existing one if already up).

        Validates spawn/permission modes, fails closed on an untrusted directory, then
        best-effort pre-enables remote control and the recap hook when configured (each
        gated on its config flag, attempted once per process, and an ``OSError`` only
        warns), launches the process, and watches it until it reaches RUNNING or ERROR.

        ``resume_mode`` ("standard"/"pty") picks the launch mode for *this* bridge,
        overriding the ``claude.launch_mode`` config default (the per-launch picker).
        When the effective mode is ``"pty"`` (POSIX only), the bridge is the
        ``claude --remote-control`` flag form run under a :mod:`clauster.pty_keeper`
        for true conversation resume; ``resume=True`` (set by :meth:`resume`) adds
        ``--continue`` so the restarted session restores its prior context. The mode
        is fixed at first launch and recorded on the instance, so a resume always
        keeps it (see ``_is_pty_mode``).

        ``custom_name`` (#780) is an optional operator-supplied display name for a
        *standard* (server-mode) bridge, passed as ``claude remote-control --name``
        in place of the project name. Blank/``None`` keeps today's default (the
        project name); it is validated by ``_normalize_custom_name`` before any
        spawn side effect. The pty (Interactive Session) launch form has no
        equivalent flag, so it's ignored there (see #780 disposition).

        Concurrent spawns of the *same* project are serialized by a per-project lock:
        a double-click, retry, or second browser tab must not both pass the
        idempotency check and launch two bridges, because the second would clobber
        the first in ``_instances``/``_procs`` and orphan an untracked, unreapable
        process. Different projects still spawn concurrently. Since #949 the same section
        also holds a per-project *cross-process* lock (``registry._bridge_flock``) held
        through the readiness wait, so a SECOND clauster process (headless CLI/MCP writer
        vs the live web app) serializes here too and its own check-then-launch can't
        interleave with ours; its idempotency check additionally probes the on-disk bridge
        pointer (see :meth:`_spawn_locked`), which our bridge has typically written by the
        time the lock is released.

        ``resume_target`` is the SPECIFIC instance a :meth:`resume` is reviving. It
        pins mode resolution and the pty idempotency check to that instance instead
        of a mode-agnostic project scan — otherwise a resume of a stopped pty session
        while a standard bridge is concurrently live (both allowed per project since
        #777) would resolve against the standard bridge and hand it back instead.

        ``resume_session_id`` (#303) is an operator-picked PAST conversation to fork
        into this NEW session: pty-only, appended as ``--resume <uuid> --fork-session``
        (fork = a fresh session id, so the original conversation is never clobbered —
        the spawn-alongside model, #669). Strictly validated (UUID shape, pty mode,
        never combined with the internal ``resume=True`` revive path) before any spawn
        side effect; invalid values raise :class:`~clauster.runner.InvalidSpawnOption` (→ 422).

        ``trust`` (the headless CLI's ``--trust``, #775) accepts the workspace-trust
        dialog for the project as part of this spawn. It is applied *after* option
        validation and under the per-project spawn lock — so an invalid option (a bad
        ``custom_name``, a forbidden permission mode, a worktree on a non-git project)
        raises without leaving the directory trusted, and the trust write can't race a
        concurrent spawn/stop. Left False, an untrusted directory raises
        :class:`~clauster.runner.NotTrusted` (unchanged). The dashboard trusts via a separate
        explicit action (``trust_project``); this is the headless equivalent, kept atomic.

        Returns a :class:`~clauster.runner.SpawnOutcome`: ``created`` is False when an
        already-live instance was returned instead of launching (with ``reason``), and
        ``warnings`` carries non-blocking advisories (the pty no-worktree collision
        warning) so the API can surface them (#778).
        """
        # A hung folder is refused before the spawn lock, not queued behind it (TASK-610).
        # The name comes from the request, so validate it before that bounded walk: an
        # absolute or ``..`` name would walk a folder outside projects_root on the loop.
        if not is_valid_project_name(name):
            from .runner import UnknownProject

            raise UnknownProject(f"invalid project name: {name!r}")
        self._registry._refuse_hung_folder(name)
        async with (
            self._registry._spawn_lock_for(name),
            self._registry._bridge_flock(name),
        ):
            try:
                return await self._spawn_locked(
                    name,
                    spawn_mode=spawn_mode,
                    permission_mode=permission_mode,
                    resume_mode=resume_mode,
                    resume=resume,
                    resume_target=resume_target,
                    custom_name=custom_name,
                    resume_session_id=resume_session_id,
                    trust=trust,
                    create_session=create_session,
                )
            finally:
                # Spawns of one project are serialized by the lock held here, so every
                # in-flight id of this project is this call's own (TASK-545). By now its
                # row is resolved, or its startup watch owns it.
                in_flight = self._registry._spawn_in_flight
                for iid in [i for i, project in in_flight.items() if project == name]:
                    del in_flight[iid]

    # ----- _spawn_locked's pre-spawn gates, in the order the spawn runs them ---------
    # Extracted from _spawn_locked (#1155) so the gate ordering is legible in one screen:
    # stale-resume → option validation → fork-target ownership → per-mode idempotency → trust gate
    # → claude-side settings → dead-anchor clear (Restart/Resume) → bridge cap → deferred --trust
    # write (or, without --trust, the Windows legacy-key copy) → launch. Each helper preserves
    # its gate's logic, ordering and messages exactly; _gate_stale_resume is the one whose
    # nested guards were inverted into early returns, and nothing here relaxes or
    # short-circuits a gate.
    #
    # ⚠️ _gate_stale_resume and _enforce_bridge_cap are SYNCHRONOUS BY DESIGN. Each reads
    # loop-owned mutable state (_instances / _row_backed / _persisted) and raises on what
    # it read; with no await between the read and the decision, a concurrent spawn cannot
    # interleave. Making either async — or adding an await inside one — silently reopens
    # that window even though the caller still holds both spawn locks.

    def _gate_stale_resume(
        self,
        *,
        resume: bool,
        resume_target: RemoteControlInstance | None,
        refreshed: bool,
    ) -> None:
        """Refuse a resume whose row another clauster process already forgot (#951 round 4).

        Resuming a DEAD card whose row-backed record is gone from the fresh merge base
        would relaunch — and re-persist — a session another clauster process explicitly
        forgot, silently undoing that delete. Fail closed with the truth instead, and drop
        the card (it was only a view of the deleted row). A LIVE resume target is
        untouched — it falls through to the idempotent already-running return in
        :meth:`_apply_mode_spawn_policy`. When the refresh itself failed, the gate must not
        decide from the known-stale snapshot (#951 round 5): refuse the resume as
        retryable — WITHOUT dropping the card, since we couldn't learn whether its row is
        actually gone. A plain (non-resume) spawn proceeds on a failed refresh: the store
        is non-authoritative and launching bridges must not depend on it; ``_persist``
        re-checks on its own.
        """
        from .runner import SpawnError, UnknownProject

        if not resume or resume_target is None:
            return
        iid = resume_target.instance_id
        dead = resume_target.status not in (InstanceStatus.STARTING, InstanceStatus.RUNNING)
        if not dead or iid not in self._registry._row_backed:
            return
        if not refreshed:
            raise SpawnError(
                f"could not verify session {iid} against the shared state store "
                "(transient read failure) — try the resume again"
            )
        if iid not in self._registry._persisted:
            self._registry._instances.pop(iid, None)
            redact.forget_known_values(iid)  # its ids leave the exact-value store with it
            raise UnknownProject(
                f"session {iid} was forgotten by another clauster process — nothing left to resume"
            )

    async def _validate_resume_session_id(
        self,
        proj: Project,
        name: str,
        resume_session_id: str,
        *,
        resume: bool,
        effective_resume_mode: ResumeMode,
    ) -> None:
        """Validate a fork-a-past-conversation target BEFORE any spawn side effect (#303).

        Strict by construction: this string ends up on a subprocess argv, so nothing but a
        UUID shape may pass (fail closed; list-argv means no shell, but defense in depth).
        Raises :class:`~clauster.runner.InvalidSpawnOption` (→ 422) on every rejection.
        """
        from .runner import _SESSION_UUID_RE, InvalidSpawnOption

        # Format FIRST: garbage is rejected identically on every platform/mode
        # (on Windows the effective mode is always standard — pty is POSIX-only —
        # so a mode-first ordering would mask the format error there).
        if not _SESSION_UUID_RE.fullmatch(resume_session_id):
            raise InvalidSpawnOption(
                "resume_session_id must be a session UUID "
                "(8-4-4-4-12 hex, as listed by the transcripts API)"
            )
        if resume:
            # The internal revive path (resume()) restores the instance's OWN
            # conversation via --continue; combining it with an operator-picked
            # conversation would be ambiguous — reject rather than pick a winner.
            raise InvalidSpawnOption(
                "resume_session_id cannot be combined with resuming an existing session"
            )
        if effective_resume_mode != "pty":
            raise InvalidSpawnOption(
                "resume_session_id requires the pty (Interactive Session) mode"
            )
        # Scope the pick to THIS project's own conversations (fail closed): a
        # well-formed uuid belonging to another project's transcript must never
        # fork foreign context into this session. resolve_session_transcript
        # walks the project's own sanitized-cwd transcript dir PLUS its worktree
        # dirs (#1020) — the same source the picker lists from — so anything it
        # can't resolve is rejected before any spawn side effect.
        #
        # The worktree dirs are found by name prefix, and the same punctuation
        # ambiguity described below applies to them: a sibling project named
        # "<project>--claude-worktrees-x" sanitizes into this project's worktree
        # prefix. _transcript_dirs_for therefore excludes every real sibling
        # project's directory, so the set stays this project's own.
        #
        # Ownership requires that dir to be UNAMBIGUOUS. Claude keys transcripts
        # by sanitize_cwd (non-alphanumerics → "-"), so two configured project
        # paths that differ only in punctuation (e.g. ".../foo-bar" vs
        # ".../foo_bar") collide onto ONE transcript dir — membership alone can't
        # then prove which project a conversation belongs to. If any OTHER
        # discovered project shares this project's sanitized dir, ownership is
        # unprovable → refuse the fork (fail closed) rather than risk forking a
        # colliding project's conversation. This is a Claude-storage property the
        # picker listing shares; refusing here keeps the spawn no less strict than
        # the source it validates against.
        #
        # Everything from here down carries the Windows-exclusion pragma (#1324): it
        # sits BEHIND the `effective_resume_mode != "pty"` raise above, and pty mode is
        # off on the Windows CI run (`_is_pty_mode` → False without pywinpty — see
        # `.coveragerc-win`), so a Windows execution always raises before reaching it.
        # Both raises below are fail-closed fork-ownership gates, and they stay measured
        # for real on Linux/macOS — if the Windows job ever gains pywinpty, drop these
        # pragmas rather than let the exclusions hide a gate that can then run there.
        proj_dir = pointers.sanitize_cwd(proj.path)  # pragma: skip-on-win
        colliding = [  # pragma: skip-on-win
            other.name
            for other in self._discovered().values()
            if other.name != proj.name and pointers.sanitize_cwd(other.path) == proj_dir
        ]
        # A folder that discovery skips as hung (TASK-586) still counts: it is left out
        # of the projects above, so it must not let a collision through (fail closed).
        colliding += [  # pragma: skip-on-win
            hung.name
            for hung in unanswered_entries(proj.path.parent)
            if hung.name != proj.name and pointers.sanitize_cwd(hung) == proj_dir
        ]
        if colliding:  # pragma: skip-on-win
            raise InvalidSpawnOption(
                f"cannot fork a conversation for {name!r}: its transcript directory "
                f"is shared with project(s) {sorted(set(colliding))!r} (paths differing only "
                "in punctuation), so conversation ownership is ambiguous"
            )
        resolved_transcript = await asyncio.to_thread(  # pragma: skip-on-win
            usage.resolve_session_transcript, proj.path, resume_session_id
        )
        if resolved_transcript is None:  # pragma: skip-on-win
            raise InvalidSpawnOption(
                f"resume_session_id {resume_session_id!r} is not a conversation "
                f"of project {name!r}"
            )

    async def _apply_mode_spawn_policy(
        self,
        proj: Project,
        name: str,
        effective_resume_mode: ResumeMode,
        *,
        spawn_mode: SpawnMode | None,
        resume: bool,
        resume_target: RemoteControlInstance | None,
        spawn_warnings: list[str],
    ) -> SpawnOutcome | None:
        """Apply the per-mode idempotency policy (#777); return an outcome to hand back.

        A non-``None`` return means an already-live bridge satisfies this spawn and NOTHING
        should be launched — :meth:`_spawn_locked` returns it verbatim. ``None`` means carry
        on to the trust gate and the launch. Non-blocking advisories are appended to
        ``spawn_warnings`` (#778). The two bridge modes stay deliberately separate here.
        """
        from .runner import SpawnOutcome

        if effective_resume_mode == "standard":
            # Standard bridges: cap at one per project.
            # If a live standard bridge already exists — for any reason (idempotent
            # re-spawn, double-click, concurrent tabs) — return it without launching
            # a second bridge.  A live PTY instance at the same project does NOT
            # block a standard spawn; the two modes are independent axes.  The cap
            # is enforced by returning the existing bridge (not by raising): a
            # second Start is a no-op the caller already sees as "still running".
            live_standard = self._live_standard_for_project(name)
            if live_standard is not None:
                return SpawnOutcome(
                    instance=live_standard,
                    created=False,
                    reason=(
                        f"a standard bridge for {name!r} is already "
                        f"{live_standard.status.value} — standard bridges are capped at "
                        "one per project, so the existing bridge was returned"
                    ),
                )
            # Cross-process half of the same idempotency check (#949): this process's
            # registry can't see a standard bridge ANOTHER clauster process (the live
            # web app vs a headless CLI/MCP writer) launched — but the bridge-pointer
            # it left on disk can, and we hold the cross-process per-project lock the
            # other writer's spawn held, so the pointer is past its fork-to-visible
            # window. Reattach a live hit and return it idempotently — the same
            # take-over :meth:`~clauster.rediscovery.Rediscovery.adopt` performs, with the
            # same live-standard gate (a dead pointer or a pty/flag-form bridge fails it
            # and we launch normally).
            reattached = await self._rediscovery._reattach_external_standard(proj)
            if reattached is not None:
                return SpawnOutcome(
                    instance=reattached,
                    created=False,
                    reason=(
                        f"a standard bridge for {name!r} is already running (started "
                        "by another clauster process or externally) — reattached it "
                        "instead of launching a second one on the same environment"
                    ),
                )
        else:  # pragma: skip-on-win — pty branch: pywinpty-gated, unreachable on Windows CI
            # PTY sessions: N per project allowed; idempotent ONLY for the specific
            # instance being resumed (resume_target), never a coincidentally-live
            # other-mode/other instance — returning that would hand back the wrong
            # bridge for "resume my stopped pty session".
            if (
                resume
                and resume_target is not None
                and resume_target.status in (InstanceStatus.STARTING, InstanceStatus.RUNNING)
            ):
                return SpawnOutcome(
                    instance=resume_target,
                    created=False,
                    reason=(
                        f"interactive session {resume_target.instance_id} is already "
                        f"{resume_target.status.value} — returned it instead of resuming"
                    ),
                )
            # Warn (don't block) when spawning a pty session without a worktree:
            # two pty sessions sharing the same cwd risk conflicting file edits.
            if spawn_mode != "worktree":
                spawn_warnings.append(
                    f"interactive session for {name!r} launched without a worktree — "
                    "concurrent interactive sessions sharing the same working directory "
                    "may cause conflicting file edits. Use the worktree spawn mode to "
                    "isolate each session."
                )
                _log.warning(
                    "pty session for %r launched without a worktree — concurrent interactive "
                    "sessions sharing the same working directory may cause conflicting file "
                    "edits. Use spawn_mode='worktree' to isolate each session (#777).",
                    name,
                )
        return None

    async def _ensure_claude_side_settings(self) -> None:
        """Pre-write the two claude-side settings a bridge start depends on, once per runner.

        Both are BEST-EFFORT by design and neither may fail the spawn — but neither is
        silent either: an :class:`OSError`, ``ValueError`` or ``RecursionError`` is logged
        at WARNING and the ``_ensured`` latch still flips, so each write is attempted exactly
        once per runner (the latches are instance state, so a second
        :class:`~clauster.runner.SessionRunner` in the same process retries).

        Where each helper raises matters, because neither file is ours. The recap installer
        raises before any write on a ``settings.json`` it cannot read or parse, so the file
        is left byte-identical. The remote-control writer raises
        :class:`~clauster.claude_json.ClaudeJsonUnparseable` (a ``ValueError``) before any
        write on a ``~/.claude.json`` that exists but does not parse, so that file is left
        byte-identical too (#1600).
        """
        if self._config.claude.auto_enable_remote_control and not self._rc_setting_ensured:
            try:
                changed = await asyncio.to_thread(ensure_remote_control_enabled, self._claude_json)
                if changed:
                    _log.info(
                        "marked remote control acknowledged in %s so the bridge skips the "
                        "interactive enable prompt",
                        self._claude_json,
                    )
            except (OSError, ValueError, RecursionError) as exc:
                # Best-effort: if we can't write the flag the bridge may hang on the
                # prompt, but the startup-watch surfaces that honestly as ERROR rather
                # than a false RUNNING — so don't fail the spawn over it.
                # ClaudeJsonUnparseable (a ValueError): the file exists but does not parse,
                # so the writer refused it and left it byte-identical (#1600). The spawn
                # still fails closed: the trust gate reads that file as "nothing trusted",
                # and a --trust spawn's trust write raises SpawnError in _spawn_locked.
                # RecursionError stays in the tuple as a safety net for any other raise.
                _log.warning(
                    "could not pre-enable remote control in %s: %s", self._claude_json, exc
                )
            self._rc_setting_ensured = True

        if self._config.claude.resume_recap and not self._recap_hook_ensured:
            try:
                changed = await asyncio.to_thread(ensure_recap_hook_installed, self._settings_json)
                if changed:
                    _log.info(
                        "installed the resume-recap SessionStart hook in %s so a restarted "
                        "bridge gets its prior conversation recapped into context",
                        self._settings_json,
                    )
            except (OSError, ValueError, RecursionError) as exc:
                # Best-effort, same as the remote-control flag: a failure here only
                # means a restart won't be recapped, not that the bridge can't run.
                # ValueError / RecursionError are a settings.json the installer refused to
                # write over because it could not parse it; the file is left as is.
                _log.warning(
                    "could not install resume-recap hook in %s: %s", self._settings_json, exc
                )
            self._recap_hook_ensured = True

    def _enforce_bridge_cap(self, max_bridges: int | None) -> None:
        """Fail closed when the optional concurrent-bridge cap is already reached.

        EVERY live bridge counts, this project's included. The per-mode idempotency early-returns
        in :meth:`_apply_mode_spawn_policy` already sent back any live bridge this spawn would
        duplicate, so nothing reaching here is the instance being spawned — but the same project
        can legitimately hold a live bridge on the OTHER axis (a live pty session does not block a
        standard spawn, and vice versa), and skipping those made a project with an interactive
        session contribute 0 to the cap. Raised BEFORE the log-file creation, the process spawn,
        and the deferred ``--trust`` write. The earlier side effects (the once-per-runner
        claude-side settings, the in-memory starter retirement, and the empty test scope of the
        task-limit probe, which ends at once) are not per-spawn state. The one exception is the
        dead-anchor clear of a Restart or Resume (TASK-598), which rewrites the CLI's pointer. A
        cap refusal after it is harmless: a dead anchor with no other open session gives no
        session either way.
        """
        from .runner import CapacityExceeded

        if max_bridges is None:
            return
        live = sum(
            1
            for inst in self._registry._instances.values()
            if inst.status in (InstanceStatus.STARTING, InstanceStatus.RUNNING)
        )
        if live >= max_bridges:
            raise CapacityExceeded(
                f"max_bridges={max_bridges} reached ({live} live); "
                "stop a bridge before starting another"
            )

    # ----- end _spawn_locked's pre-spawn gates ---------------------------------------

    async def _spawn_locked(
        self,
        name: str,
        *,
        spawn_mode: SpawnMode | None = None,
        permission_mode: PermissionMode | None = None,
        resume_mode: ResumeMode | None = None,
        resume: bool = False,
        resume_target: RemoteControlInstance | None = None,
        custom_name: str | None = None,
        resume_session_id: str | None = None,
        trust: bool = False,
        create_session: bool = True,
    ) -> SpawnOutcome:
        """Spawn (or hand back) a bridge for ``name`` with the per-project lock held.

        The body of :meth:`spawn_detailed`, split out so the locking lives in the caller.
        """
        from .runner import NotTrusted, SpawnError, SpawnOutcome, _normalize_custom_name

        proj = self._resolve_project(name)
        # Refresh the persist merge-base under the locks (#949): the persisted-record
        # reads below (the reattach probe's saved modes) and this spawn's trailing
        # _persist must see the shared store as it is NOW, not as it was when this
        # runner was constructed — a headless writer's construction-time snapshot can
        # predate rows the web app has since added or forgotten.
        refreshed = await self._registry._refresh_persisted()
        self._gate_stale_resume(resume=resume, resume_target=resume_target, refreshed=refreshed)
        defaults = self._config.instance_defaults
        spawn_mode = spawn_mode or defaults.spawn_mode
        permission_mode = permission_mode or defaults.permission_mode
        # Resolve resume_mode early so we can apply the per-mode policy checks below
        # before spending side-effect budget (trust writes, log file creation, etc.).
        # For a resume the prior instance is the SPECIFIC one being revived
        # (resume_target) — NOT a mode-agnostic project scan, which could return a
        # coincidentally-live standard bridge and flip a pty resume to standard (#777).
        prior_for_mode = resume_target if resume else None
        effective_resume_mode: ResumeMode = (
            "pty" if self._is_pty_mode(prior_for_mode, requested=resume_mode) else "standard"
        )
        self._validate_spawn_options(proj, spawn_mode, permission_mode, resume_mode)
        if resume_session_id is not None:
            await self._validate_resume_session_id(
                proj,
                name,
                resume_session_id,
                resume=resume,
                effective_resume_mode=effective_resume_mode,
            )
        # Validate before any spawn side effect (fail closed), same as spawn/permission
        # mode above. Blank/None falls back to the project name (today's behavior); a
        # non-blank value is only actually passed as --name for a *standard* bridge (see
        # spawn_detailed docstring) — resolved_name still gets computed uniformly here so
        # a bad value 422s regardless of which mode ends up launching.
        resolved_name = _normalize_custom_name(custom_name, fallback=name)

        # Non-blocking advisories collected along the way, surfaced on the outcome so
        # the API can show them to the operator (#778).
        spawn_warnings: list[str] = []

        # --- per-mode spawn policy (#777) -----------------------------------
        already_live = await self._apply_mode_spawn_policy(
            proj,
            name,
            effective_resume_mode,
            spawn_mode=spawn_mode,
            resume=resume,
            resume_target=resume_target,
            spawn_warnings=spawn_warnings,
        )
        if already_live is not None:
            return already_live
        # --- end per-mode spawn policy ---------------------------------------

        # Workspace-trust gate. Without --trust an untrusted directory fails closed here
        # (fast, before any spawn side effect). With --trust we do NOT trust yet — the
        # trust write is deferred until after the capacity check below, so a rejected
        # start (bad option OR a full bridge cap) never leaves the directory trusted.
        if not trust and not await asyncio.to_thread(is_trusted, proj.path, self._claude_json):
            raise NotTrusted(
                f"directory not trusted: {proj.path}. Use the Trust action before starting."
            )

        await self._ensure_claude_side_settings()

        # The poll may not have read the previous bridge's log since its session ended, and
        # this start can seed that session's id from the pointer. Read it first (TASK-557).
        if effective_resume_mode == "standard":
            await self._retire_ended_starters()
            # Restart and Resume only (TASK-598): a dead anchor makes the bridge come back
            # with no session, so clear it when its environment holds no other open
            # session. A plain start and Force restart (create_session=False) never get here.
            if resume and create_session:
                await self._clear_dead_anchor(proj.path)

        # Before the cap: the cap and the row registration must stay close together, because
        # another project can pass the cap during any await between them. Also before every
        # side effect, so a cancel during this probe leaves no row, log file, or trust grant.
        scope_warning = await self._prepare_bridge_scope()
        if scope_warning is not None:
            spawn_warnings.append(scope_warning)

        self._enforce_bridge_cap(defaults.max_bridges)

        # --trust (#775): every rejection — option validation, the idempotency
        # early-returns, and the bridge cap above — has now passed, so trust the
        # directory as part of the spawn. Deferred to here, after the LAST raise, so a
        # rejected start never persists trust; still under the per-project spawn lock so
        # it can't race a concurrent spawn/stop. A launch failure or cancellation AFTER
        # this keeps the grant by design — trust is a standalone, persistent operator
        # authorization, exactly as trust_project writes it, independent of any bridge.
        if trust:
            try:
                await asyncio.to_thread(trust_directory, proj.path, self._claude_json)
            except ClaudeJsonUnparseable as exc:
                # The file was left unchanged; fail the spawn with the reason (→ 409). A
                # plain SpawnError, not NotTrusted: the CLI answers NotTrusted with "pass
                # --trust", which this caller already did.
                raise SpawnError(f"could not trust {proj.path}: {exc}") from exc
            invalidate_discovery_cache()
        else:
            # The gate above may have passed on a legacy Windows ``C:\proj`` key, which
            # the CLI never reads, so the bridge would stop at its trust prompt. Copy that
            # existing grant under the CLI's ``C:/proj`` key (TASK-618). A no-op with no
            # I/O off Windows; it only copies the grant the gate relied on. A failed copy
            # fails the spawn with the reason (409) rather than hang at the CLI's prompt.
            try:
                migrated = await asyncio.to_thread(
                    migrate_legacy_trust, proj.path, self._claude_json
                )
            except (ClaudeJsonUnparseable, OSError) as exc:
                raise SpawnError(f"could not update trust for {proj.path}: {exc}") from exc
            if migrated:
                invalidate_discovery_cache()

        # Prune old bridge-log sets per the retention policy before creating this
        # spawn's set (so the new files are never a deletion candidate). Off the loop;
        # best-effort — a retention error must never block a spawn. Snapshot the live
        # instances' protected set keys HERE on the loop — reading self._instances from
        # the worker thread could race a concurrent spawn's write to it.
        protected = {
            self._log_set_key(Path(p).name)
            for inst in self._registry._instances.values()
            for p in (inst.bridge_debug_log_path, inst.bridge_raw_log_path)
            if p is not None
        }
        await asyncio.to_thread(self._prune_logs, protected)
        log_path = self._unique_log_path(name)
        raw_path = self._raw_log_path_for(log_path)
        # Create the verbatim parse-source 0600 from the first inode — UNCONDITIONALLY:
        # when on-disk redaction is off, raw_path == log_path and IS the verbatim debug
        # log (it holds the unredacted session URL + bridge output), so it must be
        # owner-only too. os.open(O_CREAT | O_EXCL, 0o600), NOT touch()+chmod: touch()
        # honours the umask, so the verbatim session URL would be briefly group/world-
        # readable in the window before chmod ran (and a reader's open fd survives the
        # chmod). O_EXCL also refuses a pre-planted symlink at this per-spawn-unique path;
        # the bridge's --debug-file open then appends to this existing 0600 inode.
        os.close(os.open(raw_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        # label always reflects what the bridge process is ACTUALLY given as its display
        # name: resolved_name is only ever passed as --name for the standard subcommand
        # form (below); the pty flag form always uses the project name (#780 disposition
        # — no equivalent flag), so label must match that or it'd lie about a running
        # pty session's name.
        label = resolved_name if effective_resume_mode == "standard" else name
        instance = RemoteControlInstance(
            project=name,
            label=label,
            status=InstanceStatus.STARTING,
            bridge_debug_log_path=log_path,
            bridge_raw_log_path=raw_path,
            started_at=datetime.now(UTC),
            # Validated above (_validate_spawn_options raises on a bad value), so
            # these str inputs are known-good members of the Literal types.
            spawn_mode=cast(SpawnMode, spawn_mode),
            permission_mode=cast(PermissionMode, permission_mode),
            # resume_mode was resolved above (effective_resume_mode) so the per-mode
            # policy checks could run before any side effects. Assign it now.
            resume_mode=effective_resume_mode,
        )
        if resume and resume_target is not None:
            # A resume REVIVES the same logical session: keep its instance_id so the
            # registry row (and the state-store row keyed on it) is REPLACED instead
            # of a fresh id leaving the old STOPPED row behind as a ghost duplicate.
            # Identity stability is also what keeps per-instance derivations (e.g.
            # the pty worktree name, #779) the same across a stop→resume cycle.
            instance.instance_id = resume_target.instance_id
            # And carry the EXPLICIT worktree name when the target has one (#1241) — a
            # session rediscovered from its keeper sidecar was carded under a fresh id, so
            # for it the derivation above is exactly what does not hold. Dropping the name
            # here would resume into a new, empty worktree and orphan the one holding the
            # session's uncommitted work.
            instance.worktree_name = resume_target.worktree_name
            # The old Rex tab, if any, so the pty spawn closes it first (TASK-636).
            instance.rex_session_id = resume_target.rex_session_id
            instance.rex_block_id = resume_target.rex_block_id
        # Register under instance_id — the stable UUID minted by RemoteControlInstance
        # (via new_instance_id default_factory) or carried over from the instance
        # being resumed, NOT the project name.
        self._registry._instances[instance.instance_id] = instance  # on the loop
        # The spawn owns this STARTING row until its readiness wait ends, and then its startup
        # watch does: the poll loop must not decide a death that this spawn reads (TASK-545).
        self._registry._spawn_in_flight[instance.instance_id] = name

        # One spawn-event chokepoint for both modes: the instance is registered, STARTING,
        # and its resume_mode is now resolved. A "ready" follows iff it reaches RUNNING.
        self._record._emit_lifecycle("spawn", instance)
        if instance.resume_mode == "pty":  # pragma: skip-on-win
            return SpawnOutcome(
                instance=await self._spawn_pty(
                    instance,
                    proj,
                    name,
                    log_path,
                    permission_mode,
                    resume,
                    resume_session_id=resume_session_id,
                ),
                created=True,
                warnings=spawn_warnings,
            )

        try:
            # resolved_name (not the bare project name) becomes --name here (#780) —
            # the standard subcommand form is the only one with an equivalent flag.
            proc = await asyncio.to_thread(
                self._launch._popen,
                proj.path,
                log_path,
                resolved_name,
                spawn_mode,
                permission_mode,
                raw_path,
                create_session=create_session,
            )
        except (OSError, ClaudeNotFound) as exc:
            # Binary unresolvable / not executable: fail the instance cleanly
            # instead of leaving it stuck in STARTING.
            # Redacted and bounded like every other `error_detail` writer (TASK-515).
            instance.error_detail = redact.redact_for_disk(str(exc))[-2000:]
            _log.warning("spawn of %s failed to launch: %s", name, instance.error_detail)
            instance.status = InstanceStatus.ERROR
            await self._registry._persist()
            # created=True: a new registry row exists (in ERROR), not a reused one.
            return SpawnOutcome(instance=instance, created=True, warnings=spawn_warnings)
        self._registry._procs[instance.instance_id] = proc
        instance.bridge_pid = proc.pid
        # ONE sample for both halves (#1399). Two `to_thread` hops would put a full
        # suspension point between them, and a bridge that dies in that window — a startup
        # failure, which is exactly what this runs before `_await_ready` to catch — can have
        # its pid recycled, leaving a pair describing two processes. `stop()` signals and
        # force-kills the tree behind that pair. The keeper states the same rule for its
        # sidecar; both now go through the one helper so they cannot drift apart.
        instance.bridge_proc_start, instance.bridge_start_ticks = await asyncio.to_thread(
            procutil.proc_start_pair, proc.pid
        )
        # The boot these ticks belong to (#1401), so `is_live_process` can reject a later
        # boot's recycled pid on identity rather than on the wall-clock epoch NTP moves. A
        # separate hop from the pair is fine: boot_id is a system-wide per-boot value, not a
        # per-pid one, so it needs no atomic sample with this pid's ticks. Off-thread to keep
        # even a tiny `/proc/sys` read off the event loop, like the pair read above.
        instance.bridge_boot_id = await asyncio.to_thread(procutil.proc_boot_id)

        markers = await asyncio.to_thread(self._await_ready, raw_path, proc)
        await self._apply_markers_with_detail(instance, markers, proc)
        await asyncio.to_thread(self._flush_redacted_mirror, instance)
        if markers.poison_reason is not None:
            await self._heal_poisoned_reattach(instance, proc, proj.path, markers.poison_reason)
        else:
            await self._post_spawn_enrich(instance, proj.path)
        await self._registry._persist()
        # A bridge still STARTING after the synchronous readiness wait may yet
        # register (slow start) or may be alive-but-stuck (e.g. it couldn't
        # authenticate to the controller). Watch it off the request path so it is
        # only ever promoted to RUNNING once it actually registers an environment.
        if instance.status is InstanceStatus.STARTING:
            self._start_startup_watch(instance.instance_id)
        return SpawnOutcome(instance=instance, created=True, warnings=spawn_warnings)

    async def resume(self, instance_id: str) -> RemoteControlInstance:
        """Re-spawn a stopped/crashed bridge; the instance only.

        The thin wrapper over :meth:`resume_detailed`, mirroring
        :meth:`spawn` / :meth:`spawn_detailed`. Callers that must tell "revived" from
        "the cap handed back a DIFFERENT, already-live bridge" need the outcome, not the
        instance — see :meth:`resume_detailed`.
        """
        return (await self.resume_detailed(instance_id)).instance

    async def resume_detailed(
        self, instance_id: str, *, create_session: bool = True
    ) -> SpawnOutcome:
        """Re-spawn a stopped/crashed bridge, reconnecting to its prior session.

        Returns the full :class:`~clauster.runner.SpawnOutcome` because a resume can
        legitimately decline to revive anything: standard bridges are capped at one live per
        project, and the cap is enforced by RETURNING the live bridge rather than
        raising (#1145). Dropping ``created``/``reason`` here made the API answer a
        declined resume with **200 and an instance that was never revived** — usually a
        different bridge, though the cap and the pty already-live path can both hand back
        the target itself — which the dashboard then reported as success. A silent failure
        in the bridge lifecycle, the one thing this project's first invariant forbids.

        Re-running ``claude remote-control`` in the same cwd reconnects to the
        existing environment + session (the bridge-pointer.json the prior run
        left behind drives it — empirically confirmed). We reuse the stopped
        instance's stored ``spawn_mode``/``permission_mode`` so the resume keeps
        the same permission mode (a *fresh* bare start would drop back to the
        default 'ask'). The session id, which a reconnecting bridge does NOT
        re-log, is recovered from the pointer by :meth:`_spawn_locked`'s enrich step.
        When ``create_session`` is true, a standard resume first clears an archived or
        deleted anchor whose environment holds no other open session (TASK-598), so the
        bridge starts one new session instead of none.

        Also reuses the stopped instance's ``label`` as the custom-name input
        (#780) when — and only when — it differs from the project name: a standard
        bridge's ``label`` is whatever was resolved as its ``--name`` at first launch
        (a real custom name, or the project name as fallback). Threading a *real*
        custom name back through keeps it across a resume; a bare project-name label
        is passed as ``None`` so resume takes the same trusted fast-path as first
        spawn (``_normalize_custom_name(None, …)``) instead of re-running the project
        name through the validator — which would raise on a name a first spawn
        accepted, an asymmetry (Greptile #811).
        """
        from .runner import UnknownProject

        existing = self._registry._instances.get(instance_id)
        if existing is None:
            raise UnknownProject(f"no managed instance to resume: {instance_id!r}")
        # Only forward a label that is a genuine custom name; a bare project-name label
        # → None so the fallback path (not the validator) runs on resume, exactly as it
        # did on first spawn where custom_name was None.
        carried_name = existing.label if existing.label != existing.project else None
        return await self.spawn_detailed(
            existing.project,
            spawn_mode=existing.spawn_mode,
            permission_mode=existing.permission_mode,
            # Honor the mode recorded at first launch so stop() and resume() always
            # agree: a config flip (e.g. launch_mode: pty) must not silently change the
            # mode of an already-running/stopped bridge (#777).
            resume_mode=existing.resume_mode,
            # In pty mode this adds --continue so the flag-form bridge restores the
            # prior conversation; the standard subcommand path ignores it.
            resume=True,
            # Pin mode resolution + the pty idempotency check to THIS instance, so a
            # resume of a stopped pty session isn't misresolved against a concurrently
            # live standard bridge in the same project (#777).
            resume_target=existing,
            custom_name=carried_name,
            # False only from Force restart (instance_defaults.allow_force_restart): the
            # standard bridge then skips its pre-created session. The pty path ignores it.
            create_session=create_session,
        )

    # ----- pty / Interactive Session mode (true conversation resume) ------

    def _await_ready_pty(self, sidecar: Path, proc: subprocess.Popen) -> dict:
        """Block until the keeper publishes a connect URL, the keeper exits, or timeout."""
        deadline = time.monotonic() + _READY_TIMEOUT
        info: dict = {}
        while time.monotonic() < deadline:
            info = self._read_sidecar(sidecar) or info
            if proc.poll() is not None:  # keeper (and thus bridge) gone before ready
                return self._read_sidecar(sidecar) or info
            if info.get("connect_url") or info.get("state") in ("ready", "error"):
                return info
            time.sleep(_READY_POLL_INTERVAL)  # pragma: skip-on-win
        return info  # pragma: skip-on-win

    @classmethod
    def _keeper_failure_detail(cls, sidecar: Path, info: dict) -> str | None:
        """Return the redacted, bounded reason a pty keeper failed, for ``error_detail``.

        The sidecar's own ``error`` when the keeper wrote one (an openpty or spawn failure).
        With no sidecar at all, the keeper died before its first write: in the binary that
        includes a bootloader that could not unpack its own copy (a full temp dir,
        TASK-503), which reports only to the keeper's own log, so its tail is used.

        Redacted with the shape masks and bounded to the same 2000 characters as
        ``_capture_error_detail``, the other ``error_detail`` writer, which also masks secret
        flag values in the bridge stderr (invariant 4): the field is rendered inline, and
        both sources are text no redactor has seen (the keeper interpolates arbitrary
        exception text into its ``error``, #1389).
        """
        reason = info.get("error") if info else cls._keeper_log_tail(sidecar)
        return redact.redact_for_disk(reason)[-2000:] if isinstance(reason, str) else None

    @staticmethod
    def _keeper_log_tail(sidecar: Path) -> str | None:
        """Return the end of the keeper's own stdout/stderr log, or ``None`` when it is empty.

        The log is ``<sidecar>.log`` (``BridgeLaunch._popen_keeper``). The caller redacts
        and bounds it before it reaches the card, as for every ``error_detail``.
        """
        try:
            with sidecar.with_suffix(".log").open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                start = max(0, fh.tell() - 8192)
                fh.seek(start)
                raw = fh.read()
        except OSError:
            return None
        if start:
            # A window that begins mid-line could begin mid-secret, where the anchored
            # redaction patterns would miss it: keep whole lines only.
            raw = raw.partition(b"\n")[2]
        text = raw.decode("utf-8", errors="replace").strip()
        return text or None

    @staticmethod
    def _keeper_identity_from_sidecar(
        info: dict, launcher_pid: int
    ) -> tuple[int, float | None, int | None] | bool:
        """Return the keeper's own ``(pid, proc_start, start_ticks)`` when it is not the launch.

        A frozen keeper on POSIX is a fresh one-file instance (TASK-503,
        :func:`procutil.keeper_launch_env`): ``launcher_pid`` is its bootloader, and the
        keeper that holds the PTY is the bootloader's Python child, which writes its own
        pid to the sidecar. ``True`` when there is nothing to change (no sidecar pid yet, or
        it IS the launch, as for a source install); ``False`` when the pid fails the gate.

        The gate (:func:`procutil.is_keeper_child_of`) runs on both sides of the one
        :func:`procutil.proc_start_pair` read. The sidecar is a file on disk and this pid
        reaches ``_cleanup_keeper``'s tree kill, so it must be the bootloader's own keeper
        child. Checking again after the read fences the pair: a keeper that exited, and a
        pid the OS recycled, between the first check and the read would no longer name the
        bootloader as its parent.
        """
        pid = _row_int(info.get("keeper_pid"))
        if pid is None or pid == launcher_pid:
            return True
        if not procutil.is_keeper_child_of(pid, launcher_pid):
            return False
        created, ticks = procutil.proc_start_pair(pid)
        if not procutil.is_keeper_child_of(pid, launcher_pid):
            return False
        return pid, created, ticks

    async def _adopt_keeper_identity(
        self, instance: RemoteControlInstance, info: dict, proc: subprocess.Popen
    ) -> None:
        """Record the keeper's own pid and start pair in place of the launch's (TASK-503).

        Rediscovery, the sidecar sweep (``keeper_pid in held_keepers``) and the stop paths
        all identify a keeper by the pid in its sidecar, so the row must carry that pid. The
        three fields are replaced together, never one alone (the trio rule of
        ``Rediscovery._recover_keeper_identity``). The ``Popen`` stays in ``_procs``: the
        bootloader is this process's child, and the poll loop, or ``stop()``, reaps it
        through that handle.

        Asked only while the launch is unreaped, so its pid cannot have been reused, and
        only off Windows: the frozen keeper there stays one process
        (:func:`procutil.keeper_launch_env`), and a two-process launch there is unmeasured.
        A refusal keeps the launch pid, which the stop paths still wind down (the
        bootloader carries the keeper's command line), and is logged once per launch.
        """
        if (
            not _ADOPT_KEEPER_CHILD
            or instance.keeper_pid is None
            or instance.keeper_pid != proc.pid  # already adopted, or not this launch's row
            or proc in self._keeper_adoption_refused
            or proc.poll() is not None  # the launch is gone: no live keeper to adopt
        ):
            return
        found = await asyncio.to_thread(self._keeper_identity_from_sidecar, info, proc.pid)
        if found is True or instance.keeper_pid != proc.pid:
            return  # nothing to adopt, or the row moved on to another launch meanwhile
        if found is False:
            self._keeper_adoption_refused.add(proc)
            _log.warning(
                "keeper sidecar of %s names pid %r, which is not the keeper child of launch "
                "pid %s; keeping the launch pid",
                instance.project,
                info.get("keeper_pid"),
                proc.pid,
            )
            return
        instance.keeper_pid, instance.keeper_proc_start, instance.keeper_start_ticks = found

    def _apply_pty_info(
        self,
        instance: RemoteControlInstance,
        info: dict,
        proc: subprocess.Popen,
        *,
        keeper_dead: bool | None = None,
    ) -> None:
        """Fold the keeper sidecar into the instance (the pty analogue of `_apply_markers`).

        ``keeper_dead`` is the caller's own reading of ``proc.poll()``, when it already decided
        from it (``_apply_pty_info_with_detail``); otherwise it is read here.
        """
        prev_status = instance.status
        bp = _row_int(info.get("bridge_pid"))
        if bp is not None:
            instance.bridge_pid = bp
            ps = info.get("bridge_proc_start")
            if isinstance(ps, (int, float)) and not isinstance(ps, bool):
                instance.bridge_proc_start = float(ps)
            # From the SIDECAR, never re-measured off the live pid (#1399): a fresh
            # `proc_start_ticks` read would agree with whatever holds that pid by
            # construction, so it could authenticate a recycled process the sidecar's own
            # pair rejects. The keeper writes both halves in one breath for this reason.
            instance.bridge_start_ticks = _row_int(info.get("bridge_start_ticks"))
            # The keeper spawned this pty bridge in THIS process, so it is running in the
            # current boot (#1401). The sidecar records no boot id, so stamp the live one beside
            # the ticks — otherwise a pty spawn (which returns before `_spawn_locked`'s own
            # stamp) persists boot-id-less and keeps the coarse-epoch fallback until a later
            # reattach re-stamps it. Read inline rather than off-thread like the other stamp
            # sites: `/proc/sys/kernel/random/boot_id` is a fixed 37-byte kernel-memory
            # pseudo-file, not disk I/O, so it cannot stall the loop — and this method is a sync
            # helper called from two on-loop sites, so a thread hop would have to be plumbed
            # through both.
            instance.bridge_boot_id = procutil.proc_boot_id()
        if sid := info.get("session_id"):
            instance.starter_session_id = sid
        if url := info.get("connect_url"):
            instance.url = url
        # Assigned unconditionally, unlike the fields above: those only ever gain a value
        # (a sidecar re-read during the startup watch must not un-learn a pid), but a note
        # is a statement about the CURRENT sidecar. Clearing it when the sidecar no longer
        # carries one is what lets an advisory go away instead of sticking to the card.
        instance.notice = _sidecar_notice(info)

        if keeper_dead is None:
            keeper_dead = proc.poll() is not None
        # A pty bridge is RUNNING once the keeper reports readiness: either a captured
        # connect URL, or state == "ready" (a --continue resume that reconnected without
        # re-printing the URL). A live keeper+bridge must never read as ERROR.
        ready = bool(info.get("connect_url")) or info.get("state") == "ready"
        if ready and not keeper_dead:
            instance.status = InstanceStatus.RUNNING
        elif info.get("state") == "error" or keeper_dead:
            instance.status = InstanceStatus.ERROR
        else:
            instance.status = InstanceStatus.STARTING  # let the startup-watch promote it
        if prev_status is not InstanceStatus.RUNNING and instance.status is InstanceStatus.RUNNING:
            self._record._emit_lifecycle("ready", instance)  # only on the transition

    async def _apply_pty_info_with_detail(
        self,
        instance: RemoteControlInstance,
        info: dict,
        proc: subprocess.Popen,
        sidecar: Path,
        *,
        keeper_dead: bool | None = None,
    ) -> None:
        """Fold the sidecar in, and give an ERROR row its ``error_detail`` in the same step.

        The detail is read BEFORE the row changes (TASK-542). Reading it after
        ``_apply_pty_info`` awaited a thread hop while the row already read ERROR, so the poll
        loop, an API read, or another task's persist saw ERROR with no reason. The keeper's
        liveness is read once and handed down, so the row cannot end ERROR on a death this
        step did not fetch a detail for; a death after the read is the next tick's to see.
        The startup watch passes its own reading as ``keeper_dead``, for the same reason.
        """
        if keeper_dead is None:
            keeper_dead = proc.poll() is not None
        detail = None
        if instance.error_detail is None and (keeper_dead or info.get("state") == "error"):
            detail = await self._failure_detail_soon(sidecar, info)
        self._apply_pty_info(instance, info, proc, keeper_dead=keeper_dead)
        if instance.status is InstanceStatus.ERROR and instance.error_detail is None:
            instance.error_detail = detail

    async def _failure_detail_soon(self, sidecar: Path, info: dict) -> str | None:
        """Return ``_keeper_failure_detail``, with no suspension when a sidecar was read.

        A sidecar ``error`` is a short string already in memory, so it is redacted inline: the
        row stays STARTING across no ``await`` while the reason is fetched, so the poll loop
        cannot read a dead bridge on it as a crash in that step. Only the keeper's own log
        (no sidecar at all) is a disk read, and that goes to a thread.
        """
        if info:
            return self._keeper_failure_detail(sidecar, info)
        return await asyncio.to_thread(self._keeper_failure_detail, sidecar, info)

    async def _prepare_bridge_scope(self) -> str | None:
        """Probe task-limit scopes before the launch, so a cancelled spawn starts nothing.

        Return a warning for the operator when a limit is set but this bridge will not get it.
        """
        if self._config.instance_defaults.bridge_task_limit is None:
            return None
        support = await asyncio.to_thread(self._launch.prepare_scope)
        self._launch.use_scope_support(support)
        problem = await asyncio.to_thread(self._launch.scope_problem, support)
        return None if problem is None else f"This bridge has no task limit: {problem}"

    async def _spawn_pty(  # pragma: skip-on-win — pty mode is pywinpty-gated, off on Windows CI
        self,
        instance: RemoteControlInstance,
        proj: Project,
        name: str,
        log_path: Path,
        permission_mode: PermissionMode,
        resume: bool,
        resume_session_id: str | None = None,
    ) -> RemoteControlInstance:
        """Spawn path for `resume_mode == "pty"`: launch the keeper, discover via sidecar."""
        if instance.spawn_mode == "worktree" and await asyncio.to_thread(
            _repo_has_no_commit, proj.path
        ):
            # The flag form exits at once when `--worktree` has no commit to branch from, and
            # says why only on its terminal (TASK-555). Fail the start here with the reason,
            # before any keeper exists, like a launch failure below.
            _log.warning("pty spawn of %s refused: the repository has no commit", name)
            instance.error_detail = _NO_COMMIT_DETAIL
            instance.status = InstanceStatus.ERROR
            await self._registry._persist()
            return instance
        if instance.rex_session_id is not None and instance.rex_block_id is not None:
            # A Resume of a Rex-launched bridge: close its dead tab, which still holds the
            # old bridge's unredacted scrollback, before anything new starts (TASK-636).
            await asyncio.to_thread(
                self._launch.close_rex_tab, instance.rex_session_id, instance.rex_block_id
            )
            instance.rex_session_id = instance.rex_block_id = None
        if self._config.claude.pty_launcher == "rex":
            # Opt-in (TASK-636): a Rex tab holds the terminal in place of the keeper. Reached
            # after the same gates as the keeper launch, and never unified with it.
            return await self._spawn_pty_rex(
                instance,
                proj,
                name,
                log_path,
                permission_mode,
                resume,
                resume_session_id=resume_session_id,
            )
        # The sidecar stays keyed off the public log_path; the bridge's --debug-file goes
        # to the private raw parse-source (== log_path unless on-disk redaction is on).
        sidecar = self._sidecar_path_for(log_path)
        # The redacted live-screen tap is opt-in (claude.pty_screen_enabled, #534) and only
        # passed to the keeper when on — off by default, the keeper drains as before with no
        # pyte dependency and no screen sidecar written.
        screen_sidecar = (
            self._screen_sidecar_path_for(log_path)
            if self._config.claude.pty_screen_enabled
            else None
        )
        # Absolute: the bridge resolves it in the project and the keeper, which reads it back
        # for the login check, in its own log directory (TASK-616).
        debug_path = Path(os.path.abspath(instance.bridge_raw_log_path or log_path))
        bridge_argv = self._launch._build_pty_bridge_argv(
            debug_path,
            name,
            permission_mode,
            resume=resume,
            resume_session_id=resume_session_id,
            worktree_name=self._pty_worktree_name(instance),
        )
        try:
            bridge_argv[0] = resolve_binary(bridge_argv[0])
            proc = await asyncio.to_thread(
                self._launch._popen_keeper,
                proj.path,
                sidecar,
                bridge_argv,
                screen_sidecar,
                state_dir=self._config.state_dir,
            )
        except (OSError, ClaudeNotFound) as exc:
            # Redacted and bounded like every other `error_detail` writer (TASK-515).
            instance.error_detail = redact.redact_for_disk(str(exc))[-2000:]
            _log.warning("pty spawn of %s failed to launch: %s", name, instance.error_detail)
            instance.status = InstanceStatus.ERROR
            await self._registry._persist()
            return instance
        self._registry._procs[instance.instance_id] = proc
        instance.keeper_pid = proc.pid
        # Snapshot the keeper's start identity with its pid (#1178) so a later `forget` can
        # tell THIS keeper from another one that inherited the pid. Read immediately after
        # the spawn, while the process is certainly still ours; None (an already-exited
        # keeper, or a psutil error) degrades to the cmdline-only gate rather than pairing
        # the pid with a start time that isn't its own.
        #
        # ONE `proc_start_pair` read for both halves (#1402), not a create-time read plus a
        # ticks read: the boot-relative half is what keeps this identification from moving
        # when NTP corrects the host clock, and sampling the two separately can straddle a
        # pid recycle and produce a pair describing two different processes.
        instance.keeper_proc_start, instance.keeper_start_ticks = await asyncio.to_thread(
            procutil.proc_start_pair, proc.pid
        )
        info = await asyncio.to_thread(self._await_ready_pty, sidecar, proc)
        await self._adopt_keeper_identity(instance, info, proc)
        # An ERROR row carries whatever the keeper recorded (openpty/spawn failure, or its own
        # log when it died before any sidecar), redacted and bounded; the bridge's own failure
        # reason, if any, is in its --debug-file on disk.
        await self._apply_pty_info_with_detail(instance, info, proc, sidecar)
        await asyncio.to_thread(self._flush_redacted_mirror, instance)
        await self._registry._persist()
        if instance.status is InstanceStatus.STARTING:
            self._start_startup_watch(instance.instance_id)
        return instance

    # ----- pty bridge in a Rex tab (claude.pty_launcher: rex, TASK-636) ----------------------
    # Kept apart from the keeper launch above: no keeper, no Popen, and readiness read from the
    # Rex tab's screen rather than a sidecar the keeper writes. Clauster writes the sidecar for
    # a Rex launch itself, in the keeper's format but with no `keeper_pid`, so the reattach after
    # a restart reads the connect facts and the Rex ids from it unchanged.

    def _open_rex_tab(
        self, instance: RemoteControlInstance, proj: Project, bridge_argv: list[str], debug: Path
    ) -> tuple[rex_launcher.RexClient, str, str]:
        """Open the bridge's Rex tab; return the client, the session id and the block id.

        Synchronous (Rex calls and a DB read): run it in a thread. Every refusal raises
        :class:`~clauster.rex_launcher.RexError` BEFORE the tab exists: a credential-shaped
        variable in the environment (Rex saves it), a missing ``rex`` or a Rex server that
        does not answer.
        """
        env = self._launch.rex_bridge_env()
        names = rex_launcher.credential_env_names(env)
        if names:
            raise rex_launcher.RexError(rex_launcher.credential_refusal(names))
        client = self._launch.rex_client(env)
        client.check_server()
        stored = self._rex_sessions.get(instance.project)
        session_id = client.project_session(instance.project, stored)
        if session_id != stored:
            self._rex_sessions.set(instance.project, session_id)
        cwd = Path(os.path.abspath(proj.path))
        block_id = client.open_bridge_tab(
            session_id,
            # The bridge's name, plus the start of its instance id so the label is unique to
            # this bridge: a failed open finds a tab it may still have made by this label.
            label=f"{instance.label} [{instance.instance_id[:8]}]",
            argv=self._launch._scoped_argv(bridge_argv, cwd),
            cwd=cwd,
            env=env,
            # One key per spawn, so a request Rex receives twice makes one tab.
            idempotency_key=f"clauster:{instance.instance_id}:{debug.name}",
        )
        return client, session_id, block_id

    async def _fail_rex_launch(
        self, instance: RemoteControlInstance, name: str, reason: str
    ) -> RemoteControlInstance:
        """End a Rex launch that failed before its bridge ran, as an ERROR row with the reason."""
        # Redacted and bounded like every other `error_detail` writer (TASK-515).
        instance.error_detail = redact.redact_for_disk(reason)[-2000:]
        _log.warning("pty spawn of %s in Rex failed: %s", name, instance.error_detail)
        instance.status = InstanceStatus.ERROR
        await self._registry._persist()
        return instance

    async def _spawn_pty_rex(  # pragma: skip-on-win — pty mode is off on Windows CI
        self,
        instance: RemoteControlInstance,
        proj: Project,
        name: str,
        log_path: Path,
        permission_mode: PermissionMode,
        resume: bool,
        resume_session_id: str | None = None,
    ) -> RemoteControlInstance:
        """Spawn path for a pty bridge in a Rex tab (``claude.pty_launcher: rex``, TASK-636).

        Runs after the same trust, remote-control and cap gates as the keeper launch. The
        argv is the keeper's own flag-form argv, with the claude binary resolved to an
        absolute path. Any failure before the bridge runs is an ERROR row that names it,
        with no fallback to the keeper (invariant 1).
        """
        launched_at = time.monotonic()
        sidecar = self._sidecar_path_for(log_path)
        debug_path = Path(os.path.abspath(instance.bridge_raw_log_path or log_path))
        bridge_argv = self._launch._build_pty_bridge_argv(
            debug_path,
            name,
            permission_mode,
            resume=resume,
            resume_session_id=resume_session_id,
            worktree_name=self._pty_worktree_name(instance),
        )
        try:
            bridge_argv[0] = resolve_binary(bridge_argv[0])
        except (OSError, ClaudeNotFound) as exc:
            return await self._fail_rex_launch(instance, name, str(exc))
        # The open runs in a worker thread that a cancel cannot stop. The thread itself
        # decides, under a lock, whether the spawn still wants the tab it made: a cancel
        # (even asyncio.run's cancel-all at shutdown, which also cancels the to_thread
        # wrapper) sets `abandoned`, and the thread then closes its tab before it returns.
        abandoned = threading.Event()
        lock = threading.Lock()
        opened: list[tuple[str, str]] = []

        def _open() -> tuple[rex_launcher.RexClient, str, str]:
            """Open the tab, then keep it only if the spawn still waits for it."""
            result = self._open_rex_tab(instance, proj, bridge_argv, debug_path)
            with lock:
                if abandoned.is_set():
                    self._launch.close_rex_tab(result[1], result[2])
                    raise rex_launcher.RexError("the spawn was cancelled while its tab opened")
                opened.append((result[1], result[2]))
            return result

        try:
            client, session_id, block_id = await asyncio.to_thread(_open)
        except asyncio.CancelledError:
            with lock:
                abandoned.set()
                ready = list(opened)
            # Recorded as for a cancel after the tab opened (below), so a later save does not
            # leave a STARTING row with no pid that the next start reads as a crash.
            instance.intentional_stop = True
            instance.status = InstanceStatus.STOPPED
            for sid, bid in ready:  # the thread finished first: close its tab here
                self._close_rex_tab_detached(sid, bid)
            raise
        except (OSError, rex_launcher.RexError) as exc:
            return await self._fail_rex_launch(instance, name, str(exc))
        instance.rex_session_id = session_id
        instance.rex_block_id = block_id
        try:
            return await self._run_rex_launch(
                instance, client, sidecar, debug_path, name, launched_at=launched_at
            )
        except BaseException:
            # A cancel (a shutdown) or a bug after the tab opened. Record the end first, so
            # any later save says so (not a STARTING row that the next start reads as a
            # crash), then close the tab so nothing runs that no row tracks.
            instance.intentional_stop = True
            instance.status = InstanceStatus.STOPPED
            self._close_rex_tab_detached(session_id, block_id)
            raise

    def _close_rex_tab_detached(self, session_id: str, block_id: str) -> None:
        """Close a Rex tab in a new thread that outlives this task and the event loop.

        Not the loop's executor: at an ``asyncio.run`` teardown that executor may already be
        shut down. A non-daemon thread finishes before the interpreter exits.
        """
        threading.Thread(
            target=self._launch.close_rex_tab,
            args=(session_id, block_id),
            name="clauster-rex-close",
            daemon=False,
        ).start()

    async def _run_rex_launch(  # pragma: skip-on-win — pty mode is off on Windows CI
        self,
        instance: RemoteControlInstance,
        client: rex_launcher.RexClient,
        sidecar: Path,
        debug_path: Path,
        name: str,
        *,
        launched_at: float,
    ) -> RemoteControlInstance:
        """Find the bridge in its new Rex tab and wait for it to be ready (TASK-636)."""
        session_id = instance.rex_session_id or ""
        block_id = instance.rex_block_id or ""
        boot_id = await asyncio.to_thread(procutil.proc_boot_id)
        base: dict[str, object] = {
            "launcher": "rex",
            "rex_session_id": session_id,
            "rex_block_id": block_id,
            "state": "starting",
            "boot_id": boot_id,
            "worktree_name": self._pty_worktree_name(instance),
        }
        # The sidecar first: a restart finds the bridge of a row with these tab ids and no
        # pid through it, so a row must never name a tab that no sidecar names.
        await asyncio.to_thread(pty_keeper._write_sidecar, sidecar, base)
        # Saved at once, so a Clauster restart from here on still knows the tab: a Resume or
        # a forget of the card then closes it. Saved without the bridge's pids on purpose,
        # until the readiness wait ends: a row with live pids could be adopted by another
        # Clauster process while this spawn still owns it (as for a keeper launch).
        await self._registry._persist()
        try:
            pid = await asyncio.to_thread(client.bridge_pid, session_id, block_id, debug_path)
        except rex_launcher.RexError as exc:
            # Something else holds the tab: stop it, so nothing runs that no row tracks.
            await asyncio.to_thread(self._launch.close_rex_tab, session_id, block_id)
            return await self._fail_rex_launch(instance, name, str(exc))
        if pid is None:
            if await asyncio.to_thread(client.tab_closed, session_id, block_id):
                # A person closed the tab before the bridge ran: a stop, not a failure.
                instance.intentional_stop = True
                instance.status = InstanceStatus.STOPPED
                await self._registry._persist()
                return instance
            # Exited before it was ever the bridge (a bad flag, a missing node): the tab stays
            # open with the program's own output, and the row carries the end of it.
            reason = await asyncio.to_thread(client.exit_reason, session_id, block_id)
            return await self._fail_rex_launch(
                instance, name, reason or "The bridge exited in its Rex tab before it started."
            )
        # ONE `proc_start_pair` read for both halves (#1399), as for a keeper-launched bridge.
        start, ticks = await asyncio.to_thread(procutil.proc_start_pair, pid)
        instance.bridge_pid = pid
        instance.bridge_proc_start = start
        instance.bridge_start_ticks = ticks
        instance.bridge_boot_id = boot_id
        base.update(bridge_pid=pid, bridge_proc_start=start, bridge_start_ticks=ticks)
        await asyncio.to_thread(pty_keeper._write_sidecar, sidecar, base)
        grace_deadline = launched_at + _READY_TIMEOUT + self._config.claude.startup_grace_seconds
        # As for a keeper bridge: past the URL timeout a live bridge with no URL is ready with
        # no link, and a grace that ends first leaves it unregistered, an ERROR.
        url_deadline = launched_at + pty_keeper._URL_TIMEOUT
        seen = await asyncio.to_thread(
            rex_launcher.await_ready,
            client,
            session_id,
            block_id,
            bridge_alive=self._rex_bridge_alive(instance),
            debug_log=debug_path,
            url_deadline=url_deadline,
            until=launched_at + _READY_TIMEOUT,
        )
        if seen.state == "exited":
            # Died before it was ready: a failed start, ERROR, as a dead keeper reads at the
            # readiness wait, unless a person closed the tab (then STOPPED).
            await self._end_rex_startup(instance, client, sidecar, base, in_watch=False)
        else:
            await self._apply_rex_readiness(instance, seen, client, sidecar, base)
        await asyncio.to_thread(self._flush_redacted_mirror, instance)
        await self._registry._persist()
        if instance.status is InstanceStatus.STARTING:
            self._start_startup_watch(
                instance.instance_id,
                watch=self._watch_rex_startup(
                    instance,
                    client,
                    sidecar,
                    base,
                    debug_path,
                    url_deadline=url_deadline,
                    grace_deadline=grace_deadline,
                ),
            )
        return instance

    def refresh_rex_sidecar(self, instance: RemoteControlInstance) -> None:
        """Read the tab of a STARTING Rex-launched bridge that no watch reads into its sidecar.

        Synchronous (a Rex call and file I/O): run it in a thread. For a bridge reattached
        after a Clauster restart during its startup, the one thing that marked its sidecar
        ready (this process's startup watch) is gone. The poll loop calls this, then reads
        the sidecar as for any other bridge. Only a ready screen is written, so a failure
        here leaves the row as it was. A login or Settings Error screen is not written either,
        so such a row stays STARTING until it is stopped: no grace timer runs for a row that
        a restart reattached. A no-op for every other row. A connect URL counts once two
        reads, on two calls, show the same id (:func:`~clauster.rex_launcher.scan_screen`).
        """
        pid = instance.bridge_pid
        session_id, block_id = instance.rex_session_id, instance.rex_block_id
        if pid is None or session_id is None or block_id is None:
            return
        for sidecar in self._rediscovery._keeper_sidecars_for(instance.project):
            info = self._read_sidecar(sidecar)
            if (
                not info
                or info.get("launcher") != "rex"
                or info.get("bridge_pid") != pid
                or info.get("state") != "starting"
            ):
                continue
            try:
                text = self._launch.rex_client(timeout=rex_launcher.PROBE_TIMEOUT).screen_text(
                    session_id, block_id
                )
            except rex_launcher.RexError as exc:
                _log.info("could not read Rex tab %s: %s", block_id, exc)
                return
            started = instance.bridge_proc_start
            url_due = started is not None and time.time() >= started + pty_keeper._URL_TIMEOUT
            cmdline = rex_launcher._process_cmdline(pid) or []
            seen = rex_launcher.scan_screen(
                text,
                debug_log=pty_keeper._debug_log_from_argv(cmdline),
                url_due=url_due,
                seen_id=self._rex_seen_ids.get(instance.instance_id),
            )
            if seen.state == "starting" and seen.session_id is not None:
                self._rex_seen_ids[instance.instance_id] = seen.session_id
            elif seen.state == "ready":
                self._rex_seen_ids.pop(instance.instance_id, None)
                info.update(
                    state="ready", connect_url=seen.connect_url, session_id=seen.session_id
                )
                pty_keeper._write_sidecar(sidecar, info)
            return

    @staticmethod
    def _rex_bridge_alive(instance: RemoteControlInstance) -> Callable[[], bool]:
        """Return a check that the bridge pid recorded on ``instance`` NOW is still that bridge."""
        pid = instance.bridge_pid
        start = instance.bridge_proc_start
        ticks = instance.bridge_start_ticks
        boot = instance.bridge_boot_id
        if pid is None:
            return lambda: False
        return lambda: procutil.is_live_bridge(pid, start, start_ticks=ticks, boot_id=boot)

    async def _apply_rex_readiness(
        self,
        instance: RemoteControlInstance,
        seen: rex_launcher.Readiness,
        client: rex_launcher.RexClient,
        sidecar: Path,
        base: dict[str, object],
    ) -> None:
        """Fold what the Rex tab showed into the row and the sidecar (ready, error, starting).

        The Rex analogue of :meth:`_apply_pty_info`, kept separate from it. A screen that
        holds the bridge (the login or Settings Error screen) is an ERROR with the keeper's
        own text, and the tab is closed to stop the bridge, as the keeper stops it.
        """
        if seen.state == "ready":
            base.update(state="ready", connect_url=seen.connect_url, session_id=seen.session_id)
            await asyncio.to_thread(pty_keeper._write_sidecar, sidecar, base)
            if seen.session_id:
                instance.starter_session_id = seen.session_id
            if seen.connect_url:
                instance.url = seen.connect_url
            if instance.status is not InstanceStatus.RUNNING:
                instance.status = InstanceStatus.RUNNING
                self._record._emit_lifecycle("ready", instance)
        elif seen.state == "error":
            base.update(state="error", error=seen.error)
            await asyncio.to_thread(pty_keeper._write_sidecar, sidecar, base)
            # The reason first, then the status, with no await between them (TASK-544).
            instance.error_detail = redact.redact_for_disk(seen.error or "")[-2000:] or None
            instance.status = InstanceStatus.ERROR
            if instance.rex_session_id and instance.rex_block_id:
                await asyncio.to_thread(
                    self._launch.close_rex_tab, instance.rex_session_id, instance.rex_block_id
                )

    async def _end_rex_startup(
        self,
        instance: RemoteControlInstance,
        client: rex_launcher.RexClient,
        sidecar: Path,
        base: dict[str, object],
        *,
        in_watch: bool,
    ) -> None:
        """End a Rex-launched bridge that died while STARTING.

        A tab a person closed is a stop (STOPPED, TASK-636). Otherwise the reason is the
        program's exit and the end of its screen, read BEFORE the status changes (TASK-542):
        at the readiness wait the row is ERROR, a failed start, and in the startup watch the
        poll loop's own rule decides CRASHED or STOPPED (:meth:`_reconcile_startup_death`),
        as for a keeper bridge that died during startup.
        """
        session_id = instance.rex_session_id or ""
        block_id = instance.rex_block_id or ""
        base.update(state="exited")
        await asyncio.to_thread(pty_keeper._write_sidecar, sidecar, base)
        if await asyncio.to_thread(client.tab_closed, session_id, block_id):
            instance.intentional_stop = True
            instance.status = InstanceStatus.STOPPED
            return
        detail = await asyncio.to_thread(client.exit_reason, session_id, block_id)
        if in_watch:
            await self._reconcile_startup_death(instance)
            instance.error_detail = detail
            return
        instance.error_detail = detail or "The bridge exited in its Rex tab before it was ready."
        instance.status = InstanceStatus.ERROR

    async def _watch_rex_startup(
        self,
        instance: RemoteControlInstance,
        client: rex_launcher.RexClient,
        sidecar: Path,
        base: dict[str, object],
        debug_path: Path,
        *,
        url_deadline: float,
        grace_deadline: float,
    ) -> None:
        """Resolve a Rex-launched bridge that was still STARTING after the readiness wait.

        Reads the tab until the URL timeout, as the keeper does, then a live bridge with no
        URL is ready with no link. When ``claude.startup_grace_seconds`` ends first, a bridge
        that is still unregistered is an ERROR, as in :meth:`_watch_startup`. Leaves the row
        alone when a stop or a resume replaced it meanwhile.
        """
        final = min(url_deadline, grace_deadline)
        bridge_alive = self._rex_bridge_alive(instance)
        while True:
            # Short looks, each in a thread, so a cancel (a shutdown) or a stop that replaced
            # the row ends the watch within one interval rather than at the URL timeout.
            seen = await asyncio.to_thread(
                rex_launcher.await_ready,
                client,
                instance.rex_session_id or "",
                instance.rex_block_id or "",
                bridge_alive=bridge_alive,
                debug_log=debug_path,
                url_deadline=url_deadline,
                until=min(final, time.monotonic() + _STARTUP_WATCH_INTERVAL),
            )
            if (
                self._registry._instances.get(instance.instance_id) is not instance
                or instance.status is not InstanceStatus.STARTING
            ):
                return
            if seen.state != "starting" or time.monotonic() >= final:
                break
        if seen.state == "starting" and url_deadline < grace_deadline:
            # The URL timeout came first, and the last look could not read the tab: a live
            # bridge past it is ready with no link, as for a keeper bridge.
            seen = rex_launcher.Readiness(state="ready")
        if seen.state == "exited":
            await self._end_rex_startup(instance, client, sidecar, base, in_watch=True)
        elif seen.state == "starting":
            # The grace ended before the URL timeout: alive but never registered (TASK-544).
            grace = self._config.claude.startup_grace_seconds
            instance.error_detail = _unregistered_detail(grace)
            instance.status = InstanceStatus.ERROR
        else:
            await self._apply_rex_readiness(instance, seen, client, sidecar, base)
        await asyncio.to_thread(self._flush_redacted_mirror, instance)
        await self._registry._persist()

    # ----- standard-mode readiness ----------------------------------------

    def _await_ready(self, log_path: Path, proc: subprocess.Popen) -> bridge_log.BridgeMarkers:
        """Block until the bridge is ready, errors, or times out.

        The log file is created by the bridge after exec, so poll-until-exists.
        Because the path is unique to this spawn, any markers found are ours.
        """
        deadline = time.monotonic() + _READY_TIMEOUT
        markers = bridge_log.BridgeMarkers()
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                # Exited before becoming ready — read whatever it logged.
                markers = self._read_markers(log_path)
                return markers
            markers = self._read_markers(log_path)
            if markers.trust_error or markers.poison_reason is not None:
                return markers
            if markers.is_ready:
                # A cold start logs its own "Created initial session" (starter_session_id);
                # a reattach doesn't. Only a reattach can reach the poll loop and then have
                # its re-adopted session torn down as archived/deleted (#671), so give it a
                # bounded grace to surface that poison before we call it RUNNING.
                if markers.starter_session_id is not None:
                    return markers
                grace_deadline = time.monotonic() + _POISON_GRACE
                while time.monotonic() < grace_deadline:
                    time.sleep(_READY_POLL_INTERVAL)
                    if proc.poll() is not None:
                        return self._read_markers(log_path)
                    markers = self._read_markers(log_path)
                    if markers.poison_reason is not None:
                        return markers
                return markers  # grace elapsed clean -> a healthy reattach
            time.sleep(_READY_POLL_INTERVAL)
        return markers

    def _apply_markers(
        self,
        instance: RemoteControlInstance,
        markers: bridge_log.BridgeMarkers,
        proc: subprocess.Popen,
        *,
        proc_dead: bool,
    ) -> None:
        """Fold parsed markers into ``instance`` and derive its status from them plus liveness.

        Emits the ``ready`` lifecycle event only on the transition into RUNNING, never on
        every poll. ``proc_dead`` is the caller's one reading of ``proc.poll()``: the caller
        decides from that same reading which failure reason to fetch first (TASK-544).
        """
        prev_status = instance.status
        instance.bridge_id = markers.bridge_id or instance.bridge_id
        instance.environment_id = markers.environment_id or instance.environment_id
        instance.starter_session_id = markers.starter_session_id or instance.starter_session_id
        if markers.environment_id:
            instance.url = f"https://claude.ai/code?environment={markers.environment_id}"

        if markers.poison_reason is not None:
            # #867 L3: the bridge reached the poll loop but its reattached session was torn
            # down as archived/deleted (#671) — it would sit idle with no usable session.
            # Surface it as ERROR (not a misleading RUNNING); the caller stops the idle
            # bridge and clears the stale pointer so the next launch starts cold.
            instance.status = InstanceStatus.ERROR
        elif markers.is_ready and not proc_dead:
            instance.status = InstanceStatus.RUNNING
        elif markers.trust_error or proc_dead:
            # Genuine, terminal failure: the bridge rejected workspace trust, or it
            # exited before ever reaching the poll loop. Surface it as ERROR.
            instance.status = InstanceStatus.ERROR
        else:
            # Alive but hasn't logged readiness within _READY_TIMEOUT. A slow start
            # is not a failure: stay STARTING and let the startup watch promote it to
            # RUNNING (or end it if it later dies). Prevents a false "Failed to
            # start" on a bridge that is simply still coming up.
            instance.status = InstanceStatus.STARTING
        if prev_status is not InstanceStatus.RUNNING and instance.status is InstanceStatus.RUNNING:
            self._record._emit_lifecycle("ready", instance)  # only on the transition

    async def _apply_markers_with_detail(
        self,
        instance: RemoteControlInstance,
        markers: bridge_log.BridgeMarkers,
        proc: subprocess.Popen,
        *,
        proc_dead: bool | None = None,
    ) -> None:
        """Fold the markers in, and give a failed start its ``error_detail`` in the same step.

        The standard analogue of ``_apply_pty_info_with_detail`` (TASK-544). The stderr tail
        is read BEFORE the row changes, while it is still STARTING, so no reader sees ERROR
        with no reason during the thread hop. The bridge's liveness is read once and handed
        down, so the row cannot end ERROR on a death this step did not fetch a detail for.
        The read covers every ERROR outcome of :meth:`_apply_markers`. For a poisoned
        reattach the spawn's heal step then writes its own reason over the tail. The watch
        does not heal, so there the tail is the reason.

        The startup watch passes its own reading as ``proc_dead``. Its tick already found the
        bridge alive, and a death after that reading is the next tick's, which ends it as the
        poll loop would (CRASHED or STOPPED), not as a failed start here.
        """
        if proc_dead is None:
            proc_dead = proc.poll() is not None
        fails = (
            markers.poison_reason is not None
            or proc_dead
            or (markers.trust_error and not markers.is_ready)
        )
        if instance.error_detail is None and fails:
            await asyncio.to_thread(self._capture_error_detail, instance)
        self._apply_markers(instance, markers, proc, proc_dead=proc_dead)

    # ----- startup watch --------------------------------------------------

    def _start_startup_watch(
        self, instance_id: str, *, watch: Coroutine[object, object, None] | None = None
    ) -> None:
        """Launch (or replace) the background watch for a STARTING bridge.

        ``watch`` replaces the default :meth:`_watch_startup`, for a Rex-launched bridge
        (:meth:`_watch_rex_startup`); it is registered and cancelled the same way.
        """
        old = self._registry._startup_watches.pop(instance_id, None)
        if old is not None and not old.done():
            old.cancel()
        task = asyncio.create_task(
            watch if watch is not None else self._watch_startup(instance_id),
            name=f"startup-watch:{instance_id}",
        )
        self._registry._startup_watches[instance_id] = task

        def _done(t: asyncio.Task, _iid: str = instance_id) -> None:
            """Drop the finished watch from the registry and log an unexpected failure."""
            if self._registry._startup_watches.get(_iid) is t:
                self._registry._startup_watches.pop(_iid, None)
            if not t.cancelled() and (exc := t.exception()) is not None:
                _log.warning("startup-watch for %s failed: %s", _iid, exc)

        task.add_done_callback(_done)

    async def _watch_startup(self, instance_id: str) -> None:
        """Resolve a STARTING bridge off the request path.

        Re-reads the bridge's own readiness source until it registers — the bridge log
        for a standard bridge (:meth:`_apply_markers` promotes it to RUNNING, then the
        injected ``_post_spawn_enrich`` runs), the keeper sidecar for a pty bridge
        (:meth:`_apply_pty_info`; readiness is the connect URL, and no enrich step) — or
        until the ``startup_grace_seconds`` budget expires while it is still alive but
        unregistered, which is a failed start (ERROR), not a running bridge. Both legs
        re-flush the redacted mirror each tick. Process death during startup is delegated
        to the injected ``_reconcile_status`` so the CRASHED/STOPPED outcome matches the
        poll loop exactly, except for a pty keeper that left an ``error`` in its sidecar
        (the login screen, TASK-533): that is a failed start, ERROR, as at the readiness wait.
        A standard bridge's death keeps its stderr tail as the reason (TASK-578).
        The poll loop leaves the row alone while this watch runs (TASK-545), so the watch
        alone decides how a startup death ends, and counts and announces a crash itself
        (:meth:`_reconcile_startup_death`).
        """
        grace = self._config.claude.startup_grace_seconds
        deadline = time.monotonic() + grace
        while True:
            await asyncio.sleep(_STARTUP_WATCH_INTERVAL)
            instance = self._registry._instances.get(instance_id)
            proc = self._registry._procs.get(instance_id)
            if instance is None or proc is None or instance.status is not InstanceStatus.STARTING:
                return  # already resolved, stopped, or gone
            if proc.poll() is not None:  # exited during startup
                log_path = instance.bridge_debug_log_path
                if (  # pragma: skip-on-win — pty-mode (pywinpty-gated)
                    instance.resume_mode == "pty" and log_path is not None
                ):
                    sidecar = self._sidecar_path_for(log_path)
                    info = await asyncio.to_thread(self._read_sidecar, sidecar) or {}
                    # The sidecar's reason, or, for a bootloader unpack that outlasts the
                    # readiness wait and fails before the keeper's first sidecar write
                    # (TASK-503), the keeper's own log. A STARTING row carries no detail yet:
                    # `_spawn_pty` sets one only on an ERROR row, which starts no watch. Read
                    # before the status changes, so no reader sees the end state without its
                    # reason (TASK-542), and with no await when the sidecar holds it.
                    detail = await self._failure_detail_soon(sidecar, info)
                    if isinstance(info.get("error"), str):
                        # The keeper recorded why it failed before it exited, for example the
                        # login screen (TASK-533). That is a failed start, ERROR, as the
                        # readiness wait reads it, and not a crash or a clean stop.
                        self._apply_pty_info(instance, info, proc, keeper_dead=True)
                    else:
                        await self._reconcile_startup_death(instance)
                    instance.error_detail = detail
                else:
                    # A standard bridge's stderr tail is its own account of the death, for
                    # example a registration the server refused with 409 (TASK-578). Read
                    # before the status changes, so no reader sees the end state without it.
                    # A STARTING row carries no detail yet: each failed start that sets one
                    # also ends the row, and this watch then stops.
                    await asyncio.to_thread(self._capture_error_detail, instance)
                    await self._reconcile_startup_death(instance)
                await self._registry._persist()
                return
            log_path = instance.bridge_debug_log_path
            if log_path is None:
                return  # nothing to read from; leave it for the poll loop
            if instance.resume_mode == "pty":  # pragma: skip-on-win — pty-mode (pywinpty-gated)
                # PTY bridges register via the keeper sidecar, not the subcommand's
                # bridge-log markers; readiness is the connect URL appearing there.
                sidecar = self._sidecar_path_for(log_path)
                info = await asyncio.to_thread(self._read_sidecar, sidecar)
                await self._adopt_keeper_identity(instance, info or {}, proc)
                # A late keeper error (its sidecar says so while a frozen launch's bootloader
                # still runs, deleting its unpack dir, or claude's login screen, TASK-533):
                # keep the reason, as `_spawn_pty` does, because this watch never looks at
                # the row again.
                # This tick read the keeper alive above: a death since then is the next
                # tick's startup death, which reads the sidecar's error or reconciles it.
                await self._apply_pty_info_with_detail(
                    instance, info or {}, proc, sidecar, keeper_dead=False
                )
                # Keep the at-rest mirror current during pty startup too: poll_once
                # can't yet (bridge_pid is still unknown until the sidecar reveals it),
                # so without this the public log would stale out after _spawn_pty's
                # one-time flush if the bridge logs more before registering.
                await asyncio.to_thread(self._flush_redacted_mirror, instance)
                if instance.status is not InstanceStatus.STARTING:
                    await self._registry._persist()
                    return
            else:
                raw = instance.bridge_raw_log_path or log_path
                markers = await asyncio.to_thread(self._read_markers, raw)
                # This tick read the bridge alive above: hand that reading down, so a death
                # in the marker read is the next tick's startup death, not a failed start.
                await self._apply_markers_with_detail(instance, markers, proc, proc_dead=False)
                await asyncio.to_thread(self._flush_redacted_mirror, instance)  # at-rest log
                if instance.status is not InstanceStatus.STARTING:  # promoted, or trust ERROR
                    await self._post_spawn_enrich(
                        instance, self._project_path(instance.project) or log_path
                    )
                    await self._registry._persist()
                    return
            if time.monotonic() >= deadline:
                if proc.poll() is not None:
                    # It died after this tick's liveness read: not "alive but never
                    # registered". The next tick's death branch gives its own reason, or ends
                    # it CRASHED or STOPPED by the poll loop's rule.
                    continue
                # The reason first, then the status, with no await between them (TASK-544):
                # a reader in the detail read must not see ERROR with no reason. A standard
                # bridge's stderr tail is the bridge's own account. A pty bridge has no stderr
                # file (its output goes to the PTY), so it gets Clauster's own reason, as does
                # a standard bridge that wrote nothing to stderr.
                if instance.resume_mode != "pty":
                    await asyncio.to_thread(self._capture_error_detail, instance)
                if instance.error_detail is None:
                    instance.error_detail = _unregistered_detail(grace)
                instance.status = InstanceStatus.ERROR
                _log.warning(
                    "bridge %s (%s) is alive but never registered an environment within %.0fs; "
                    "marking ERROR (it is not connectable). Check the bridge debug log — a "
                    "common cause is the claude user lacking readable remote-control credentials.",
                    instance.project,
                    instance_id,
                    grace,
                )
                await self._registry._persist()
                return

    async def _reconcile_startup_death(self, instance: RemoteControlInstance) -> None:
        """End a STARTING row whose process died with no recorded reason, as the poll loop does.

        The outcome comes from the injected ``_reconcile_status``, so CRASHED or STOPPED
        matches the poll loop exactly. The poll loop leaves a watched STARTING row alone
        (TASK-545), so this watch counts and announces a crash, once. The task-limit reason is
        read before the status changes, so no reader sees the CRASHED row without it. A cancel
        during that read leaves a STARTING row, which the poll loop owns again once this
        watch is done, so the crash is still counted and announced, not lost.

        Only the process that runs the side-effecting poll loop announces (#1104). In a peer
        process (``clauster mcp`` keeps the watch of a bridge it spawned) the watch only
        reconciles, so the two processes never both announce one death. The exactly-once
        rule holds inside one process: the live service announces a peer's startup death
        only when it adopted the row before the death, and then by its own poll loop rules.
        """
        if not self._reports_crashes():
            self._reconcile_status(instance, False)
            return
        note = await self._crash_note(instance, instance.bridge_pid)
        prev_status = instance.status
        self._reconcile_status(instance, False)
        if prev_status is not InstanceStatus.CRASHED and instance.status is InstanceStatus.CRASHED:
            self._announce_crash(instance, note)
