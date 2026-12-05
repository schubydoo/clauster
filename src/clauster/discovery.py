"""Project discovery (feature 1) and workspace-trust resolution.

Synchronous: the app layer runs the route paths off the event loop via
``asyncio.to_thread`` (spec §10), but the runner's ``_discovered`` helper calls in from
the loop itself. So every filesystem probe under ``projects_root`` runs on a probe
thread with a time bound (:class:`_BoundedProber`): a hung mount costs a caller at most
:data:`PROBE_TIMEOUT_SECONDS` once, and is then skipped until it answers (TASK-586).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TypeVar

from .models import Project, TrustState

_log = logging.getLogger("clauster.discovery")

_T = TypeVar("_T")

# Path-traversal defense (spec §9): a directory is only usable as a project if
# its name is a safe single path component.
PROJECT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

# Windows reserved DEVICE names (#914): `mkdir("CON")` etc. raise a non-FileExistsError
# `OSError` on Windows (they're device handles, not paths), which the create/clone paths
# don't catch → a raw 500 instead of a clean 4xx. They pass `PROJECT_NAME_RE` (all letters),
# so reject them explicitly — on every OS, so behavior is uniform (they're never useful names).
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

CLAUDE_JSON = Path("~/.claude.json").expanduser()

# Discovery is hit on every /api/projects (4s poll) and many runner paths; an
# uncached scan is iterdir + 3 stat probes/dir + a full ~/.claude.json parse, and
# the first-paint preflight fan-out multiplies it. The cache below collapses the
# repeated scans within a short window while staying correct: it invalidates on a
# short TTL *and* on a change to either the projects_root directory mtime (a
# project added/removed) or the ~/.claude.json mtime (a trust change), so a bridge
# or trust state appearing/disappearing is never served stale past the TTL.
DISCOVERY_CACHE_TTL_SECONDS = 2.0

# How long one filesystem probe may take before discovery treats its path as hung
# (TASK-586). A FUSE or network mount that never answers made a plain stat block the
# event loop for minutes. A healthy local or LAN stat answers in milliseconds. A slow but
# working mount that misses this bound drops out of each scan it misses, with a warning.
PROBE_TIMEOUT_SECONDS = 1.0


class _BoundedProber:
    """Run discovery's filesystem probes on a daemon thread, bounded per path.

    :meth:`map` probes its paths in order on one *lane* thread and waits at most the
    timeout for each answer. When an answer does not come in time, the path the lane is
    blocked on is left out of the result and recorded as stuck, together with that lane;
    the caller moves on with a new lane for the remaining paths. If the awaited path
    answered just late and the lane already moved on, the path it moved on to had no full
    wait yet, so the new lane probes it again instead. While a stuck path's
    lane is still blocked, every later :meth:`map` skips that path, and every path under
    it, without starting a thread. So a stat that never returns holds one thread, never
    one per poll, and the paths below a hung mount point cost no wait at all. Once the
    stat returns, the lane exits (it is marked abandoned) and the path is probed again
    on the next scan.

    A probe that raises ends its lane and re-raises in the caller, as the inline stat
    did before. Two callers that hit a newly hung path at the same moment can each leave
    one thread on it. The record keeps both and expires only when both are gone. A path
    probed again after a late answer can also hold the old lane's thread, which is not
    recorded; it still costs one thread per hang, never one per poll.
    """

    def __init__(self, timeout_seconds: float) -> None:
        """Create a prober that waits ``timeout_seconds`` for each probe."""
        self._timeout = timeout_seconds
        self._lock = threading.Lock()
        self._stuck: dict[Path, list[threading.Thread]] = {}

    def stuck_paths(self) -> list[Path]:
        """Return the paths whose probe is still blocked (no I/O)."""
        with self._lock:
            for path, lanes in list(self._stuck.items()):
                lanes[:] = [lane for lane in lanes if lane.is_alive()]
                if not lanes:
                    del self._stuck[path]
            return list(self._stuck)

    def map(self, probe: Callable[[Path], _T], paths: Iterable[Path]) -> dict[Path, _T]:
        """Return ``{path: probe(path)}`` for each path that answered in time."""
        stuck = self.stuck_paths()
        # A lexical check only: a path under a hung mount point would hang too. A path
        # given twice is probed once, so a hang on it is always recorded.
        todo = [p for p in dict.fromkeys(paths) if not any(p.is_relative_to(s) for s in stuck)]
        results: dict[Path, _T] = {}
        while todo:
            todo = self._run_lane(probe, todo, results)
        return results

    def _run_lane(
        self, probe: Callable[[Path], _T], todo: list[Path], results: dict[Path, _T]
    ) -> list[Path]:
        """Probe ``todo`` on one new lane; return the paths still to probe, else ``[]``."""
        # Each answer names its path and holds a 1-tuple with the probe's value, or the
        # exception the probe raised.
        answers: queue.SimpleQueue[tuple[Path, tuple[_T] | Exception]] = queue.SimpleQueue()
        abandoned = threading.Event()
        current: list[Path] = [todo[0]]  # the path the lane works on
        stopped: list[bool] = [False]  # the lane gave up before it probed `current`

        def lane() -> None:
            """Probe ``todo`` in order until done, a probe raises, or the caller gives up."""
            for path in todo:
                # Publish the path before the check, so a caller that gives up after the
                # check reads the path this lane is really blocked on.
                current[0] = path
                if abandoned.is_set():
                    stopped[0] = True
                    return
                try:
                    value = probe(path)
                except Exception as exc:
                    answers.put((path, exc))
                    return
                answers.put((path, (value,)))

        def take(path: Path, answer: tuple[_T] | Exception) -> None:
            """Store one answer, or re-raise the exception it carries."""
            if isinstance(answer, Exception):
                raise answer
            results[path] = answer[0]

        thread = threading.Thread(target=lane, name="clauster-discovery-probe", daemon=True)
        thread.start()
        for _ in todo:
            try:
                take(*answers.get(timeout=self._timeout))
            except queue.Empty:
                break
        else:
            return []
        # The path whose answer the caller waited for when the bound ran out.
        waited = next(p for p in todo if p not in results)
        abandoned.set()
        blocked = current[0]
        # Answers the lane posted between the timeout and `abandoned` still count.
        while True:
            try:
                take(*answers.get_nowait())
            except queue.Empty:
                break
        rest = [p for p in todo[todo.index(blocked) + 1 :] if p not in results]
        if blocked in results:  # it answered late: nothing is stuck
            return rest
        if stopped[0] or blocked != waited:
            # Either the lane saw `abandoned` before it probed `blocked` and exited, or
            # the waited-for path answered just late and the lane moved on to `blocked`,
            # which had no full bound yet. Probe it again on a new lane.
            return [blocked, *rest]
        with self._lock:
            self._stuck.setdefault(blocked, []).append(thread)
        _log.warning(
            "discovery: %s did not answer within %.1fs (a hung mount?); "
            "skipping it until it answers",
            blocked,
            self._timeout,
        )
        return [p for p in rest if not p.is_relative_to(blocked)]


_PROBER = _BoundedProber(PROBE_TIMEOUT_SECONDS)


def _resolve(path: Path) -> Path:
    """Return ``path.resolve()`` (a probe for :class:`_BoundedProber`)."""
    return path.resolve()


def resolve_paths(paths: Iterable[Path]) -> dict[Path, Path]:
    """Return ``{path: path.resolve()}`` for each path that answered within the bound.

    For code outside discovery that resolves a session's working directory or a project
    path, often on the event loop (TASK-602). It shares discovery's stuck record, so a
    path under a folder that discovery found hung is left out at once, without a wait.
    The caller must treat a path that is left out as unknown: it matches nothing.
    """
    return _PROBER.map(_resolve, paths)


def bounded_realpath(path: Path) -> str | None:
    """Return ``os.path.realpath(path)``; ``None`` when it did not answer in time (TASK-610).

    The bridge-lifecycle lock is keyed by that realpath, so a Start, Stop or Resume runs
    this first and hands the result to the lock, which then walks nothing. A non-strict
    realpath does not raise on a missing or unreadable component, so ``None`` means only
    that the walk did not answer in time. It can still raise ``ValueError`` for a path
    with a NUL byte. A path under a folder already found hung answers ``None`` at once.

    The parent is probed first on the same lane. So a hung ``projects_root`` is recorded
    once, and every project under it then answers ``None`` with no wait and no thread.
    """
    return _PROBER.map(os.path.realpath, [path.parent, path]).get(path)


def _dir_state(path: Path) -> tuple[bool, bool]:
    """Return whether ``path`` is a directory and whether it is readable (a probe)."""
    return path.is_dir(), os.access(path, os.R_OK)


def dir_state(path: Path) -> tuple[bool, bool] | None:
    """Return ``(is_dir, readable)`` for ``path``; ``None`` when it did not answer in time.

    The bounded form of the ``projects_root`` check that config validation and
    ``clauster doctor`` run (TASK-602).
    """
    return _PROBER.map(_dir_state, [path]).get(path)


def _resolve_trusted(trusted: Iterable[Path]) -> set[Path]:
    """Resolve each trusted path through the prober; a hung one is left out.

    Leaving a path out can only make a project read as untrusted, never trusted, so
    a hung mount degrades trust in the deny direction.
    """
    return set(_PROBER.map(lambda path: path.resolve(), trusted).values())


def is_valid_project_name(name: str) -> bool:
    """Whether ``name`` is a safe single path component (path-traversal defense).

    Also rejects Windows reserved device names (``CON``, ``NUL``, ``COM1``…), which pass the
    character regex but can't be created as directories on Windows (#914).
    """
    if PROJECT_NAME_RE.fullmatch(name) is None:
        return False
    return name.upper() not in _WIN_RESERVED_NAMES


def _load_trusted_paths(claude_json: Path) -> set[Path]:
    """Return the set of paths with hasTrustDialogAccepted: true in ~/.claude.json.

    Trust inherits *down* a tree for non-repo directories, so the caller walks
    ancestors against this set — but a git repository requires its own key
    (Claude Code 2.1.232+); see :func:`_trust_state_against_resolved`.
    """
    try:
        data = json.loads(claude_json.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        # A non-UTF-8 file (UnicodeDecodeError, a ValueError) or deeply-nested JSON (a
        # RecursionError, which the recursive scanner raises on every supported interpreter
        # — the message changed from "maximum recursion depth exceeded" on <=3.13 to "Stack
        # overflow" on 3.14+, but not the type) degrades to the same "nothing trusted"
        # result as any other malformed claude.json — the contract is to never raise. So
        # does a >4300-digit int literal, a bare ValueError that is not a JSONDecodeError.
        # Degrading here is the deny direction: an unreadable file trusts nothing.
        return set()
    # A valid-JSON-but-non-dict top level (e.g. `[]`, `"x"`, `5`) parses fine but
    # has no `.get` — degrade it to "nothing trusted" like any other malformed file.
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return set()
    trusted: set[Path] = set()
    for raw_path, entry in projects.items():
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            trusted.add(Path(raw_path))
    return trusted


def _trust_state_against_resolved(
    candidate: Path, resolved_trusted: set[Path], *, is_git_repo: bool
) -> TrustState:
    """Trust state for an already-``resolve()``-d path against pre-resolved trusted paths.

    The trusted set is resolved once by the caller so a discovery scan does not
    re-``resolve()`` the whole set per project (``O(N×M)`` syscalls otherwise).

    A **git repository** is trusted only by its OWN ``hasTrustDialogAccepted`` key:
    Claude Code 2.1.232 stopped honoring a parent grant for nested git repos, so an
    ancestor grant is no longer trust for one (mirrors the CLI, confirmed against a
    live trust prompt 2026-08-20). A non-repo directory still inherits from a trusted
    ancestor. Counting an ancestor grant as trust for a git repo would fail **open** —
    a green badge over a directory the CLI rejects at spawn with "Workspace not
    trusted" (#1224). ``is_git_repo`` is keyword-only and required so every caller
    states it explicitly rather than defaulting into the wrong rule.
    """
    if is_git_repo:
        return TrustState.TRUSTED if candidate in resolved_trusted else TrustState.UNTRUSTED
    for ancestor in (candidate, *candidate.parents):
        if ancestor in resolved_trusted:
            return TrustState.TRUSTED
    return TrustState.UNTRUSTED


def trust_state_for(path: Path, trusted: set[Path]) -> TrustState:
    """Trust state for ``path``: a git repo needs its own key, a non-repo inherits.

    A git repository is trusted only by its own accepted trust dialog (Claude Code
    2.1.232+); a non-repo directory inherits from any trusted ancestor. See
    :func:`_trust_state_against_resolved`.

    The trusted paths resolve through the bounded prober, so a hung mount among them
    reads as not trusted instead of blocking (TASK-586).
    """
    return _trust_state_against_resolved(
        path.resolve(),
        _resolve_trusted(trusted),
        is_git_repo=(path / ".git").exists(),
    )


def _list_root(projects_root: Path) -> list[Path]:
    """Return the entries of ``projects_root`` (a probe for :class:`_BoundedProber`)."""
    return list(projects_root.iterdir())


def _probe_entry(entry: Path) -> tuple[bool, bool, bool, Path] | None:
    """Stat one ``projects_root`` entry; ``None`` when it is not a directory.

    Returns ``(is_git_repo, has_claude_md, has_claude_dir, resolved_path)``. Every stat
    of an entry happens here, so the prober bounds all of them with one wait.
    """
    if not entry.is_dir():
        return None
    return (
        (entry / ".git").exists(),
        (entry / "CLAUDE.md").is_file(),
        (entry / ".claude").is_dir(),
        entry.resolve(),
    )


def _scan(projects_root: Path, claude_json: Path) -> tuple[list[Project], list[Path]]:
    """Scan ``projects_root``; return the projects and the entries that did not answer.

    Each filesystem probe runs through the bounded prober (TASK-586). The root and its
    entries are probed before the trusted paths, so a trusted path under a hung entry
    or a hung root is skipped without a wait of its own.
    """
    listing = _PROBER.map(_list_root, [projects_root])
    if projects_root not in listing:
        raise TimeoutError(f"projects_root {projects_root} did not answer (a hung mount?)")
    # Check the name before any stat: a skipped name costs no probe.
    candidates = [
        entry
        for entry in sorted(listing[projects_root], key=lambda p: p.name.lower())
        if not entry.name.startswith(".") and is_valid_project_name(entry.name)
    ]
    probed = _PROBER.map(_probe_entry, candidates)
    # Read and resolve the trusted set once for the whole scan, not once per project. A
    # claude_json that does not answer trusts nothing (the deny direction).
    trusted = _PROBER.map(_load_trusted_paths, [claude_json]).get(claude_json, set())
    resolved_trusted = _resolve_trusted(trusted)
    projects: list[Project] = []
    for entry in candidates:
        probe = probed.get(entry)
        if probe is None:  # not a directory, or a hung entry the prober left out
            continue
        is_git_repo, has_claude_md, has_claude_dir, resolved = probe
        projects.append(
            Project(
                name=entry.name,
                path=entry,
                is_git_repo=is_git_repo,
                has_claude_md=has_claude_md,
                has_claude_dir=has_claude_dir,
                trust_state=_trust_state_against_resolved(
                    resolved, resolved_trusted, is_git_repo=is_git_repo
                ),
            )
        )
    return projects, [entry for entry in candidates if entry not in probed]


def discover_projects(projects_root: Path, claude_json: Path = CLAUDE_JSON) -> list[Project]:
    """Scan one level under projects_root; one Project per safe-named directory.

    An entry that does not answer in time is left out of the result (TASK-586). A
    ``projects_root`` that does not answer raises :class:`TimeoutError`, an ``OSError``
    like a missing root. A caller that must see every project uses
    :func:`discover_projects_complete` instead.
    """
    return _scan(projects_root, claude_json)[0]


def discover_projects_complete(
    projects_root: Path, claude_json: Path = CLAUDE_JSON
) -> list[Project]:
    """Like :func:`discover_projects`, but raise when any entry did not answer.

    For a caller that treats the result as the complete set, such as the ghost reaper's
    live set: a project left out there would read as "no live bridge" (fail open).
    Raises :class:`TimeoutError` (an ``OSError``) that names the entries.
    """
    projects, unanswered = _scan(projects_root, claude_json)
    if unanswered:
        names = ", ".join(entry.name for entry in unanswered)
        raise TimeoutError(f"projects under {projects_root} did not answer: {names}")
    return projects


def unanswered_entries(projects_root: Path) -> list[Path]:
    """Return the entries of ``projects_root`` that discovery skips as hung (no I/O).

    A gate that must see every project name, such as the fork-ownership collision
    check, adds these to the discovered projects so that a hung entry cannot let it
    pass (fail closed).
    """
    stuck = [path for path in _PROBER.stuck_paths() if path.parent == projects_root]
    # A slow entry that answered after the bound is no longer stuck, but the cached scan
    # still leaves it out until the next rescan, so it still counts.
    return list(dict.fromkeys([*stuck, *_DISCOVERY_CACHE.unanswered(projects_root)]))


def _path_mtime(path: Path) -> float:
    """Best-effort mtime for cache invalidation; missing/unreadable → ``-1.0``.

    A vanished or unreadable path is treated as a distinct ``-1.0`` "stamp" so the
    cache invalidates when it (re)appears rather than serving a stale scan.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


