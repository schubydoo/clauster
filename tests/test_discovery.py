from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest

import clauster.discovery as disc
from clauster.discovery import (
    _DiscoveryCache,
    discover_projects,
    discover_projects_cached,
    invalidate_discovery_cache,
    is_valid_project_name,
    trust_state_for,
)
from clauster.models import TrustState


def test_is_valid_project_name():
    assert is_valid_project_name("dockerize2")
    assert is_valid_project_name("my-project_1")
    assert not is_valid_project_name("bad name!")
    assert not is_valid_project_name("../escape")
    assert not is_valid_project_name("")
    assert not is_valid_project_name("x" * 65)
    # Windows reserved device names (#914): pass the char regex but can't be dirs on Windows.
    assert not is_valid_project_name("CON")
    assert not is_valid_project_name("nul")  # case-insensitive
    assert not is_valid_project_name("COM1")
    assert not is_valid_project_name("LPT9")
    assert is_valid_project_name("console")  # a reserved name as a substring is fine


def test_discovers_directories_and_badges(projects_root, tmp_path):
    # No trust file -> everything untrusted
    projects = discover_projects(projects_root, claude_json=tmp_path / "nope.json")
    names = [p.name for p in projects]
    assert names == ["alpha", "beta", "gamma"]  # sorted, dotdir + bad-name skipped

    by_name = {p.name: p for p in projects}
    assert by_name["alpha"].is_git_repo is True
    assert by_name["alpha"].has_claude_md is False
    assert by_name["beta"].has_claude_md is True
    assert by_name["gamma"].is_git_repo is False


def test_trust_inherits_down_tree(tmp_path):
    claude_json = tmp_path / ".claude.json"
    root = tmp_path / "projects"
    child = root / "svc"
    child.mkdir(parents=True)
    claude_json.write_text(json.dumps({"projects": {str(root): {"hasTrustDialogAccepted": True}}}))
    trusted = {root}
    assert trust_state_for(child, trusted) is TrustState.TRUSTED


def test_untrusted_when_no_ancestor(tmp_path):
    target = tmp_path / "projects" / "svc"
    target.mkdir(parents=True)
    assert trust_state_for(target, set()) is TrustState.UNTRUSTED


def test_git_repo_does_not_inherit_ancestor_trust(tmp_path):
    # A git repo (has .git) is NOT trusted by an ancestor grant — it needs its own key
    # (Claude Code 2.1.232+, #1224). Contrast test_trust_inherits_down_tree, whose child
    # is a plain dir and DOES inherit.
    root = tmp_path / "projects"
    repo = root / "repo"
    (repo / ".git").mkdir(parents=True)
    assert trust_state_for(repo, {root}) is TrustState.UNTRUSTED  # ancestor grant ignored
    assert trust_state_for(repo, {repo}) is TrustState.TRUSTED  # own key trusts


def test_discover_git_repo_needs_own_trust_key(projects_root, tmp_path):
    # Claude Code 2.1.232+ (#1224): a git repo is trusted only by its OWN key; a
    # non-repo dir still inherits from a trusted ancestor. Trusting only the
    # projects_root therefore trusts the non-git projects (beta, gamma) but NOT the
    # git repo (alpha) — matching what the CLI honors at spawn, so the badge can't
    # fail open (green over a dir the CLI rejects).
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text(
        json.dumps({"projects": {str(projects_root): {"hasTrustDialogAccepted": True}}})
    )
    by_name = {p.name: p for p in discover_projects(projects_root, claude_json=claude_json)}
    assert by_name["alpha"].trust_state is TrustState.UNTRUSTED  # git repo, no own key
    assert by_name["beta"].trust_state is TrustState.TRUSTED  # non-repo inherits
    assert by_name["gamma"].trust_state is TrustState.TRUSTED  # non-repo inherits


def test_discover_git_repo_trusted_by_own_key(projects_root, tmp_path):
    # Granting the git repo its OWN key trusts it — exactly what the CLI now requires (#1224).
    claude_json = tmp_path / ".claude.json"
    alpha = projects_root / "alpha"
    claude_json.write_text(
        json.dumps({"projects": {str(alpha): {"hasTrustDialogAccepted": True}}})
    )
    by_name = {p.name: p for p in discover_projects(projects_root, claude_json=claude_json)}
    assert by_name["alpha"].trust_state is TrustState.TRUSTED


