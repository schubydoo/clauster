"""Browser E2E for the read-only transcript viewer (#431 — gap fill from the #763 audit).

The transcript trigger, modal, session list, and turn rendering shipped with full
``data-test`` hooks but had zero E2E coverage — the button had never been clicked in
an automated browser. These drive the whole journey against a real server:

* a project WITH a seeded Claude-format transcript lists the session and renders its
  turns (user + assistant, redacted server-side, ``x-text``-only);
* a project WITHOUT transcripts shows the explicit empty state, not a blank modal;
* a live session row under a bridge opens its own session in the live-tail view
  (backlog TASK-269), on ``tracked_session_server``.

Seeding rides ``usage_server``'s isolated HOME: transcripts live under
``$HOME/.claude/projects/<sanitized-cwd>/`` and are read on demand at click time, so
the test writes its session file directly before opening the modal.
"""

from __future__ import annotations

import json
import urllib.request
from typing import TYPE_CHECKING

import pytest
from _helpers import STATUS_TIMEOUT, open_desktop_launch, trust_and_start

if TYPE_CHECKING:
    from pathlib import Path

    from _driver import AgentBrowser

    from .conftest import Server

pytestmark = pytest.mark.e2e


def _seed_session(home: Path, project_path: Path, name: str, *, record_cwd: bool = False) -> None:
    """Write one Claude-format transcript with a user + assistant turn for ``project_path``.

    ``record_cwd`` writes the ``cwd`` Claude records on a turn. A worktree transcript needs
    it: the list takes one from a worktree directory only once its recorded cwd proves it
    belongs to the project.
    """
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    tdir = home / ".claude" / "projects" / sanitize_cwd(project_path)
    tdir.mkdir(parents=True, exist_ok=True)
    first: dict = {
        "timestamp": "2026-07-16T00:00:00Z",
        "message": {"role": "user", "content": "hello from e2e"},
    }
    if record_cwd:
        first["cwd"] = str(project_path)
    lines = [
        first,
        {
            "timestamp": "2026-07-16T00:00:05Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": "hi back from the fixture",
            },
        },
    ]
    (tdir / name).write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def test_transcript_modal_lists_session_and_renders_turns(
    browser: AgentBrowser, usage_server: Server, mutable_projects_tree: Path
) -> None:
    """The Transcript trigger opens the modal, lists the session, and renders its turns."""
    # beta has no fixture-seeded transcript — seed exactly one session for it so the
    # list content is deterministic (alpha carries the usage fixture's cost-only seed).
    home = usage_server.state_dir.parent / "home"
    _seed_session(home, (mutable_projects_tree / "beta").resolve(), "sess-e2e.jsonl")

    browser.goto(usage_server.url)
    browser.expect_visible('[data-project="beta"]')

    browser.click('[data-project="beta"] [data-test="transcript-trigger"]')
    browser.expect_visible('[data-test="transcript-modal"]')

    # Exactly the one seeded session is offered; picking it renders both turns with
    # their content (x-text — the content is untrusted, never HTML). Both steps fetch
    # from the server — give them bridge-transition headroom on a loaded CI runner.
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-session"]')
    browser.expect_count('[data-test="transcript-turn"]', 2, timeout_ms=STATUS_TIMEOUT)
    # The turns exist in the DOM as soon as the fetch lands, but the turns view is an
    # x-show whose reveal applies on a later animation frame — seconds away on a starved
    # runner — so wait for the VISIBLE text rather than reading it once (get_text is
    # innerText: it returns the still-shown picker until that frame arrives).
    modal = '[data-test="transcript-modal"]'
    browser.expect_text(modal, "hello from e2e", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(modal, "hi back from the fixture", timeout_ms=STATUS_TIMEOUT)


def test_transcript_modal_shows_empty_state_without_transcripts(
    browser: AgentBrowser, usage_server: Server
) -> None:
    """A project with no transcripts gets the explicit empty state, not a blank modal."""
    browser.goto(usage_server.url)
    browser.expect_visible('[data-project="gamma"]')

    browser.click('[data-project="gamma"] [data-test="transcript-trigger"]')
    browser.expect_visible('[data-test="transcript-modal"]')
    browser.expect_visible('[data-test="transcript-empty"]')
    browser.expect_text('[data-test="transcript-empty"]', "No transcripts for this project yet.")


def test_transcript_load_failure_fills_a_mounted_alert_region(
    browser: AgentBrowser, usage_server: Server, mutable_projects_tree: Path
) -> None:
    """A failed transcript load fills a role=alert region that was already mounted (TASK-477).

    A screen reader announces an alert region when its content changes. A region that
    appears already holding its text is not announced reliably, so the region must be
    in the page, empty, before the error text arrives.
    """
    from clauster.pointers import sanitize_cwd

    home = usage_server.state_dir.parent / "home"
    project = (mutable_projects_tree / "beta").resolve()
    _seed_session(home, project, "sess-gone.jsonl")

    browser.goto(usage_server.url)
    browser.expect_visible('[data-project="beta"]')
    browser.click('[data-project="beta"] [data-test="transcript-trigger"]')
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    region = '[data-test="transcript-modal"] [role="alert"]'
    browser.expect_count(region, 1)
    assert browser.get_text(region) == ""
    browser.expect_hidden('[data-test="transcript-error"]')

    # The session is listed, then its file goes away, so opening it fails.
    (home / ".claude" / "projects" / sanitize_cwd(project) / "sess-gone.jsonl").unlink()
    browser.click('[data-test="transcript-session"]')
    browser.expect_visible('[data-test="transcript-error"]', timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(region, "Failed to load transcript.")
    browser.expect_count(f'{region} [data-test="transcript-error"]', 1)


def test_transcript_empty_search_text_waits_for_the_new_results(
    browser: AgentBrowser, usage_server: Server, mutable_projects_tree: Path
) -> None:
    """While a new term waits on the 250 ms debounce, the text names the old term (TASK-477).

    The list on screen is still the empty result for the old term, so the text must not
    name the new term until its own search has run.
    """
    home = usage_server.state_dir.parent / "home"
    _seed_session(home, (mutable_projects_tree / "beta").resolve(), "sess-477.jsonl")

    browser.goto(usage_server.url)
    browser.expect_visible('[data-project="beta"]')
    browser.click('[data-project="beta"] [data-test="transcript-trigger"]')
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-session"]')
    browser.expect_count('[data-test="transcript-turn"]', 2, timeout_ms=STATUS_TIMEOUT)

    search = '[data-test="transcript-search"]'
    no_match = '[data-test="transcript-no-matches"]'
    browser.fill(search, "zzz")
    browser.expect_text(no_match, "No messages match “zzz”.", timeout_ms=STATUS_TIMEOUT)
    # The text alone is not enough (TASK-601): appliedQ and the empty list are set when the
    # "zzz" search STARTS, so the text is in the DOM while the fetch is still in flight and
    # the `!transcripts.loading` wrapper hides it, and a revealed x-show waits for the next
    # animation frame. Visible means that search has landed and painted, so the read below
    # starts from the settled "zzz" result.
    browser.expect_visible(no_match, timeout_ms=STATUS_TIMEOUT)

    # Type a new term and read the text 50 ms later, inside the debounce window. Page
    # timers run in deadline order, so this read always lands before the 250 ms search.
    during = browser.eval_json(
        "(async () => { const box = document.querySelector('[data-test=\"transcript-search\"]');"
        " box.value = 'qqq'; box.dispatchEvent(new Event('input', { bubbles: true }));"
        " await new Promise((r) => setTimeout(r, 50));"
        " const el = document.querySelector('[data-test=\"transcript-no-matches\"]');"
        " return [el.textContent.replace(/\\s+/g, ' ').trim(), el.getClientRects().length > 0];"
        " })()"
    )
    assert during == ["No messages match “zzz”.", True], during
    browser.expect_text(no_match, "No messages match “qqq”.", timeout_ms=STATUS_TIMEOUT)


def _seed_long_session(home: Path, project_path: Path, name: str, turns: int) -> None:
    """Write a ``turns``-long transcript: even turns say ``even``, every tenth ``needle``."""
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    tdir = home / ".claude" / "projects" / sanitize_cwd(project_path)
    tdir.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "timestamp": f"2026-07-16T00:{i // 60:02d}:{i % 60:02d}Z",
            "message": {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"turn {i}"
                + (" even" if i % 2 == 0 else "")
                + (" needle" if i % 10 == 0 else ""),
            },
        }
        for i in range(turns)
    ]
    (tdir / name).write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def test_transcript_position_indicator_tracks_paging_search_and_sort(
    browser: AgentBrowser, usage_server: Server, mutable_projects_tree: Path
) -> None:
    """The paged viewer shows "showing X of Y turns" and what Load more has left to fetch.

    The read-only viewer used to page blind (backlog TASK-268). The position line and
    the Load more label must stay honest after each Load more, under a search (``total``
    is the post-filter count), and after the sort flips (the turns left become newer).
    """
    home = usage_server.state_dir.parent / "home"
    _seed_long_session(home, (mutable_projects_tree / "beta").resolve(), "sess-268.jsonl", 120)

    browser.goto(usage_server.url)
    browser.expect_visible('[data-project="beta"]')
    browser.click('[data-project="beta"] [data-test="transcript-trigger"]')
    browser.expect_visible('[data-test="transcript-modal"]')
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-session"]')

    position = '[data-test="transcript-position"]'
    more = '[data-test="transcript-load-more"]'
    browser.expect_text(position, "showing 50 of 120 turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_attr(position, "aria-live", "polite")
    browser.expect_text(more, "Load more (70 older)", timeout_ms=STATUS_TIMEOUT)

    # Each Load more appends below the list and moves the button down, so wait for the
    # new position text (the layout settled) before the next click.
    browser.scroll_into_view(more)
    browser.click(more)
    browser.expect_text(position, "showing 100 of 120 turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(more, "Load more (20 older)", timeout_ms=STATUS_TIMEOUT)
    browser.scroll_into_view(more)
    browser.click(more)
    browser.expect_text(position, "showing 120 of 120 turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden(more, timeout_ms=STATUS_TIMEOUT)

    # A search counts only the matching turns (12 of the 120 carry "needle").
    search = '[data-test="transcript-search"]'
    browser.scroll_into_view(search)
    browser.fill(search, "needle")
    browser.expect_text(position, "showing 12 of 12 matching turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden(more, timeout_ms=STATUS_TIMEOUT)

    # A search with no hits says so in the live region, not only in the visual empty state.
    browser.fill(search, "zzz")
    browser.expect_visible('[data-test="transcript-no-matches"]', timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(position, "0 matching turns", timeout_ms=STATUS_TIMEOUT)

    # Load more continues the search on screen, even when the box now holds a term that
    # is too short to search: the 60 "even" turns stay 60, never the unfiltered 120.
    browser.fill(search, "even")
    browser.expect_text(position, "showing 50 of 60 matching turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(more, "Load more (10 older)", timeout_ms=STATUS_TIMEOUT)
    browser.fill(search, "e")
    # The "keep typing" hint opens above the list and moves the button: wait for it.
    browser.expect_visible('[data-test="transcript-query-short"]', timeout_ms=STATUS_TIMEOUT)
    browser.scroll_into_view(more)
    browser.click(more)
    browser.expect_text(position, "showing 60 of 60 matching turns", timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden(more, timeout_ms=STATUS_TIMEOUT)

    browser.scroll_into_view(search)
    browser.click('[data-test="transcript-search-clear"]')
    browser.expect_text(position, "showing 50 of 120 turns", timeout_ms=STATUS_TIMEOUT)

    # Oldest first: the turns that Load more has left are now the newer ones.
    browser.expect_enabled('[data-test="transcript-order-toggle"]', timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-order-toggle"]')
    browser.expect_text(more, "Load more (70 newer)", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(position, "showing 50 of 120 turns", timeout_ms=STATUS_TIMEOUT)


_SESSION_269 = "26900000-0000-4000-8000-000000000269"


def _bridge_pid(server: Server, project: str) -> int:
    """Return the ``bridge_pid`` of ``project``'s running bridge, read from the API."""
    with urllib.request.urlopen(server.url + "/api/instances", timeout=10) as res:  # noqa: S310
        rows = json.load(res)
    pids = [r["bridge_pid"] for r in rows if r["project"] == project and r.get("bridge_pid")]
    assert len(pids) == 1, rows
    return pids[0]


def test_bridge_session_row_opens_its_live_transcript(
    browser: AgentBrowser, tracked_session_server: Server, mutable_projects_tree: Path
) -> None:
    """A live session row's Live transcript button opens that session, following it live.

    Backlog TASK-269. Before the session has a transcript, the button opens the list
    with a note that names the session. Once the transcript exists, it opens the
    session itself in the live-tail view, and a turn appended later shows up. The
    claude.ai Open link beside it stays the same.
    """
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    server = tracked_session_server
    gamma = (mutable_projects_tree / "gamma").resolve()
    browser.goto(server.url)
    browser.expect_visible('[data-project="gamma"]')
    open_desktop_launch(browser, "gamma")
    trust_and_start(browser, "gamma")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    # List one session owned by the bridge pid, so reconcile attributes it TRACKED.
    agents = [
        {
            "pid": _bridge_pid(server, "gamma"),
            "cwd": str(gamma),
            "kind": "interactive",
            "state": "running",
            "startedAt": 1735689600000,
            "sessionId": _SESSION_269,
        }
    ]
    (server.state_dir.parent / "agents.json").write_text(json.dumps(agents), encoding="utf-8")

    toggle = 'section.zone-active [data-test="bridge-sessions-toggle"]'
    button = 'section.zone-active [data-test="bridge-session-transcript"]'
    browser.expect_visible(toggle, timeout_ms=STATUS_TIMEOUT)
    browser.click(toggle)
    # The expanded list pushes the rows below it down: wait for it before the click.
    browser.expect_visible(button, timeout_ms=STATUS_TIMEOUT)
    browser.expect_attr(button, "aria-label", "Live transcript of session 26900000")
    browser.expect_attr(
        'section.zone-active [data-test="bridge-session-row"] a[target="_blank"]',
        "href",
        "https://claude.ai/code/" + _SESSION_269,
    )

    # No transcript for this session yet (only an older one): the list opens and says
    # which session it could not find.
    home = server.state_dir.parent / "home"
    _seed_session(home, gamma, "older-269.jsonl")
    modal = '[data-test="transcript-modal"]'
    missing = '[data-test="transcript-jump-missing"]'
    browser.click(button)
    browser.expect_visible(modal)
    browser.expect_text(
        missing,
        "No transcript for session 26900000 in this project yet.",
        timeout_ms=STATUS_TIMEOUT,
    )
    # Picking a listed session spends the note: back on the list, it is gone.
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-session"]')
    browser.expect_visible('[data-test="transcript-back"]', timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-back"]')
    browser.expect_visible('[data-test="transcript-session"]', timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden(missing)
    browser.click(f"{modal} .btn-close")
    browser.expect_hidden(modal)

    # With its transcript on disk, the same button lands on the session in live mode.
    _seed_session(home, gamma, _SESSION_269 + ".jsonl")
    browser.click(button)
    browser.expect_visible('[data-test="transcript-tail-live"]', timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden('[data-test="transcript-jump-missing"]')
    browser.expect_text(modal, "hello from e2e", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(modal, "hi back from the fixture", timeout_ms=STATUS_TIMEOUT)

    # The view follows the session: a turn written after it opened appears.
    transcript = home / ".claude" / "projects" / sanitize_cwd(gamma) / (_SESSION_269 + ".jsonl")
    line = {
        "timestamp": "2026-07-16T00:00:09Z",
        "message": {"role": "user", "content": "tail 269"},
    }
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")
    browser.expect_text(modal, "tail 269", timeout_ms=STATUS_TIMEOUT)


def test_bridge_session_transcript_close_keeps_focus_on_worktree_bridge_row(
    browser: AgentBrowser, tracked_session_server: Server, mutable_projects_tree: Path
) -> None:
    """Closing the viewer after its session ended keeps focus on the bridge row (TASK-269).

    The sessions toggle hides once the last session ends. So when the session that
    opened the viewer ends while it is open, closing the viewer must focus the next shown
    control on the row, never the page body. Since TASK-488 a worktree bridge shows its
    row's Transcript button too, so that is the control.
    """
    server = tracked_session_server
    alpha = (mutable_projects_tree / "alpha").resolve()  # a git repo: worktree spawn offered
    browser.goto(server.url)
    browser.expect_visible('[data-project="alpha"]')
    open_desktop_launch(browser, "alpha")
    browser.click('[data-project="alpha"] [data-test="launch-more-options"]')
    browser.expect_visible("#spawn-alpha")
    browser.select("#spawn-alpha", "worktree")
    trust_and_start(browser, "alpha")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    # One session in a per-session worktree, attributed to the bridge by containment.
    worktree = alpha / ".claude" / "worktrees" / "wt-269"
    worktree.mkdir(parents=True)
    agents_file = server.state_dir.parent / "agents.json"
    agents = [
        {
            "pid": _bridge_pid(server, "alpha"),
            "cwd": str(worktree),
            "kind": "interactive",
            "state": "running",
            "startedAt": 1735689600000,
            "sessionId": _SESSION_269,
        }
    ]
    agents_file.write_text(json.dumps(agents), encoding="utf-8")

    toggle = 'section.zone-active [data-test="bridge-sessions-toggle"]'
    button = 'section.zone-active [data-test="bridge-session-transcript"]'
    browser.expect_visible(toggle, timeout_ms=STATUS_TIMEOUT)
    browser.expect_visible('section.zone-active [data-test="transcript-trigger-session"]')
    browser.click(toggle)
    # The expanded list pushes the rows below it down: wait for it before the click.
    browser.expect_visible(button, timeout_ms=STATUS_TIMEOUT)
    browser.click(button)
    modal = '[data-test="transcript-modal"]'
    browser.expect_visible(modal)
    browser.expect_visible('[data-test="transcript-jump-missing"]', timeout_ms=STATUS_TIMEOUT)

    # The session ends while the viewer is open: its row (and the opener) leave the DOM.
    agents_file.write_text("[]", encoding="utf-8")
    browser.expect_count(button, 0, timeout_ms=STATUS_TIMEOUT)
    browser.expect_hidden(toggle, timeout_ms=STATUS_TIMEOUT)
    browser.click(f"{modal} .btn-close")
    browser.expect_hidden(modal)
    focused = browser.eval_json("[(document.activeElement || {dataset: {}}).dataset.test || null]")
    assert focused == ["transcript-trigger-session"]


def test_worktree_bridge_row_transcript_button_lists_its_worktree_session(
    browser: AgentBrowser, tracked_session_server: Server, mutable_projects_tree: Path
) -> None:
    """A worktree bridge row shows its Transcript button, and it lists the worktree session.

    TASK-488: the button was hidden for worktree bridges because their transcripts once
    were missing from the project-keyed list. The list includes the project's worktrees
    now, so the button shows and opens a list that holds the worktree's transcript.
    """
    server = tracked_session_server
    alpha = (mutable_projects_tree / "alpha").resolve()  # a git repo: worktree spawn offered
    browser.goto(server.url)
    browser.expect_visible('[data-project="alpha"]')
    open_desktop_launch(browser, "alpha")
    browser.click('[data-project="alpha"] [data-test="launch-more-options"]')
    browser.expect_visible("#spawn-alpha")
    browser.select("#spawn-alpha", "worktree")
    trust_and_start(browser, "alpha")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    # A finished worktree session: its transcript lives under the worktree's own dir.
    worktree = alpha / ".claude" / "worktrees" / "wt-488"
    worktree.mkdir(parents=True)
    home = server.state_dir.parent / "home"
    _seed_session(home, worktree, "sess-488.jsonl", record_cwd=True)

    button = 'section.zone-active [data-test="transcript-trigger-session"]'
    browser.expect_visible(button, timeout_ms=STATUS_TIMEOUT)
    browser.click(button)
    modal = '[data-test="transcript-modal"]'
    browser.expect_visible(modal)
    browser.expect_count('[data-test="transcript-session"]', 1, timeout_ms=STATUS_TIMEOUT)
    browser.click('[data-test="transcript-session"]')
    browser.expect_text(modal, "hello from e2e", timeout_ms=STATUS_TIMEOUT)
    browser.expect_text(modal, "hi back from the fixture", timeout_ms=STATUS_TIMEOUT)