class _DiscoveryCache:
    """Process-wide TTL + mtime cache for :func:`discover_projects`.

    Invalidates a cached project list when the TTL lapses **or** when either the
    ``projects_root`` directory mtime (project added/removed) or the
    ``claude_json`` mtime (trust change) moves. The short TTL backstops in-project
    changes a directory mtime can miss (e.g. a ``.git`` dir appearing). Thread-safe:
    discovery is run from ``asyncio.to_thread`` worker threads.
    """

    def __init__(self, ttl_seconds: float = DISCOVERY_CACHE_TTL_SECONDS) -> None:
        """Create an empty cache with the given freshness window (seconds)."""
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        # key -> (expires_at, root_mtime, claude_json_mtime, projects)
        self._entries: dict[tuple[str, str], tuple[float, float, float, list[Project]]] = {}
        # key -> the entries the latest scan left out as hung (TASK-586)
        self._unanswered: dict[tuple[str, str], list[Path]] = {}

    def unanswered(self, projects_root: Path) -> list[Path]:
        """Return the entries the latest cached scans of ``projects_root`` left out."""
        with self._lock:
            return [
                path
                for (root, _), paths in self._unanswered.items()
                if root == str(projects_root)
                for path in paths
            ]

    def get(self, projects_root: Path, claude_json: Path) -> list[Project]:
        """Return cached projects when fresh, else rescan, cache, and return.

        Hands back a fresh list of shallow ``Project`` copies on every call, so a
        caller that mutates a returned project (e.g. the app layer stamping
        ``allow_bypass_permissions``) never writes into the cached objects — the
        cache stays a pure snapshot of the filesystem scan.
        """
        key = (str(projects_root), str(claude_json))
        # Both stats run through the bounded prober in one lane. A hung projects_root
        # reads as -1.0 here, and the scan below then raises without a second wait.
        stamps = _PROBER.map(_path_mtime, [projects_root, claude_json])
        root_mtime = stamps.get(projects_root, -1.0)
        json_mtime = stamps.get(claude_json, -1.0)
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if (
                entry is not None
                and now < entry[0]
                and entry[1] == root_mtime
                and entry[2] == json_mtime
            ):
                return [p.model_copy() for p in entry[3]]
        # Scan outside the lock — the fs work must not serialize concurrent callers
        # for *different* roots, and a duplicate scan on a race is harmless.
        projects, unanswered = _scan(projects_root, claude_json)
        with self._lock:
            self._entries[key] = (now + self._ttl, root_mtime, json_mtime, projects)
            self._unanswered[key] = unanswered
        return [p.model_copy() for p in projects]

    def clear(self) -> None:
        """Drop all cached entries (used by tests and after a mutating trust write)."""
        with self._lock:
            self._entries.clear()
            self._unanswered.clear()


_DISCOVERY_CACHE = _DiscoveryCache()


def discover_projects_cached(
    projects_root: Path, claude_json: Path = CLAUDE_JSON
) -> list[Project]:
    """Return :func:`discover_projects` through a short TTL + mtime-invalidated cache.

    Use on hot read paths (the ``/api/projects`` poll, the runner's ``_discovered``
    helper, first-paint preflight) where a sub-TTL-stale project list is acceptable.
    Callers that must see a mutation immediately should call :func:`discover_projects`
    directly or :func:`invalidate_discovery_cache` first.
    """
    return _DISCOVERY_CACHE.get(projects_root, claude_json)


def invalidate_discovery_cache() -> None:
    """Drop the discovery cache so the next read rescans (after a trust write etc.)."""
    _DISCOVERY_CACHE.clear()