def test_load_trusted_paths_non_utf8_returns_empty(tmp_path):
    # A non-UTF-8 claude.json raises UnicodeDecodeError (a ValueError) on read;
    # it must degrade to "nothing trusted" like any other malformed file.
    from clauster.discovery import _load_trusted_paths

    claude_json = tmp_path / ".claude.json"
    claude_json.write_bytes(b"\xff\xfe\x00not utf-8")
    assert _load_trusted_paths(claude_json) == set()


def test_load_trusted_paths_non_dict_json_returns_empty(tmp_path):
    # A valid-JSON-but-non-dict top level (`[]`, `"x"`, `5`) has no `.get`, and a
    # deeply-nested doc raises RecursionError before json returns a value on every
    # supported interpreter (the message changed from "maximum recursion depth exceeded"
    # on <=3.13 to "Stack overflow" on 3.14+, but not the type); both must degrade to
    # "nothing trusted" like any other malformed claude.json (the #122 never-raise
    # contract) instead of raising AttributeError/RecursionError.
    from clauster.discovery import _load_trusted_paths

    claude_json = tmp_path / ".claude.json"
    for content in ("[]", '"x"', "5", "[" * 100_000):
        claude_json.write_text(content, encoding="utf-8")
        assert _load_trusted_paths(claude_json) == set()


def test_load_trusted_paths_oversized_int_returns_empty(tmp_path):
    # A >4300-digit int literal raises a bare ValueError, which is not a JSONDecodeError,
    # so it escaped the never-raise contract. It degrades to "nothing trusted" too: the
    # deny direction, never a widened trust set.
    from clauster.discovery import _load_trusted_paths

    claude_json = tmp_path / ".claude.json"
    trusted = '{"projects": {"/p": {"hasTrustDialogAccepted": true}}, "n": '
    claude_json.write_text(trusted + "1" * 5000 + "}", encoding="utf-8")
    assert _load_trusted_paths(claude_json) == set()


# ----- discovery cache (TTL + mtime invalidation) -----------------------


def test_cache_hit_skips_rescan(projects_root, tmp_path, monkeypatch):
    # Within the TTL with an unchanged root + claude.json, a second call is served from
    # the cache and does NOT re-run the underlying filesystem scan — the point of the cache.
    import clauster.discovery as disc

    calls = {"n": 0}
    real_scan = disc._scan

    def _counting_scan(*a, **k):
        calls["n"] += 1
        return real_scan(*a, **k)

    monkeypatch.setattr(disc, "_scan", _counting_scan)
    cache = _DiscoveryCache(ttl_seconds=60.0)
    claude_json = tmp_path / ".claude.json"
    first = cache.get(projects_root, claude_json)
    second = cache.get(projects_root, claude_json)
    assert calls["n"] == 1  # second call hit the cache — no rescan
    assert [p.name for p in second] == [p.name for p in first]


def test_cache_returns_copies_so_caller_mutation_never_reaches_cache(projects_root, tmp_path):
    # The cache must hand back COPIES: an app-layer mutation on a returned Project
    # (e.g. stamping allow_bypass_permissions) must not leak into the cached snapshot,
    # so a later reader still sees the pure-filesystem model default.
    cache = _DiscoveryCache(ttl_seconds=60.0)
    claude_json = tmp_path / ".claude.json"
    first = cache.get(projects_root, claude_json)
    assert first[0].allow_bypass_permissions is False  # model default
    first[0].allow_bypass_permissions = True  # caller mutates its own copy
    second = cache.get(projects_root, claude_json)  # same cache entry (TTL fresh)
    assert second[0] is not first[0]  # a fresh copy, not the mutated object
    assert second[0].allow_bypass_permissions is False  # cache stayed pristine


def test_cache_ttl_expiry_rescans(projects_root, tmp_path):
    # Once the TTL lapses, the next call rescans and returns a fresh, equal list.
    cache = _DiscoveryCache(ttl_seconds=0.0)  # everything is immediately stale
    claude_json = tmp_path / ".claude.json"
    first = cache.get(projects_root, claude_json)
    second = cache.get(projects_root, claude_json)
    assert second is not first  # TTL=0 forces a rescan every call
    assert [p.name for p in second] == [p.name for p in first]


