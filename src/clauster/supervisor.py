"""Read, dispatch, and stop the agent-view supervisor's background sessions (bg-agents panel).

Claude Code's agent view (2.1.139+, research preview) hosts ``claude --bg``
background sessions under a per-user supervisor daemon. Its on-disk surface is
listed on the agent-view docs page — an acknowledged interface, not
reverse-engineering:

* ``~/.claude/jobs/<id>/state.json`` — per-session state (what agent view renders)
* ``~/.claude/daemon/roster.json``   — live workers (pid + procStart), kept by the
  supervisor for its own reconnect-after-restart

This module lists jobs for the dashboard (:func:`list_background_jobs`),
dispatches new ``claude --bg`` jobs (:func:`dispatch_background_job`), and stops
running ones (:func:`stop_background_job`). Conventions applied on the way in:

* **Tolerant per job, never silent** — one malformed ``state.json`` skips that
  job with a warning instead of failing the listing (or being swallowed).
* **Redact before display** — free-text fields (detail/result/intent/name/needs)
  pass the same redaction as bridge logs; the supervisor writes them verbatim.
  Structured identifiers (``sessionId``/``bridgeSessionId``) pass through like
  the equivalent fields on ``/api/instances`` — the API is auth-gated and they
  are this job's own resume/cloud handles, not foreign secrets.
* **PID-reuse defense** — a roster worker counts as alive only when the pid's
  start time matches the roster's ``procStart`` (boot-relative jiffies, compared
  exactly where ``/proc`` is readable; ``ps -o lstart=`` text to the second on
  macOS), the same posture as :class:`~clauster.models.BridgePointer` liveness.
  Fail-closed: an unparsable ``procStart`` reads as not-alive rather than
  trusting a bare pid.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from . import redact
from .claude_cli import resolve_binary
from .claude_json import ClaudeJsonUnparseable
from .config import INHERIT_PERMISSION_MODE
from .models import BackgroundJob
from .procutil import (
    child_env,
    is_live_process,
    jiffies_to_epoch,
    lstart_to_epoch,
    proc_create_time,
    proc_is_gone,
    proc_start_ticks,
    start_time_is_drift_prone,
)
from .redact import redact_for_disk
from .trust import trust_directory

JOBS_DIR = Path("~/.claude/jobs").expanduser()
ROSTER_JSON = Path("~/.claude/daemon/roster.json").expanduser()

# Start-time slack for the jiffies→epoch comparison — same bound as
# procutil.is_live_bridge uses for a pointer's independently-derived jiffies.
_PROC_START_TOLERANCE = 2.0

# On Windows the CLI writes ``procStart`` as a FILETIME: 100 ns intervals since 1601-01-01
# (claude 2.1.337, TASK-237). This many of them lie between that day and the Unix epoch.
_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000
# Seconds of slack for that compare. psutil's Windows create time is the same FILETIME,
# fixed for the life of the process, so only float rounding separates the two values.
_FILETIME_TOLERANCE = 0.001

# Cap on the redacted output.result text returned to the API/UI; the full text
# stays in the session transcript (transcript_path) — nothing is lost.
_RESULT_MAX_CHARS = 4000

_log = logging.getLogger("clauster.supervisor")


def _clean(value: object, *, limit: int | None = None) -> str:
    """Coerce a free-text field to a redacted ``str`` (``""`` for non-strings).

    When ``limit`` is given, over-cap text is cut to it and a literal ``…<truncated>``
    marker appended — the only caller-visible signal that the field was shortened.
    """
    if not isinstance(value, str):
        return ""
    text = redact_for_disk(value)
    if limit is not None and len(text) > limit:
        text = text[:limit] + " …<truncated>"
    return text


def _opt_str(value: object) -> str | None:
    """Return ``value`` when it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


def _opt_path(value: object) -> Path | None:
    """Coerce an expected path field to ``Path`` (None for non-strings/empty)."""
    return Path(value) if isinstance(value, str) and value else None


def load_roster_workers(roster_json: Path | None = None) -> dict[str, dict]:
    """Return the roster's ``workers`` map (short id → entry), ``{}`` when absent.

    The roster only exists while the supervisor runs, so a missing file is the
    normal idle state — only an unreadable or malformed file warns. ``None``
    resolves to :data:`ROSTER_JSON` at call time (late-bound so tests can
    monkeypatch the module constant).
    """
    workers = read_roster_workers(roster_json)
    return workers if workers is not None else {}


def read_roster_workers(roster_json: Path | None = None) -> dict[str, dict] | None:
    """Return the roster's ``workers`` map, or None when there is no roster to read.

    None means a missing, unreadable or malformed file, or one without a ``workers`` map.
    An empty map is a different answer: the supervisor wrote the roster and lists no worker.
    The file stays after the transient supervisor exits (seen with claude 2.1.332), and the
    supervisor drops a worker from it when the worker ends. So a job without an entry in a
    roster that was read has no worker, whatever its last ``state`` says (TASK-588).
    """
    if roster_json is None:
        roster_json = ROSTER_JSON
    try:
        raw = roster_json.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError is a ValueError, not an OSError: a non-UTF-8 roster fails here.
        _log.warning("could not read %s: %s", roster_json, exc)
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        # Not just JSONDecodeError: a >4300-digit int literal raises a bare ValueError, and
        # deeply-nested JSON overflows the recursive scanner with RecursionError (not a
        # ValueError). Both used to escape and fail the whole /api/agents listing.
        _log.warning("malformed roster %s: %s", roster_json, exc)
        return None
    workers = data.get("workers") if isinstance(data, dict) else None
    return workers if isinstance(workers, dict) else None


