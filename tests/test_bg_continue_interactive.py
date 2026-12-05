"""Continue an ended background agent as an Interactive Session (TASK-590, issue 1958).

``GET /api/agents`` names the project each job's directory runs in, and the dashboard's
button sends exactly ``{project, resume_mode: "pty", resume_session_id, permission_mode}`` to
``POST /api/instances``. These tests pin the mapping and that the route accepts that
payload and starts ``--resume <uuid> --fork-session``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clauster import supervisor
from clauster.app import create_app
from clauster.config import CEILING_GATED_MODES, load_config
from clauster.pointers import CLAUDE_PROJECTS_DIR, WORKTREE_SUBDIR, sanitize_cwd
from clauster.routes import dashboard
from clauster.runner import SessionRunner, resolve_paths

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")
_UUID = "5eed0590-1958-4abc-8def-0123456789ab"
_TEMPLATES = Path(supervisor.__file__).parent / "templates"


def _job(jobs: Path, job_id: str, **state) -> None:
    """Write one ended job's ``state.json`` (the fields the listing reads)."""
    d = jobs / job_id
    d.mkdir(parents=True)
    payload = {"state": "done", "sessionId": _UUID, **state}
    (d / "state.json").write_text(json.dumps(payload), encoding="utf-8")


def _world(tmp_path: Path, monkeypatch) -> Path:
    """Point the supervisor at a jobs dir outside projects_root, with an empty roster."""
    jobs = tmp_path / ".bgjobs"  # a dotdir: discovery skips it, so it is not a project
    jobs.mkdir()
    roster = tmp_path / ".roster.json"
    roster.write_text(json.dumps({"proto": 1, "supervisorPid": 1, "workers": {}}))
    monkeypatch.setattr(supervisor, "JOBS_DIR", jobs)
    monkeypatch.setattr(supervisor, "ROSTER_JSON", roster)
    return jobs


def _app(runner_config):
    config, claude_json = runner_config
    runner = SessionRunner(config, claude_json=claude_json)
    return create_app(config, runner=runner), runner


def test_api_agents_names_the_project_a_job_runs_in(runner_config, tmp_path, monkeypatch):
    root = runner_config[0].projects_root
    jobs = _world(tmp_path, monkeypatch)
    worktree = root / "alpha" / WORKTREE_SUBDIR / "wt-1"
    worktree.mkdir(parents=True)
    (root / "alpha" / "src").mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    _job(jobs, "aaaa0001", cwd=str(root / "alpha"))
    _job(jobs, "aaaa0002", cwd=str(worktree))
    _job(jobs, "aaaa0003", cwd=str(root / "beta"))
    _job(jobs, "aaaa0004", cwd=str(root / "alpha" / "src"))  # no transcript dir the fork reads
    _job(jobs, "aaaa0005", cwd=str(outside))
    _job(jobs, "aaaa0006")  # no recorded cwd
    app, _ = _app(runner_config)
    rows = TestClient(app).get("/api/agents").json()
    assert {r["id"]: r["project"] for r in rows} == {
        "aaaa0001": "alpha",
        "aaaa0002": "alpha",
        "aaaa0003": "beta",
        "aaaa0004": None,
        "aaaa0005": None,
        "aaaa0006": None,
    }


def test_projects_for_cwds_refuses_a_folder_under_two_names(runner_config, monkeypatch):
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    alpha = runner._discovered()["alpha"]
    twin = alpha.model_copy(update={"name": "alpha-twin"})
    monkeypatch.setattr(runner, "_discovered", lambda: {"alpha": alpha, "alpha-twin": twin})
    assert runner.projects_for_cwds([alpha.path]) == {}


def test_projects_for_cwds_skips_a_path_that_does_not_answer(runner_config, monkeypatch):
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    # Not the project path itself, so only the cwd goes missing from the resolve.
    cwd = runner_config[0].projects_root / "alpha" / WORKTREE_SUBDIR / "wt-1"
    cwd.mkdir(parents=True)
    assert runner.projects_for_cwds([cwd]) == {cwd: "alpha"}

    def _hung_cwd(paths):
        return {p: r for p, r in resolve_paths(paths).items() if p != cwd}

    monkeypatch.setattr("clauster.runner.resolve_paths", _hung_cwd)
    assert runner.projects_for_cwds([cwd]) == {}
    assert runner.projects_for_cwds([]) == {}


def test_projects_for_cwds_drops_a_nul_path(runner_config):
    runner = SessionRunner(runner_config[0], claude_json=runner_config[1])
    assert runner.projects_for_cwds([Path("/tmp/a\x00b")]) == {}