def test_cache_invalidates_on_new_project_dir(projects_root, tmp_path):
    # Adding a project changes projects_root's mtime -> the cache must rescan and
    # surface the new directory rather than serving the stale list.
    cache = _DiscoveryCache(ttl_seconds=60.0)
    claude_json = tmp_path / ".claude.json"
    before = {p.name for p in cache.get(projects_root, claude_json)}
    assert "delta" not in before
    (projects_root / "delta").mkdir()
    # Force a distinct directory mtime even on a coarse-resolution filesystem.
    future = os.stat(projects_root).st_mtime + 10
    os.utime(projects_root, (future, future))
    after = {p.name for p in cache.get(projects_root, claude_json)}
    assert "delta" in after


def test_cache_invalidates_on_claude_json_trust_change(projects_root, tmp_path):
    # A trust write touches ~/.claude.json -> its mtime moves -> the cache rescans and
    # reflects the new trust state (a bridge/trust state must not be served stale).
    cache = _DiscoveryCache(ttl_seconds=60.0)
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text("{}")
    before = cache.get(projects_root, claude_json)
    assert all(p.trust_state is TrustState.UNTRUSTED for p in before)
    # Grant each discovered project its OWN key so the flip holds under the per-repo
    # rule (#1224) — a git repo would not be trusted by a projects_root grant alone.
    claude_json.write_text(
        json.dumps({"projects": {str(p.path): {"hasTrustDialogAccepted": True} for p in before}})
    )
    future = os.stat(claude_json).st_mtime + 10
    os.utime(claude_json, (future, future))
    after = cache.get(projects_root, claude_json)
    assert all(p.trust_state is TrustState.TRUSTED for p in after)


def test_module_cache_invalidate_forces_rescan(projects_root, tmp_path, monkeypatch):
    # The module-level helper + explicit invalidation: a repeat call hits the cache
    # (no rescan), and invalidate_discovery_cache() drops it so the next call rescans.
    import clauster.discovery as disc

    calls = {"n": 0}
    real_scan = disc._scan

    def _counting_scan(*a, **k):
        calls["n"] += 1
        return real_scan(*a, **k)

    monkeypatch.setattr(disc, "_scan", _counting_scan)
    claude_json = tmp_path / ".claude.json"
    invalidate_discovery_cache()
    discover_projects_cached(projects_root, claude_json)
    discover_projects_cached(projects_root, claude_json)
    assert calls["n"] == 1  # second call served from cache
    invalidate_discovery_cache()
    discover_projects_cached(projects_root, claude_json)
    assert calls["n"] == 2  # invalidation forced a fresh scan


def test_load_trusted_paths_skips_non_dict_and_untrusted_entries(tmp_path):
    # discovery.py 58->57: per-entry hardening — a non-dict projects value and a dict
    # whose hasTrustDialogAccepted isn't exactly True are both skipped; only the
    # explicit True entry lands in the trusted set (trust must never be inferred).
    from pathlib import Path

    from clauster.discovery import _load_trusted_paths

    claude_json = tmp_path / ".claude.json"
    claude_json.write_text(
        json.dumps(
            {
                "projects": {
                    "/p/str-entry": "not-a-dict",
                    "/p/declined": {"hasTrustDialogAccepted": False},
                    "/p/absent-flag": {},
                    "/p/trusted": {"hasTrustDialogAccepted": True},
                }
            }
        )
    )
    assert _load_trusted_paths(claude_json) == {Path("/p/trusted")}


# ----- TASK-586: a hung mount under projects_root must not freeze the server ----------
#
# These tests hold a real stat: they patch a pathlib method so that one path blocks on
# an Event, the way a FUSE or network mount that never answers blocks the syscall. The
# patch goes on the concrete class of the path (PosixPath or WindowsPath), so it works on
# every OS and Python version, and every other path still runs the real method.

# The probe bound for these tests (production uses 1.0 s). It is large, so that a healthy
# probe on a loaded CI runner never reaches it and drops a project by mistake.
_HOLD_TIMEOUT = 2.0
_PROBE_THREAD = "clauster-discovery-probe"


def _hold(monkeypatch, path_cls, method: str, held):
    """Make ``path_cls.<method>`` block on an Event for ``held`` paths; count the calls."""
    release = threading.Event()
    calls = {"n": 0}
    real = getattr(path_cls, method)

    def _held(self, *args, **kwargs):
        if self in held:
            calls["n"] += 1
            release.wait(timeout=60)  # a test that forgets to release cannot hang CI
        return real(self, *args, **kwargs)

    monkeypatch.setattr(path_cls, method, _held)
    return release, calls