def worker_alive(
    pid: object, proc_start: object, *, tolerance: float = _PROC_START_TOLERANCE
) -> bool:
    """Whether a roster worker's pid is alive AND matches its recorded start time.

    Fail-closed: a recycled pid (start-time mismatch), a dead/zombie pid, or an
    unparsable ``procStart`` all read as not-alive — never trust a bare pid.
    (Unlike ``procutil.is_live_bridge`` there is no cmdline shape to fall back
    on for these workers, so the start-time match is the only trust signal.)

    ``procStart`` is the boot-relative tick count (``/proc/<pid>/stat`` field 22), so it is
    handed to :func:`~clauster.procutil.is_live_process` as ``start_ticks``: where the live
    ticks are readable (Linux) they must match **exactly**, with the epoch demoted to the
    coarse "same boot?" bound. Comparing epochs instead let an NTP correction read a live
    worker as gone, which also made the stop path refuse to signal it (TASK-504, the
    ``#1399`` shape). Elsewhere the epoch keeps the ``tolerance`` bound.

    On macOS the CLI writes ``procStart`` as ``ps -o lstart=`` text in UTC instead
    (:func:`~clauster.procutil.lstart_to_epoch`), which never parsed as ticks, so every
    macOS worker read as not alive and Stop never signalled one (TASK-534). That text is
    compared with the live create time, truncated to the same whole second (see
    :func:`_lstart_matches`), and ``tolerance`` does not apply to it. Where the create time
    drifts with the wall clock (Linux, which the CLI never writes this text on), the text
    is not compared at all and reads as not alive, as it did before.

    On Windows the CLI writes a FILETIME, compared by :func:`_filetime_matches` (TASK-237).
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if isinstance(proc_start, str) and not proc_start.strip().isdigit():
        return not start_time_is_drift_prone() and _lstart_matches(pid, proc_start)
    try:
        jiffies = int(str(proc_start))
    except (TypeError, ValueError):
        return False
    if sys.platform == "win32":
        return _filetime_matches(pid, jiffies)
    if proc_start_ticks(pid) is None and jiffies_to_epoch(jiffies) is None:
        # Neither half is comparable: is_live_process would answer on alive alone.
        return False
    # str(): an int proc_start would read as an epoch in is_live_process, not as ticks.
    return is_live_process(pid, str(jiffies), tolerance=tolerance, start_ticks=jiffies)


def _filetime_matches(pid: int, filetime: int) -> bool:
    """Whether live ``pid`` started at the Windows FILETIME the CLI recorded (TASK-237).

    Read as jiffies, that number named no real start time, so every Windows worker read as
    not alive: Stop never reached the worker, and the dashboard showed "no process" for a
    running one. A dead pid and an unreadable create time fail closed, and a recycled pid
    started at another time, so it fails the compare. The POSIX rule against a bare
    ``create_time`` compare does not apply: Windows has no boot-relative ticks, and the
    kernel stores the creation FILETIME itself, so a clock step does not move it.
    """
    created = proc_create_time(pid)
    if created is None:
        return False
    started = (filetime - _FILETIME_UNIX_EPOCH) / 10_000_000
    return abs(created - started) <= _FILETIME_TOLERANCE


def _lstart_matches(pid: int, proc_start: str) -> bool:
    """Whether live ``pid`` started in the UTC second that ``ps -o lstart=`` text names.

    Both halves are fixed for the life of the process: the kernel sets its start timestamp
    at fork and keeps it across exec, the CLI read the text once from it, and macOS's psutil
    ``create_time`` returns that same timestamp (``tv_sec + tv_usec / 1e6``) on every call. So
    an NTP correction moves neither (unlike Linux, where ``create_time`` is re-derived from a
    moving boot time). ``ps`` prints only ``tv_sec``, so the match is exact on the whole
    second, with no slack: that is the CLI's own precision, as it compares the same text
    with plain string equality. A pid recycled in another second reads as not alive. A pid
    recycled inside the same second cannot be told apart at this precision, by us or by
    the CLI.

    Unparsable text, a dead or zombie pid, and an unreadable create time all fail closed.
    """
    started = lstart_to_epoch(proc_start)
    if started is None:
        return False
    created = proc_create_time(pid)
    if created is None:
        return False
    return math.floor(created) == started


def _job_from_state(job_id: str, data: dict, workers: dict[str, dict] | None) -> BackgroundJob:
    """Map one parsed ``state.json`` object to a :class:`BackgroundJob`.

    ``workers`` is None when there was no roster to read: the job then gets
    ``worker_checked=False``, so its last state is all there is to go on.
    """
    output = data.get("output")
    result = output.get("result") if isinstance(output, dict) else None
    worker = workers.get(job_id) if workers is not None else None
    pid = worker.get("pid") if isinstance(worker, dict) else None
    alive = worker_alive(pid, worker.get("procStart")) if isinstance(worker, dict) else False
    return BackgroundJob(
        id=job_id,
        state=_clean(data.get("state")),
        detail=_clean(data.get("detail")),
        tempo=_clean(data.get("tempo")),
        needs=_clean(data.get("needs")) or None,
        result=_clean(result, limit=_RESULT_MAX_CHARS) or None,
        intent=_clean(data.get("intent")),
        name=_clean(data.get("name")) or None,
        cwd=_opt_path(data.get("cwd")),
        session_id=_opt_str(data.get("sessionId")),
        bridge_session_id=_opt_str(data.get("bridgeSessionId")),
        transcript_path=_opt_path(data.get("linkScanPath")),
        cli_version=_clean(data.get("cliVersion")),
        created_at=_clean(data.get("createdAt")),
        updated_at=_clean(data.get("updatedAt")),
        worker_pid=pid if alive and isinstance(pid, int) else None,
        worker_alive=alive,
        worker_checked=_worker_checked(workers, job_id, pid, alive=alive),
    )


def _worker_checked(
    workers: dict[str, dict] | None, job_id: str, pid: object, *, alive: bool
) -> bool:
    """Whether the roster settles if the job has a worker, so its last state must not count.

    Settled: the roster has no key for the job (the supervisor drops a worker that ended),
    the worker matched, or its pid runs no process. Not settled: no roster, an entry that
    is not an object (``null`` included) or has no usable pid, or a running pid whose
    identity did not match. The last case is a recycled pid, or a ``procStart`` that this
    platform cannot compare (absent, or another form); the two cannot be told apart, so the
    last state keeps counting there, as it did before TASK-588, and no resume starts a
    second worker for the session.
    """
    if workers is None:
        return False
    if job_id not in workers or alive:
        return True
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return proc_is_gone(pid)


def list_background_jobs(
    jobs_dir: Path | None = None, roster_json: Path | None = None
) -> list[BackgroundJob]:
    """List agent-view background sessions from the supervisor's on-disk state.

    Newest-updated first. A missing jobs dir means the feature is unused (agent
    view is a research preview — absence is the common case) and returns ``[]``.
    ``None`` args resolve to the module constants at call time (late-bound so
    tests can monkeypatch :data:`JOBS_DIR` / :data:`ROSTER_JSON`).
    """
    if jobs_dir is None:
        jobs_dir = JOBS_DIR
    try:
        entries = sorted(path for path in jobs_dir.iterdir() if path.is_dir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        _log.warning("could not list %s: %s", jobs_dir, exc)
        return []
    workers = read_roster_workers(roster_json)
    states: list[tuple[str, dict]] = []
    for entry in entries:
        state_file = entry / "state.json"
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # half-created or just-reaped job dir — not an error
        except (OSError, ValueError, RecursionError) as exc:
            # ValueError covers JSONDecodeError, a non-UTF-8 file and the int-digit limit;
            # RecursionError is deeply-nested JSON. One bad job must not hide the others.
            _log.warning("skipping background job %s: unreadable state.json (%s)", entry.name, exc)
            continue
        if not isinstance(data, dict):
            _log.warning("skipping background job %s: state.json is not an object", entry.name)
            continue
        states.append((entry.name, data))
    # Each job's cloud-door `cse_` id opens its remote session. Store the ids of the jobs
    # listed now BEFORE any free text is redacted, so a job's own detail or result text cannot
    # show its id (#1621). Listings run in parallel (one per polling dashboard tab), so this
    # call holds its ids under an owner of its own while it redacts: a parallel listing that
    # read an older directory cannot drop them. The shared owner keeps the ids of the latest
    # listing, so a job that is gone takes its id with it.
    ids = [_opt_str(data.get("bridgeSessionId")) for _, data in states]
    call_owner = f"background-jobs:{uuid.uuid4()}"
    redact.remember_known_values(call_owner, *ids)
    try:
        redact.replace_known_values("background-jobs", ids)
        jobs = [_job_from_state(job_id, data, workers) for job_id, data in states]
    finally:
        redact.forget_known_values(call_owner)
    jobs.sort(key=lambda job: (job.updated_at, job.id), reverse=True)
    return jobs


# ---------------------------------------------------------------------------
# Dispatch (BG-2) — fire a `claude --bg` background session.
# ---------------------------------------------------------------------------

# Generous wall-clock budget: the dispatcher backgrounds the worker and returns
# in seconds, but it may internally retry once on an `ack-timeout` (observed),
# so the bound leaves room for that without hanging the request forever.
_DISPATCH_TIMEOUT = 60.0

# `claude --bg` prints `backgrounded · <id>` on success; <id> is the first eight
# hex chars of the session UUID. The labelled form is authoritative; a bare
# 8-hex token is a fallback so a future banner reword still yields the id.
_DISPATCH_ID_RE = re.compile(r"backgrounded[^\n0-9a-f]*([0-9a-f]{8})\b")
_BARE_ID_RE = re.compile(r"\b[0-9a-f]{8}\b")
# A resume can start a copy under a NEW id, and claude says so on stderr (claude 2.1.332).
# Two reasons were seen: the session still reads as running (`note: session 54fa1981 is
# already running in the background, so this started a copy as b1eff445. ...`), and flags
# that differ from the session's saved options (`note: background session a851e4e2 keeps
# its own saved options, so the flags you passed started a copy as f64d2d7a. ...`). The
# first 8-hex token there is the ORIGINAL id, so the bare fallback must never read this
# line (TASK-588).
_COPY_ID_RE = re.compile(r"started a copy as ([0-9a-f]{8})\b")


class DispatchError(RuntimeError):
    """A ``claude --bg`` dispatch failed (bad exit, timeout, or no job id printed)."""


def parse_job_id(stdout: str, *, stderr: str) -> str | None:
    """Extract the dispatched 8-hex job id from ``claude --bg`` output.

    The success banner on stdout is ``backgrounded · <id>``; that labelled form wins.
    Next is the copy note of a resume (``started a copy as <id>``), on stdout or stderr,
    whose first 8-hex token is the original id, not the new one. A bare 8-hex token on
    stdout is accepted only as the last fallback, after both labelled forms; stderr is
    never read for a bare token, because any id can appear there. Returns None when no
    id-shaped token is present (so the caller can fail closed rather than invent an id).
    """
    labelled = _DISPATCH_ID_RE.search(stdout)
    if labelled is not None:
        return labelled.group(1)
    copy = _COPY_ID_RE.search(stdout) or _COPY_ID_RE.search(stderr)
    if copy is not None:
        return copy.group(1)
    bare = _BARE_ID_RE.search(stdout)
    return bare.group(0) if bare is not None else None


def _flag_value_ok(value: object) -> bool:
    """Whether a flag value is a safe argv item: a non-empty str with no leading dash.

    Total over its input type (the body is arbitrary JSON) — a non-string reads as
    not-ok rather than raising, so the caller fails closed with a clear error.
    """
    return isinstance(value, str) and bool(value) and not value.startswith("-")


def build_dispatch_argv(
    binary: str,
    *,
    rc_name: str | None = None,
    model: str | None = None,
    permission_mode: str,
    remote_control: bool,
    prompt: str | None = None,
    resume: str | None = None,
) -> list[str]:
    """Build the ``claude --bg [...]`` argv. Pure (no side effects) — unit-testable.

    ``rc_name`` opens the cloud door (``--rc`` → a cloud-visible Remote Control
    session); omit it for a purely local background job. ``prompt`` is the
    trailing positional (the session's initial instruction) and may be omitted.
    ``resume`` is a prior session's full UUID — ``--bg --resume <uuid>`` continues
    that conversation in the background (#336).

    ``remote_control`` adds a bare ``--remote-control`` when no ``rc_name`` is given. A
    resume of a job that was registered with claude.ai needs it: without the flag the
    resumed job never registers again, and with it the desktop app can continue the
    conversation (verified with claude 2.1.332, TASK-588). It is keyword-required with no
    default, so a call site that forgets it is a type error.

    ``permission_mode`` of :data:`~clauster.config.INHERIT_PERMISSION_MODE` emits **no**
    ``--permission-mode`` (#1231): the dashboard's per-project picker feeds both the
    bridge launch and this background dispatch, so the sentinel has to be honored here
    too rather than handed to ``claude`` as a bogus mode string.

    ``permission_mode`` is keyword-required with no default (TASK-481): the sentinel is the
    only way to get the no-flag argv, so a caller that forgets the mode is a type error
    rather than a silent ``inherit`` that skipped the caller's ceiling check.
    """
    argv = [binary, "--bg"]
    if resume:
        argv += ["--resume", resume]
    if rc_name:
        argv += ["--rc", rc_name]
    elif remote_control:
        argv.append("--remote-control")
    if model:
        argv += ["--model", model]
    if permission_mode != INHERIT_PERMISSION_MODE:
        argv += ["--permission-mode", permission_mode]
    if prompt:
        # `--` end-of-options separator (verified honored by `claude --bg`): a
        # prompt that starts with a dash is then a positional, never parsed as a
        # flag — so the prompt can't smuggle an argv flag past the flag guard.
        argv += ["--", prompt]
    return argv


def dispatch_background_job(
    cwd: Path,
    *,
    prompt: str | None = None,
    rc_name: str | None = None,
    model: str | None = None,
    permission_mode: str,
    remote_control: bool,
    binary: str = "claude",
    claude_json: Path | None = None,
    timeout: float = _DISPATCH_TIMEOUT,
    resume: str | None = None,
    before_spawn: Callable[[], None] | None,
) -> str:
    """Dispatch a ``claude --bg`` background session in ``cwd``; return its job id.

    Fire-and-return: the CLI backgrounds the worker, prints ``backgrounded ·
    <id>``, and exits; the bg-agents panel (``GET /api/agents``) reflects the
    session's live state thereafter. Invariants:

    * **Validate before spawning** — ``cwd`` must be an existing directory, the
      binary resolves to an absolute path (``ClaudeNotFound`` otherwise), argv is
      a list (never ``shell=True``), and flag-valued options are rejected when
      they could be mistaken for an argv flag.
    * **Pre-trust** — the detached dispatcher cannot answer the one-time trust
      dialog (it wedges on "stuck on a startup dialog"), so the cwd is trusted
      first via the same writer the bridge spawn uses.
    * **Fail closed, never silently** — a non-zero exit, a timeout, or output
      with no job id raises :class:`DispatchError` (stderr redacted) rather than
      returning a bogus or empty id.

    ``before_spawn`` runs after every check and the trust write, just before the process
    starts, and stops the dispatch when it raises. A resume uses it to claim its
    :class:`ResumeGate` (TASK-487). It is keyword-required with no default, so a caller
    that forgets it is a type error; a plain dispatch passes ``None``.

    ``remote_control`` is passed to :func:`build_dispatch_argv` and is keyword-required
    with no default for the same reason; a plain dispatch passes ``False``.

    ``rc_name`` opens the cloud door. NOTE: a consent-gated ``permission_mode``
    (auto / acceptEdits / bypassPermissions) is passed through, but the cloud
    surface may still re-gate mode entry — the panel surfaces that as the job's
    ``needs``; clauster does not assume the mode is live cloud-side.
    """
    cwd = Path(cwd)
    if not cwd.is_dir():
        raise DispatchError(f"dispatch cwd is not a directory: {cwd}")
    if prompt is not None and not isinstance(prompt, str):
        raise DispatchError(f"invalid prompt: {prompt!r}")
    for label, value in (("rc name", rc_name), ("model", model)):
        if value is not None and not _flag_value_ok(value):
            raise DispatchError(f"invalid {label}: {value!r}")
    # No `is not None` escape for the mode (TASK-481): a None at runtime would build the
    # no-flag argv, which is `inherit` without the caller's ceiling check. Fail closed.
    if not _flag_value_ok(permission_mode):
        raise DispatchError(f"invalid permission mode: {permission_mode!r}")
    # The resume arg is a session UUID, not a flag value: validate it to the RFC-4122
    # shape (the 8-hex job-id guard would reject it) so it can't smuggle an argv flag.
    if resume is not None and not valid_session_id(resume):
        raise DispatchError(f"invalid resume session id: {resume!r}")
    resolved = resolve_binary(binary)  # absolute path, or ClaudeNotFound
    try:
        if claude_json is None:
            trust_directory(cwd)
        else:
            trust_directory(cwd, claude_json)
    except ClaudeJsonUnparseable as exc:
        # The file was left unchanged (#1600); do not dispatch into an untrusted cwd.
        raise DispatchError(f"could not trust {cwd}: {exc}") from exc
    argv = build_dispatch_argv(
        resolved,
        rc_name=rc_name,
        model=model,
        permission_mode=permission_mode,
        remote_control=remote_control,
        prompt=prompt,
        resume=resume,
    )
    if before_spawn is not None:
        before_spawn()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=child_env(),  # a `claude --bg` agent runs project code; keep secrets out
        )
    except subprocess.TimeoutExpired as exc:
        raise DispatchError(f"`claude --bg` timed out after {timeout:g}s") from exc
    if proc.returncode != 0:
        detail = _clean(proc.stderr) or _clean(proc.stdout) or f"exit {proc.returncode}"
        raise DispatchError(f"`claude --bg` failed (exit {proc.returncode}): {detail}")
    job_id = parse_job_id(proc.stdout or "", stderr=proc.stderr or "")
    if job_id is None:
        raise DispatchError("`claude --bg` exited 0 but printed no job id")
    if _COPY_ID_RE.search(proc.stdout or "") or _COPY_ID_RE.search(proc.stderr or ""):
        _log.warning(
            "`claude --bg --resume` started a copy as %s instead of continuing the session",
            job_id,
        )
    return job_id


# ---------------------------------------------------------------------------
# Stop (BG-3) — cloud-deregistering teardown of a `claude --bg` session.
# ---------------------------------------------------------------------------

# Job id shape (== sessionId[:8], `daemonShort`): eight lowercase hex. Validating
# it also guards the `claude rm <id>` argv against injection.
_JOB_ID_RE = re.compile(r"[0-9a-f]{8}")

# Session UUID shape (RFC-4122, 8-4-4-4-12 hex) — guards the `--resume <uuid>` argv
# against injection. Distinct from the 8-hex job id (#336).
_SESSION_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# How long to wait for the SIGINT'd session to actually exit (orderly settle).
_SETTLE_TIMEOUT = 20.0
_SETTLE_POLL = 0.5
# Gap between the two SIGINTs ("double-SIGINT" — the second is a harmless no-op
# once the first has settled it; belt-and-suspenders for the rare slow case).
_SIGINT_GAP = 1.5

# `claude rm` soft-fails with this wording when the transient supervisor has
# idle-exited — the process is already gone, so it's reported, not raised.
_RM_SOFT_FAIL = "couldn't confirm stopped"


class StopError(RuntimeError):
    """A background-session stop could not complete cleanly (raised fail-closed)."""


def valid_job_id(job_id: object) -> bool:
    """Whether ``job_id`` matches the 8-hex short-id shape (argv-injection guard)."""
    return isinstance(job_id, str) and _JOB_ID_RE.fullmatch(job_id) is not None


def valid_session_id(session_id: object) -> bool:
    """Whether ``session_id`` matches the RFC-4122 UUID shape (resume argv guard, #336).

    The ``--resume`` argument is the full session UUID, NOT the 8-hex job id, so the
    job-id guard would wrongly reject it; this validates the UUID's own shape.
    """
    return isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id) is not None


class ResumeError(RuntimeError):
    """An ended `claude --bg` session could not be resumed (raised fail-closed, #336)."""


class ResumeNotAllowed(ResumeError):
    """The resume's permission mode is refused for the job's directory (TASK-335)."""


class ResumeGate:
    """Decide once whether a resume dispatches or is abandoned, never both (TASK-487).

    The request bounds the resume with a time limit, but it cannot stop a worker thread
    that is blocked on a hung mount. That thread can wake up after the request returned
    its error. The thread calls :meth:`commit` just before the dispatch process starts,
    and the request calls :meth:`abandon` when the limit passes. The lock makes the two
    calls exclusive: the first one wins and the other one sees the result.
    """

    def __init__(self) -> None:
        """Start undecided."""
        self._lock = threading.Lock()
        self._outcome: str | None = None

    def _decide(self, outcome: str) -> bool:
        """Record ``outcome`` if nothing is decided yet; return whether it is the outcome."""
        with self._lock:
            if self._outcome is None:
                self._outcome = outcome
            return self._outcome == outcome

    def check(self) -> None:
        """Raise :class:`ResumeError` when the request gave up, without deciding anything."""
        with self._lock:
            abandoned = self._outcome == "abandon"
        if abandoned:
            raise ResumeError("the request gave up this resume (time limit or cancel)")

    def commit(self) -> None:
        """Claim the dispatch, or raise :class:`ResumeError` when the request gave up."""
        if not self._decide("dispatch"):
            raise ResumeError("the request gave up this resume (time limit or cancel)")

    def abandon(self) -> bool:
        """Give up the resume; return False when the dispatch already started."""
        return self._decide("abandon")


def resume_background_job(
    job_id: str,
    *,
    permission_mode: str,
    refuse_cwd: Callable[[Path], str | None],
    gate: ResumeGate,
    binary: str = "claude",
    claude_json: Path | None = None,
    jobs_dir: Path | None = None,
    roster_json: Path | None = None,
    timeout: float = _DISPATCH_TIMEOUT,
) -> str:
    """Resume an ended `claude --bg` session in the background (#336).

    Looks the job up by its 8-hex id, reads its full session UUID + cwd, then
    dispatches ``claude --bg --resume <uuid>`` in that cwd. Returns the job id that
    claude printed. Claude 2.1.332 continues an ended session under the SAME id when no
    flags are passed. It starts a copy under a NEW id when the session still reads as
    running, or when the flags differ from the ones the session saved (a resume with
    ``--permission-mode`` or ``--remote-control`` usually does). The copy's id is the one
    returned (TASK-588). Older versions minted a new id each time.

    A job that was registered with claude.ai (it has a ``bridge_session_id``) is resumed
    with ``--remote-control``, so the resumed job registers with claude.ai again and the
    desktop app can continue it (TASK-588). A job without one stays local.

    ``permission_mode`` is passed to the dispatch like a new job's. It is required
    because a resume with no mode would pass no ``--permission-mode`` flag, which is
    the ``inherit`` argv: a ``bypassPermissions`` default in user or managed settings
    would take effect (TASK-335). ``refuse_cwd`` is the caller's ceiling check for the
    job's recorded cwd, resolved once and then also the directory the dispatch runs in
    (TASK-481): it returns a refusal detail, or ``None`` to allow. ``gate`` is checked before the
    trust write and claimed just before the dispatch process starts (TASK-487): when the
    caller already abandoned the resume because it ran past its time limit, this raises
    :class:`ResumeError` and dispatches nothing.

    Fail-closed: a job that is still live, no longer exists, has no recorded session
    UUID, or has no resolvable cwd raises :class:`ResumeError` rather than dispatching a duplicate
    or malformed resume, as does a cwd that is no longer a folder (moved or deleted), and a
    refused mode raises :class:`ResumeNotAllowed`.
    """
    job = next((j for j in list_background_jobs(jobs_dir, roster_json) if j.id == job_id), None)
    if job is None:
        raise ResumeError(f"no background job {job_id!r}")
    # Server-side guard: the UI's `agentLive(j)` reads this same `live` rule. Resuming a
    # still-live session makes claude start a copy over the same transcript. A job with no
    # roster to check and a last state of working/blocked counts as live, as in the UI.
    if job.live:
        raise ResumeError(f"job {job_id!r} is still live — stop it before resuming")
    if not valid_session_id(job.session_id):
        raise ResumeError(f"job {job_id!r} has no resumable session id")
    if job.cwd is None:
        raise ResumeError(f"job {job_id!r} has no recorded working directory")
    # Resolve ONCE and use that one path for the ceiling check and the dispatch (TASK-481).
    # Checking the resolved cwd but dispatching the recorded one let a symlink swapped in
    # between move the job into a directory the check never saw. A NUL byte is refused up
    # front because Windows' non-strict resolve() returns it unresolved instead of raising.
    if "\x00" in str(job.cwd):
        raise ResumeError(f"job {job_id!r} has an invalid working directory")
    try:
        cwd = job.cwd.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        # RuntimeError: a symlink loop on 3.11/3.12. ValueError: a path the OS rejects.
        # The exception text (it names the path) stays on the chain, out of the 409 detail.
        raise ResumeError(f"job {job_id!r} working directory cannot be resolved") from exc
    refusal = refuse_cwd(cwd)
    if refusal is not None:
        raise ResumeNotAllowed(refusal)
    # The non-strict resolve() above accepts a missing path, so check it here: a folder that
    # was moved or deleted is a job that cannot be resumed (409), not a dispatch failure
    # (502, TASK-559). The detail does not name the path, like the refusals above. On 3.11
    # is_dir() raises on an error other than "missing" (EACCES): the same refusal.
    try:
        is_dir = cwd.is_dir()
    except OSError as exc:
        raise ResumeError(f"job {job_id!r} working directory cannot be checked") from exc
    if not is_dir:
        raise ResumeError(f"job {job_id!r} working directory no longer exists as a folder")
    # A thread that wakes up after the caller abandoned the resume stops here, before the
    # trust write. The claim itself comes later, just before the process starts.
    gate.check()
    return dispatch_background_job(
        cwd,
        resume=job.session_id,
        permission_mode=permission_mode,
        remote_control=job.bridge_session_id is not None,
        binary=binary,
        claude_json=claude_json,
        timeout=timeout,
        before_spawn=gate.commit,
    )


def _live_session_pid(job_id: str, workers: dict[str, dict]) -> int | None:
    """Return the roster pid for ``job_id`` only if it passes the liveness guard.

    None when the job has no roster worker (already settled / supervisor down) OR
    the pid fails the pid+procStart match — i.e. we never return a pid we would
    not be safe to signal. Fail-closed: an unvalidated or recycled pid reads as
    "nothing live to stop", not "signal it anyway".
    """
    worker = workers.get(job_id)
    if not isinstance(worker, dict):
        return None
    pid = worker.get("pid")
    if not worker_alive(pid, worker.get("procStart")):
        return None
    return pid if isinstance(pid, int) else None


def _await_exit(pid: int, proc_start: object, *, timeout: float) -> bool:
    """Poll until the validated pid is no longer alive (orderly settle). True if it exited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not worker_alive(pid, proc_start):
            return True
        time.sleep(_SETTLE_POLL)
    return not worker_alive(pid, proc_start)


def stop_background_job(
    job_id: str,
    *,
    binary: str = "claude",
    roster_json: Path | None = None,
    jobs_dir: Path | None = None,
    settle_timeout: float = _SETTLE_TIMEOUT,
) -> dict:
    """Stop a ``claude --bg`` session the cloud-deregistering way, then remove it.

    The clean teardown (empirically verified — probe ``dereg-probe``, 2026-06-11)
    is a **double-SIGINT to the session process**: the CLI runs an orderly
    shutdown, logs ``bg settled <id> (done)``, and DEREGISTERS the cloud bridge
    session. (``claude stop`` SIGKILLs → ``settled (killed)`` → a cloud orphan, so
    it is deliberately NOT used here on POSIX.) All steps fail closed:

    1. Resolve the session pid from the roster (``state.json`` carries no pid) and
       validate it with the pid+procStart liveness check — NEVER signal an
       unvalidated or recycled pid. No live worker ⇒ the cloud-deregistering stop
       can't run or be confirmed: warn, report ``settled=False``, and still rm.
    2. SIGINT twice (idempotent — the second is a no-op once it has exited). On
       Windows, ``claude stop <id>`` instead (:func:`_stop_job_with_cli`, TASK-237): a
       SIGINT there is a TerminateProcess. The worker then runs claude's orderly
       shutdown, but its cloud deregistration is not verified on Windows, so that stop
       reports ``settled=False`` with a note that says so.
    3. Await the process actually exiting within ``settle_timeout``; raise
       :class:`StopError` if it does not. We do NOT escalate to SIGKILL —
       that would orphan the cloud session; escalation is the operator's call.
    4. ``claude rm <id>`` to drop the job dir. The transient supervisor may have
       idle-exited, making rm soft-fail; when the worker is confirmed dead (no
       live pid) clauster then drops the orphaned job dir itself so the row can
       still be forgotten (#485). A LIVE worker is never force-forgotten this way.

    Returns ``{"id", "settled": bool, "removed": bool, "detail": str}``. ``settled``
    is True ONLY for a confirmed cloud-deregistering double-SIGINT-and-exit; a
    no-live-worker stop returns ``settled=False`` (the session may already be stopped,
    or be an orphan whose worker died without deregistering — surfaced in ``detail``).
    """
    if not valid_job_id(job_id):
        raise StopError(f"invalid job id: {job_id!r}")
    resolved = resolve_binary(binary)  # absolute path, or ClaudeNotFound
    workers = load_roster_workers(roster_json)
    pid = _live_session_pid(job_id, workers)

    settled = False  # True ONLY once we CONFIRM the cloud-deregistering stop
    if pid is not None and sys.platform == "win32":
        # On Windows `os.kill(pid, SIGINT)` is a hard TerminateProcess (SIGINT is not a console
        # event), and the daemon then respawns the worker it saw crash. The worker runs on a
        # ConPTY that claude's own `--bg-pty-host` owns, so no console event from here reaches
        # it either. `claude stop` asks the daemon, which runs claude's orderly shutdown in the
        # worker (TASK-237). Not proven to deregister the cloud session, so not `settled`.
        proc_start = workers[job_id].get("procStart")
        _stop_job_with_cli(resolved, job_id)
        if not _await_exit(pid, proc_start, timeout=settle_timeout):
            raise StopError(
                f"session {job_id} did not exit within {settle_timeout:g}s of `claude stop` "
                "(not force-killing — that would orphan the cloud session)"
            )
    elif pid is not None:
        proc_start = workers[job_id].get("procStart")
        try:
            os.kill(pid, signal.SIGINT)
            time.sleep(_SIGINT_GAP)
            # Re-validate before the second SIGINT: during the gap the first
            # signal may have settled the session and the kernel may have
            # recycled its pid to an unrelated process (the live clauster
            # service, this agent's own bridge). Never signal a recycled pid —
            # if it already exited/changed, the second SIGINT is unneeded anyway.
            if worker_alive(pid, proc_start):
                os.kill(pid, signal.SIGINT)  # second of the double-SIGINT
        except ProcessLookupError:
            pass  # exited between checks — that's the goal
        except OSError as exc:
            raise StopError(f"could not signal session {job_id} (pid {pid}): {exc}") from exc
        exited = _await_exit(pid, proc_start, timeout=settle_timeout)
        if not exited:
            raise StopError(
                f"session {job_id} did not settle within {settle_timeout:g}s "
                "(not force-killing — that would orphan the cloud session)"
            )
        # The double-SIGINT is an orderly, cloud-DEREGISTERING shutdown → settled.
        settled = True
    else:
        # No validated-live worker to signal: the cloud-deregistering double-SIGINT
        # never ran, so we CANNOT confirm the cloud session was deregistered. It may
        # already be stopped, or its worker may have died WITHOUT deregistering (a cloud
        # orphan). Report settled=False and surface it, never a false clean stop.
        _log.warning(
            "stop_background_job: no live worker for %s — cloud deregistration not "
            "confirmed (already stopped, or a possible cloud orphan; re-check `claude agents`)",
            job_id,
        )

    removed, detail = _remove_job(resolved, job_id)
    # Stuck-orphan fallback (#485; docstring step 4), narrowed to the supervisor-down
    # SOFT-FAIL and never a hard error or a timeout: a timeout can mean the supervisor is
    # still alive and mid-remove, and would rewrite the dir right after we deleted it. Fail
    # closed on `pid is None`, so a still-live worker is NEVER force-forgotten this way.
    if not removed and pid is None and _RM_SOFT_FAIL in detail.lower():
        forced, forced_detail = _force_remove_job_dir(job_id, jobs_dir)
        if forced:
            removed = True
            detail = f"{detail}; {forced_detail}" if detail else forced_detail
    if not settled:
        if pid is not None:  # only the Windows stop leaves a live-worker stop unsettled
            note = (
                "stopped on Windows with `claude stop` (claude's orderly shutdown); cloud "
                "deregistration is not confirmed there — re-check `claude agents`"
            )
        else:
            note = "no live worker found — cloud stop not confirmed (re-check `claude agents`)"
        detail = f"{detail}; {note}" if detail else note
    return {"id": job_id, "settled": settled, "removed": removed, "detail": detail}


def _stop_job_with_cli(resolved_binary: str, job_id: str) -> None:
    """Run ``claude stop <id>``, the Windows stop; raise :class:`StopError` when it fails.

    Verified on Windows 11 with claude 2.1.337 (TASK-237): the worker's own debug log shows
    claude's orderly shutdown (REPL unmount, LSP and telemetry shutdown, ``session.end``),
    which a TerminateProcess never reaches. A failure is raised, never answered with a kill:
    escalation is the operator's call, as for the POSIX stop.
    """
    try:
        proc = subprocess.run(
            [resolved_binary, "stop", job_id],
            capture_output=True,
            text=True,
            timeout=30,
            env=child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise StopError(f"`claude stop {job_id}` timed out") from exc
    except OSError as exc:
        raise StopError(f"could not run `claude stop {job_id}`: {exc}") from exc
    if proc.returncode != 0:
        output = _clean(proc.stderr) or _clean(proc.stdout) or f"exit {proc.returncode}"
        raise StopError(f"`claude stop {job_id}` failed: {output}")


def _remove_job(resolved_binary: str, job_id: str) -> tuple[bool, str]:
    """Run ``claude rm <id>``; tolerate the supervisor-down soft-fail. (removed, detail)."""
    try:
        proc = subprocess.run(
            [resolved_binary, "rm", job_id],
            capture_output=True,
            text=True,
            timeout=30,
            env=child_env(),
        )
    except subprocess.TimeoutExpired:
        return False, "`claude rm` timed out"
    output = _clean(proc.stdout) or _clean(proc.stderr)
    if proc.returncode == 0:
        return True, output
    # A transient-supervisor-down rm reports the soft-fail wording; the process is
    # already settled, so surface it without raising (the row clears on next rm).
    if _RM_SOFT_FAIL in (proc.stdout + proc.stderr).lower():
        return False, output or _RM_SOFT_FAIL
    return False, output or f"`claude rm` exit {proc.returncode}"


def _force_remove_job_dir(job_id: str, jobs_dir: Path | None) -> tuple[bool, str]:
    """Drop a confirmed-dead job's on-disk dir when ``claude rm`` soft-failed (#485).

    Clauster lists these jobs by reading ``JOBS_DIR/<id>/state.json``; if ``claude
    rm`` can't reach the supervisor, that dir lingers and the row can never be
    forgotten. Deleting the dir clears the record. The caller gates this on the
    worker being confirmed dead, so this never races a live worker's own state.

    Fail-closed and quiet on the benign path: ``job_id`` is re-validated (it builds
    a filesystem path), an already-gone dir reads as removed, and a permission/IO
    error is reported (``False``) rather than swallowed. Returns ``(removed, detail)``.
    """
    if not valid_job_id(job_id):  # defence-in-depth: never build a path from an unvalidated id
        return False, "invalid job id"
    base = jobs_dir if jobs_dir is not None else JOBS_DIR
    target = base / job_id
    try:
        shutil.rmtree(target)
    except FileNotFoundError:
        return True, "job record already gone"  # nothing left to forget — the goal
    except OSError as exc:
        _log.warning("could not force-remove orphaned job dir %s: %s", target, exc)
        return False, f"could not drop local job record: {exc}"
    _log.info("forgot orphaned background job %s (dropped local record, rm soft-failed)", job_id)
    return True, "dropped orphaned local job record"