def test_api_agents_lists_jobs_when_the_mapping_raises(runner_config, tmp_path, monkeypatch):
    # Invariant 1: the list (and Stop of a live job) must not fail because of the mapping.
    jobs = _world(tmp_path, monkeypatch)
    _job(jobs, "cccc0001", cwd=str(runner_config[0].projects_root / "alpha"))
    _job(jobs, "cccc0002", cwd="/tmp/a\x00b")
    app, runner = _app(runner_config)
    client = TestClient(app)
    rows = client.get("/api/agents").json()
    assert {r["id"]: r["project"] for r in rows} == {"cccc0001": "alpha", "cccc0002": None}

    def _boom(cwds):
        raise FileNotFoundError("projects_root is gone")

    monkeypatch.setattr(runner, "projects_for_cwds", _boom)
    r = client.get("/api/agents")
    assert r.status_code == 200
    assert [row["project"] for row in r.json()] == [None, None]


@_POSIX_ONLY
@pytest.mark.parametrize("default_mode", ["acceptEdits", "bypassPermissions"])
def test_the_button_payload_starts_a_fork_of_the_job_conversation(
    runner_config, tmp_path, monkeypatch, default_mode
):
    defaults = runner_config[0].instance_defaults.model_copy(
        update={"permission_mode": default_mode}
    )
    config = runner_config[0].model_copy(update={"instance_defaults": defaults})
    runner_config = (config, runner_config[1])
    root = config.projects_root
    jobs = _world(tmp_path, monkeypatch)
    _job(jobs, "bbbb0001", cwd=str(root / "alpha"), bridgeSessionId="cse_01TASK590")
    tdir = CLAUDE_PROJECTS_DIR / sanitize_cwd((root / "alpha").resolve())
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{_UUID}.jsonl").write_text(
        json.dumps({"message": {"role": "user", "content": "the fork"}}) + "\n", encoding="utf-8"
    )
    app, _ = _app(runner_config)
    with TestClient(app) as client:
        [job] = client.get("/api/agents").json()
        assert job["live"] is False
        # Exactly the body continueAgentInteractive(j) builds from the row: a ceiling-gated
        # default is sent as "default", so it neither skips a confirm nor meets a 403.
        mode = "default" if default_mode in CEILING_GATED_MODES else default_mode
        body = {
            "project": job["project"],
            "resume_mode": "pty",
            "resume_session_id": job["session_id"],
            "permission_mode": mode,
        }
        r = client.post("/api/instances", json=body)
        assert r.status_code == 201, r.text
        started = r.json()
        try:
            assert (started["project"], started["resume_mode"]) == ("alpha", "pty")
            argv_file = Path(started["bridge_debug_log_path"] + ".argv.json")
            argv = json.loads(argv_file.read_text(encoding="utf-8"))
            assert argv[argv.index("--resume") + 1] == _UUID
            assert "--fork-session" in argv
            assert argv[argv.index("--permission-mode") + 1] == mode
        finally:
            client.delete(f"/api/instances/{started['instance_id']}")


def test_the_button_shows_only_for_an_ended_job_with_a_project():
    # No JS harness: pin the gate and the payload the button sends (TASK-590).
    page = (_TEMPLATES / "dashboard.html").read_text(encoding="utf-8")
    script = (_TEMPLATES / "_dashboard_script.html").read_text(encoding="utf-8")
    button = page[page.index('data-test="continue-interactive"') :]
    button = button[: button.index("</button>")]
    assert 'x-show="!agentLive(j) && j.session_id && j.project"' in button
    assert '@click="continueAgentInteractive(j)"' in button
    # The longer row must wrap on a phone (the E2E suite measures it).
    assert ".sess-row .ms-auto.d-flex.bg-actions { flex-wrap: wrap; min-width: 0; }" in page
    assert 'class="ms-auto d-flex align-items-center gap-2 bg-actions"' in page
    handler = script[script.index("async continueAgentInteractive(j) {") :]
    handler = handler[: handler.index("\n      },")]
    assert 'fetch(ROOT + "/api/instances"' in handler
    assert "project: j.project," in handler
    assert 'resume_mode: "pty",' in handler
    assert "resume_session_id: j.session_id," in handler
    assert "permission_mode: CEILING_GATED_MODES.includes(DEFAULT_PERMISSION_MODE)" in handler
    assert '? "default" : DEFAULT_PERMISSION_MODE,' in handler
    assert 'if (b.status === "error") {' in handler
    assert "finally { this.agentContinuing[j.id] = false; }" in handler


def test_the_button_is_not_rendered_without_pty_support(write_config, monkeypatch):
    cfg = load_config(write_config())
    # Pinned both ways: Windows CI has no `pty` extra, so the real probe says False there.
    monkeypatch.setattr(dashboard, "_pty_supported", lambda: True)
    with TestClient(create_app(cfg)) as client:
        assert 'data-test="continue-interactive"' in client.get("/").text
    monkeypatch.setattr(dashboard, "_pty_supported", lambda: False)
    with TestClient(create_app(cfg)) as client:
        assert 'data-test="continue-interactive"' not in client.get("/").text