def _fresh_prober(monkeypatch):
    """Give the test its own prober, so no stuck record leaks between tests."""
    prober = disc._BoundedProber(_HOLD_TIMEOUT)
    monkeypatch.setattr(disc, "_PROBER", prober)
    return prober


def _alive_probe_threads(expected: int) -> int:
    """Return the live probe-lane count once it settles at ``expected`` (or the deadline)."""
    deadline = time.monotonic() + 5
    while True:
        alive = sum(1 for t in threading.enumerate() if t.name == _PROBE_THREAD)
        if alive <= expected or time.monotonic() > deadline:
            return alive
        time.sleep(0.01)


def test_hung_entry_is_skipped_bounded_and_holds_one_thread(projects_root, tmp_path, monkeypatch):
    prober = _fresh_prober(monkeypatch)
    hung = projects_root / "hung"
    hung.mkdir()
    baseline = _alive_probe_threads(0)
    release, calls = _hold(monkeypatch, type(hung), "is_dir", {hung})
    try:
        started = time.monotonic()
        projects = discover_projects(projects_root, claude_json=tmp_path / "nope.json")
        # The held stat would never return: the scan comes back after about one bound,
        # with the other projects and without the hung entry.
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert [p.name for p in projects] == ["alpha", "beta", "gamma"]
        assert calls["n"] == 1
        assert disc.unanswered_entries(projects_root) == [hung]

        # Every later scan skips the hung entry at once and starts no thread on it: many
        # polls still leave exactly one thread held, never one per poll.
        for _ in range(20):
            started = time.monotonic()
            again = discover_projects(projects_root, claude_json=tmp_path / "nope.json")
            assert time.monotonic() - started < _HOLD_TIMEOUT
            assert [p.name for p in again] == ["alpha", "beta", "gamma"]
        assert calls["n"] == 1
        assert _alive_probe_threads(baseline + 1) == baseline + 1
    finally:
        release.set()

    # Once the stat answers, the held lane exits and the next scan finds the entry again.
    for lane in prober._stuck[hung]:
        lane.join(timeout=5)
    recovered = discover_projects(projects_root, claude_json=tmp_path / "nope.json")
    assert [p.name for p in recovered] == ["alpha", "beta", "gamma", "hung"]
    assert _alive_probe_threads(baseline) == baseline


def test_hung_trusted_path_reads_untrusted_not_blocked(projects_root, tmp_path, monkeypatch):
    # A trusted path in ~/.claude.json that sits on a hung mount is resolved through the
    # prober too. It drops out of the trusted set, so trust degrades in the deny
    # direction (fail closed) instead of blocking the scan.
    _fresh_prober(monkeypatch)
    # An ancestor grant: gamma is not a git repo, so it inherits trust while it resolves.
    ancestor = projects_root.parent
    claude_json = tmp_path / "trust.json"
    claude_json.write_text(
        json.dumps({"projects": {str(ancestor): {"hasTrustDialogAccepted": True}}})
    )
    before = {p.name: p.trust_state for p in discover_projects(projects_root, claude_json)}
    assert before["gamma"] is TrustState.TRUSTED

    release, calls = _hold(monkeypatch, type(ancestor), "resolve", {ancestor})
    try:
        started = time.monotonic()
        projects = discover_projects(projects_root, claude_json)
        assert time.monotonic() - started < 5
        assert calls["n"] == 1
        assert {p.name: p.trust_state for p in projects}["gamma"] is TrustState.UNTRUSTED
        # trust_state_for (the spawn-time trust check) takes the same bounded path.
        started = time.monotonic()
        assert trust_state_for(projects_root / "gamma", {ancestor}) is TrustState.UNTRUSTED
        assert time.monotonic() - started < _HOLD_TIMEOUT
        assert calls["n"] == 1
    finally:
        release.set()


def test_hung_projects_root_raises_timeout_once_then_at_once(projects_root, tmp_path, monkeypatch):
    # projects_root itself on a hung mount: the cache's mtime stat and the scan's listing
    # share one stuck record, so the scan raises TimeoutError (an OSError, like a missing
    # root) after one bound, without a second wait and without a second held thread.
    _fresh_prober(monkeypatch)
    cache = _DiscoveryCache()
    path_cls = type(projects_root)
    release, stat_calls = _hold(monkeypatch, path_cls, "stat", {projects_root})
    _, list_calls = _hold(monkeypatch, path_cls, "iterdir", {projects_root})
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="did not answer"):
            cache.get(projects_root, tmp_path / "nope.json")
        assert time.monotonic() - started < 5
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            cache.get(projects_root, tmp_path / "nope.json")
        assert time.monotonic() - started < _HOLD_TIMEOUT
        assert stat_calls["n"] == 1
        assert list_calls["n"] == 0
    finally:
        release.set()


def test_probe_error_still_propagates(projects_root, tmp_path, monkeypatch):
    # A probe that raises (not a hang) surfaces to the caller, as the inline stat did.
    _fresh_prober(monkeypatch)
    real = type(projects_root).is_dir

    def _eio(self):
        if self.name == "beta":
            raise OSError(5, "Input/output error")
        return real(self)

    monkeypatch.setattr(type(projects_root), "is_dir", _eio)
    with pytest.raises(OSError, match="Input/output error"):
        discover_projects(projects_root, claude_json=tmp_path / "nope.json")


def test_hung_entry_blocks_the_event_loop_at_most_once(projects_root, tmp_path, monkeypatch):
    # The runner's _discovered() calls discovery from the event loop (the poll loop, the
    # spawn and trust paths). With a held stat, a heartbeat task on the loop (what keeps
    # /healthz answering) misses at most one bound on the first poll, and nothing after.
    _fresh_prober(monkeypatch)
    hung = projects_root / "hung"
    hung.mkdir()
    release, _ = _hold(monkeypatch, type(hung), "is_dir", {hung})
    cache = _DiscoveryCache(ttl_seconds=0.0)  # every poll rescans, as after the TTL

    async def _run() -> list[float]:
        ticks: list[float] = []
        for _ in range(5):  # five poll ticks, each a synchronous scan on the loop
            await asyncio.sleep(0.05)
            started = time.monotonic()
            names = [p.name for p in cache.get(projects_root, tmp_path / "nope.json")]
            ticks.append(time.monotonic() - started)
            assert names == ["alpha", "beta", "gamma"]
        return ticks

    try:
        ticks = asyncio.run(_run())
    finally:
        release.set()
    # Each tick is a synchronous scan on the loop, so its duration is how long the loop
    # is held: about one bound on the first tick, and the later ticks skip the hung
    # entry at once.
    assert ticks[0] < 2 * _HOLD_TIMEOUT
    assert all(tick < _HOLD_TIMEOUT / 2 for tick in ticks[1:])


def test_a_late_answer_never_marks_the_next_path_stuck(tmp_path, monkeypatch):
    # Path A answers just after the bound, and the lane starts on the healthy path B
    # before the caller gives up. B must be probed again, never recorded as stuck.
    import queue
    from types import SimpleNamespace

    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    b_started = threading.Event()  # the old lane is inside probe(B)
    b_release = threading.Event()  # lets the old lane's probe(B) return
    b_calls: list[int] = []

    class _LateFirstQueue(queue.SimpleQueue):
        timed_out = False

        def get(self, block=True, timeout=None):
            if timeout is not None and not _LateFirstQueue.timed_out:
                # The wait for A times out only once A answered and the lane is in B.
                _LateFirstQueue.timed_out = True
                assert b_started.wait(5)
                raise queue.Empty
            return super().get(block, timeout)

    def _probe(path: Path) -> str:
        if path == b:
            b_calls.append(1)
            if len(b_calls) == 1:
                b_started.set()
                assert b_release.wait(5)  # still busy when the caller gives up
            else:
                b_release.set()
        return path.name

    monkeypatch.setattr(
        disc, "queue", SimpleNamespace(SimpleQueue=_LateFirstQueue, Empty=queue.Empty)
    )
    prober = disc._BoundedProber(_HOLD_TIMEOUT)
    try:
        assert prober.map(_probe, [a, b, c]) == {a: "a", b: "b", c: "c"}
        assert prober.stuck_paths() == []
        assert len(b_calls) == 2  # the new lane probed B again
    finally:
        b_release.set()


def test_trusted_paths_under_a_hung_entry_cost_no_wait(projects_root, tmp_path, monkeypatch):
    # Many trusted paths under one hung mount point: the entry is probed first, and the
    # trusted paths under it are skipped by a path check alone. One wait, one thread.
    prober = _fresh_prober(monkeypatch)
    hung = projects_root / "hung"
    hung.mkdir()
    under = [hung / f"sub{i}" for i in range(10)]
    claude_json = tmp_path / "trust.json"
    claude_json.write_text(
        json.dumps({"projects": {str(p): {"hasTrustDialogAccepted": True} for p in under}})
    )
    baseline = _alive_probe_threads(0)
    release, dir_calls = _hold(monkeypatch, type(hung), "is_dir", {hung})
    _, resolve_calls = _hold(monkeypatch, type(hung), "resolve", set(under))
    try:
        started = time.monotonic()
        projects = discover_projects(projects_root, claude_json)
        assert time.monotonic() - started < 2 * _HOLD_TIMEOUT
        assert [p.name for p in projects] == ["alpha", "beta", "gamma"]
        assert dir_calls["n"] == 1
        assert resolve_calls["n"] == 0
        assert list(prober._stuck) == [hung]
        assert _alive_probe_threads(baseline + 1) == baseline + 1
    finally:
        release.set()


def test_concurrent_scans_of_a_hung_entry_then_none(projects_root, tmp_path, monkeypatch):
    # The loop thread and a to_thread worker can scan at the same moment. Each may leave
    # one thread on a newly hung entry; the record keeps both, and later scans add none.
    prober = _fresh_prober(monkeypatch)
    hung = projects_root / "hung"
    hung.mkdir()
    release, calls = _hold(monkeypatch, type(hung), "is_dir", {hung})
    start = threading.Barrier(2)
    names: list[list[str]] = []

    def _scan() -> None:
        start.wait()
        found = discover_projects(projects_root, claude_json=tmp_path / "nope.json")
        names.append([p.name for p in found])

    try:
        scanners = [threading.Thread(target=_scan) for _ in range(2)]
        for scanner in scanners:
            scanner.start()
        for scanner in scanners:
            scanner.join(timeout=4 * _HOLD_TIMEOUT)
        assert names == [["alpha", "beta", "gamma"]] * 2
        first = calls["n"]
        assert 1 <= first <= 2
        assert len(prober._stuck[hung]) == first
        for _ in range(5):
            discover_projects(projects_root, claude_json=tmp_path / "nope.json")
        assert calls["n"] == first
    finally:
        release.set()


def test_complete_scan_raises_on_a_hung_entry(projects_root, tmp_path, monkeypatch):
    # The ghost reaper treats the scan as the complete live set, so a hung entry must
    # raise there (the reaper then refuses), never drop out (fail open).
    prober = _fresh_prober(monkeypatch)
    hung = projects_root / "hung"
    hung.mkdir()
    release, _ = _hold(monkeypatch, type(hung), "is_dir", {hung})
    try:
        with pytest.raises(TimeoutError, match="did not answer: hung"):
            disc.discover_projects_complete(projects_root, claude_json=tmp_path / "nope.json")
    finally:
        release.set()
    for lane in prober._stuck[hung]:
        lane.join(timeout=5)
    names = disc.discover_projects_complete(projects_root, claude_json=tmp_path / "nope.json")
    assert [p.name for p in names] == ["alpha", "beta", "gamma", "hung"]


def test_answer_that_lands_as_the_wait_times_out_still_counts(tmp_path, monkeypatch):
    # The wait for an answer can time out just as the lane posts it. That path answered,
    # so it lands in the result and is not recorded as stuck.
    import queue
    from types import SimpleNamespace

    class _LateQueue(queue.SimpleQueue):
        def get(self, block=True, timeout=None):
            if timeout is None:
                return super().get(block)
            super().put(super().get(timeout=5))  # wait until the answer is there...
            raise queue.Empty  # ...and still report the timeout

    monkeypatch.setattr(disc, "queue", SimpleNamespace(SimpleQueue=_LateQueue, Empty=queue.Empty))
    prober = disc._BoundedProber(_HOLD_TIMEOUT)
    assert prober.map(lambda p: p.name, [tmp_path]) == {tmp_path: tmp_path.name}
    assert prober.stuck_paths() == []


def test_hung_path_in_the_middle_skips_its_subtree_and_probes_the_rest(tmp_path, monkeypatch):
    # One map call over [a, hung, hung/sub, c]: the lane blocks on hung, a new lane
    # probes c, and hung/sub (under the hung path) is never probed.
    prober = _fresh_prober(monkeypatch)
    a, hung, c = tmp_path / "a", tmp_path / "hung", tmp_path / "c"
    sub = hung / "sub"
    release = threading.Event()
    probed: list[Path] = []

    def _probe(path: Path) -> str:
        probed.append(path)
        if path == hung:
            release.wait(timeout=60)
        return path.name

    try:
        assert prober.map(_probe, [a, hung, sub, c, a]) == {a: "a", c: "c"}
        assert probed == [a, hung, c]  # the duplicate a is probed once
        assert prober.stuck_paths() == [hung]
    finally:
        release.set()


def test_lane_that_exits_before_its_next_probe_is_not_recorded(tmp_path, monkeypatch):
    # The wait can time out while the lane finishes path A; the lane then sees the
    # abandon flag before it probes B and exits. B never hung, so it is probed again
    # on a new lane and not recorded as stuck.
    import queue
    from types import SimpleNamespace

    a, b = tmp_path / "a", tmp_path / "b"
    gate = threading.Event()
    before = {t for t in threading.enumerate() if t.name == _PROBE_THREAD}

    class _TimeoutFirstQueue(queue.SimpleQueue):
        timed_out = False

        def get(self, block=True, timeout=None):
            if timeout is not None and not _TimeoutFirstQueue.timed_out:
                _TimeoutFirstQueue.timed_out = True
                raise queue.Empty
            return super().get(block, timeout)

    class _AbandonEvent(threading.Event):
        def set(self):
            super().set()
            gate.set()  # let the lane finish A, then wait until it has exited
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and any(
                t.name == _PROBE_THREAD and t not in before for t in threading.enumerate()
            ):
                time.sleep(0.01)

    def _probe(path: Path) -> str:
        if path == a:
            gate.wait(timeout=5)
        return path.name

    fake_threading = SimpleNamespace(
        Lock=threading.Lock, Thread=threading.Thread, Event=_AbandonEvent
    )
    monkeypatch.setattr(disc, "threading", fake_threading)
    monkeypatch.setattr(
        disc, "queue", SimpleNamespace(SimpleQueue=_TimeoutFirstQueue, Empty=queue.Empty)
    )
    prober = disc._BoundedProber(_HOLD_TIMEOUT)
    assert prober.map(_probe, [a, b]) == {a: "a", b: "b"}
    assert prober.stuck_paths() == []


def test_slow_entry_still_counts_as_unanswered_while_cached(projects_root, tmp_path, monkeypatch):
    # An entry that answers after the bound is no longer stuck, but the cached scan still
    # leaves it out. The fork-ownership gate must keep counting it until the next rescan.
    prober = _fresh_prober(monkeypatch)
    monkeypatch.setattr(disc, "_DISCOVERY_CACHE", _DiscoveryCache(ttl_seconds=60.0))
    hung = projects_root / "hung"
    hung.mkdir()
    release, _ = _hold(monkeypatch, type(hung), "is_dir", {hung})
    try:
        names = [p.name for p in discover_projects_cached(projects_root, tmp_path / "x.json")]
        assert names == ["alpha", "beta", "gamma"]
    finally:
        release.set()
    for lane in prober._stuck[hung]:
        lane.join(timeout=5)
    assert prober.stuck_paths() == []
    assert disc.unanswered_entries(projects_root) == [hung]
    invalidate_discovery_cache()
    assert disc.unanswered_entries(projects_root) == []


def test_reaper_live_set_raises_on_a_hung_entry(projects_root, monkeypatch):
    # The ghost reaper's live set must be complete: a hung project folder raises, and
    # both reaper callers turn the raise into a refusal. It never reads as "not live".
    from clauster import environments

    _fresh_prober(monkeypatch)
    monkeypatch.setattr("clauster.inspector.list_working_sessions", lambda binary: [])
    hung = projects_root / "hung"
    hung.mkdir()
    release, _ = _hold(monkeypatch, type(hung), "is_dir", {hung})
    try:
        with pytest.raises(TimeoutError, match="did not answer: hung"):
            environments.live_bridge_directories("claude", projects_root)
    finally:
        release.set()
