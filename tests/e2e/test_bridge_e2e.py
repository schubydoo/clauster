"""Browser E2E for the bridge-spawn flows (trust-on-start, lifecycle, spawn options).

The second slice of the automated browser suite (the first, ``test_smoke_e2e``,
covered the non-bridge flows). These drive a real headless Chromium against a
clauster whose ``claude`` binary is the fake bridge in ``tests/fixtures/fake_claude``
— so an actual bridge subprocess is spawned, reaches RUNNING, and is stopped, all
through the dashboard UI. See ``tests/E2E_CHECKLIST.md`` for the full manual list;
these port the **Start / Stop**, **Trust-on-Start**, and **Spawn controls** rows.

These cover the *standard* (subcommand) mode plus the gated **pty true-resume**
lifecycle (a real PTY keeper subprocess + the ``--continue`` resume signal). The
pty Resume *content* check — that the prior conversation is actually restored —
stays manual, since the fake bridge has no conversation to restore.

Two-zone DOM: launching is the per-project "Run Claude here" popover (mode
``desktop`` routes to the bridge spawn); a running/stopped bridge surfaces in the
Active-sessions zone, with stopped bridges in the collapsed "Recent / resumable"
group.
"""

from __future__ import annotations

import json
import sys
import time
from typing import TYPE_CHECKING

import pytest
from _helpers import (
    RECENT_TOGGLE,
    RESUME_BUTTON,
    STATUS_TIMEOUT,
    STOP_BUTTON,
    click_run,
    launch_argv_files,
    open_desktop_launch,
    read_launch_argv,
    trust_and_start,
)

if TYPE_CHECKING:
    from pathlib import Path

    from _driver import AgentBrowser

    from .conftest import Server

pytestmark = pytest.mark.e2e


def test_trust_on_start_starts_then_stops_bridge(
    browser: AgentBrowser, bridge_server: Server
) -> None:
    """An untrusted project: Run prompts for trust (gated on the checkbox), then
    trusts in place and spawns a running bridge; Stop ends it and leaves it resumable."""
    browser.goto(bridge_server.url)
    browser.expect_visible('[data-project="gamma"]')

    # Untrusted: the green "trusted" shield by the name is hidden (the <use> stays in
    # the DOM, gated by x-show/x-cloak), and Run opens the trust prompt rather than
    # spawning.
    trusted_shield = '[data-project="gamma"] svg[aria-label="Directory trusted"]'
    browser.expect_hidden(trusted_shield)

    open_desktop_launch(browser, "gamma")
    trust_and_start(browser, "gamma")

    # Trusted in place (green shield appears) and the bridge reaches RUNNING with a
    # session deep link in the Active zone — no full-page reload.
    browser.expect_visible(trusted_shield)
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)
    # The "desktop" mode badge confirms this is the bridge row (not another session type).
    # .mode-badge uppercases its text via CSS, so get_text() reports "DESKTOP" — assert
    # case-insensitively (mirrors test_observability_e2e). The "Running" wait above already
    # gated on the row being rendered and the static badge stamps with it, so a one-shot
    # read is race-free — the prior timeout-bump "de-flake" never matched at all.
    assert "desktop" in browser.get_text("section.zone-active").lower()
    browser.expect_role_visible("link", "Open in Claude")
    stop_btn = STOP_BUTTON
    browser.expect_visible(stop_btn)

    # Stop ends the bridge. A stopped standard bridge keeps its environment, so it
    # moves to "Recent / resumable" and offers Resume (not a fresh Start).
    browser.click(stop_btn)
    browser.expect_hidden(stop_btn, timeout_ms=STATUS_TIMEOUT)
    # The Recent group is collapsed; expand it by its toggle (its text carries the count).
    browser.expect_visible(RECENT_TOGGLE, timeout_ms=STATUS_TIMEOUT)
    browser.click(RECENT_TOGGLE)
    browser.expect_text("section.zone-active", "Stopped", timeout_ms=STATUS_TIMEOUT)
    browser.expect_visible(RESUME_BUTTON)
    browser.expect_role_visible("button", "Resume")


# TASK-580: hold the response of gamma's trust POST in the page until `__releaseTrust()`
# runs, and count every spawn POST. The request itself goes out at once, so the server
# trusts the directory while the page still waits: the window in which an operator can
# cancel a Trust & start that is already running.
_HOLD_TRUST_POST = """(() => {
  window.__spawnPosts = 0;
  window.__trustHold = new Promise(r => { window.__releaseTrust = r; });
  const real = window.fetch;
  window.fetch = function (url, opts) {
    const post = !!opts && opts.method === "POST";
    if (post && String(url).endsWith("/api/instances")) window.__spawnPosts += 1;
    const p = real.apply(this, arguments);
    const isTrust = post && String(url).endsWith("/api/projects/gamma/trust");
    return isTrust ? window.__trustHold.then(() => p) : p;
  };
  return true;
})()"""

_GAMMA_TRUST = '[data-project="gamma"] [data-test="trust-confirm"]'
_GAMMA_TRUST_START = f"{_GAMMA_TRUST} button.btn-warning"
_GAMMA_POP = '[data-project="gamma"] .launch-pop'
_GAMMA_SHIELD = '[data-project="gamma"] svg[aria-label="Directory trusted"]'


def _start_held_trust(browser: AgentBrowser, server: Server) -> None:
    """Open gamma's trust gate and click Trust & start with the trust response held."""
    browser.goto(server.url)
    browser.expect_visible('[data-project="gamma"]')
    open_desktop_launch(browser, "gamma")
    click_run(browser, "gamma", expect_close=False)  # untrusted: the gate opens
    browser.expect_visible(_GAMMA_TRUST_START)
    assert browser.eval_json(_HOLD_TRUST_POST) is True
    browser.check(f'{_GAMMA_TRUST} input[type="checkbox"]')
    browser.click(_GAMMA_TRUST_START)
    # The trust request is in flight: the button shows its spinner and stays disabled.
    browser.expect_visible(f"{_GAMMA_TRUST_START} .spinner-border")
    browser.expect_disabled(_GAMMA_TRUST_START)


def _release_trust_and_assert_no_spawn(browser: AgentBrowser, server: Server) -> None:
    """Let the held trust response through, then show that no bridge starts."""
    browser.eval_json("(() => { window.__releaseTrust(); return true; })()")
    # The trust itself went through (the POST was already sent), so the shield shows.
    # The shield can also come from a dashboard refresh, so it does not prove that the
    # cancelled flow resumed: the spawn-POST watch below does that work.
    browser.expect_visible(_GAMMA_SHIELD, timeout_ms=STATUS_TIMEOUT)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        assert browser.eval_json("window.__spawnPosts") == 0, "a cancelled launch spawned"
        time.sleep(0.2)
    assert launch_argv_files(server.state_dir, "gamma") == []
    browser.expect_hidden(STOP_BUTTON)


@pytest.mark.parametrize("how", ["cancel-button", "escape", "run-toggle"])
def test_cancel_during_trust_and_start_never_spawns(
    browser: AgentBrowser, bridge_server: Server, how: str
) -> None:
    """A cancel while Trust & start runs stops the launch: no bridge ever starts.

    TASK-580: Cancel stays enabled while the trust POST is in flight, and Escape or the
    "Run Claude here" toggle closes the popover. The old code started the bridge once
    that POST returned, so a cancelled launch still spawned. A later Run still launches.
    """
    _start_held_trust(browser, bridge_server)
    if how == "cancel-button":
        browser.click(f"{_GAMMA_TRUST} button.btn-ghost-secondary")
    elif how == "run-toggle":
        browser.click('[data-project="gamma"] [data-test="run-launch"]')
    else:
        browser.eval_json(
            "(() => { window.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));"
            " return true; })()"
        )
    browser.expect_hidden(_GAMMA_POP)
    _release_trust_and_assert_no_spawn(browser, bridge_server)

    # The cancel did not break the next launch: the directory is trusted now, so Run
    # starts the bridge with no gate.
    open_desktop_launch(browser, "gamma")
    click_run(browser, "gamma")
    browser.expect_visible(STOP_BUTTON, timeout_ms=STATUS_TIMEOUT)
    assert browser.eval_json("window.__spawnPosts") == 1


def test_cancel_then_reopen_during_trust_keeps_the_new_gate(
    browser: AgentBrowser, bridge_server: Server
) -> None:
    """A cancelled Trust & start that returns late neither spawns nor closes a new gate.

    The operator cancels, then clicks Run again while the first trust POST still runs,
    so a second gate opens. The first flow must not start a bridge or close that gate.
    """
    _start_held_trust(browser, bridge_server)
    browser.click(f"{_GAMMA_TRUST} button.btn-ghost-secondary")
    browser.expect_hidden(_GAMMA_POP)
    open_desktop_launch(browser, "gamma")
    click_run(browser, "gamma", expect_close=False)
    browser.expect_visible(_GAMMA_TRUST)

    _release_trust_and_assert_no_spawn(browser, bridge_server)
    browser.expect_visible(_GAMMA_TRUST)  # the new gate is still open

    # The new gate still works: tick, Trust & start, and the bridge starts.
    browser.check(f'{_GAMMA_TRUST} input[type="checkbox"]')
    browser.click(_GAMMA_TRUST_START)
    browser.expect_visible(STOP_BUTTON, timeout_ms=STATUS_TIMEOUT)
    assert browser.eval_json("window.__spawnPosts") == 1


# Reads the running row's metrics chip, the description the row points at, and every
# element in the row a Tab press can reach.
_METRICS_A11Y = (
    "(() => {"
    "  const chip = document.querySelector('[data-test=\"metrics-chip\"]');"
    "  const row = chip.closest('.sess-row');"
    "  const id = row.getAttribute('aria-describedby');"
    "  const desc = id ? document.getElementById(id) : null;"
    "  const box = desc ? desc.getBoundingClientRect() : null;"
    "  const stops = [...row.querySelectorAll('*')]"
    "    .filter(e => e.tabIndex >= 0 && e.offsetParent !== null);"
    "  return {"
    "    id: id,"
    "    inRow: !!desc && row.contains(desc),"
    "    text: desc ? desc.textContent : '',"
    "    title: chip.getAttribute('title'),"
    "    width: box ? box.width : -1,"
    "    rendered: !!desc && getComputedStyle(desc).display !== 'none'"
    "      && !desc.closest('[aria-hidden=\"true\"]'),"
    "    stopTags: stops.map(e => e.tagName),"
    "    chipOrDescIsStop: stops.includes(chip) || stops.includes(desc),"
    "  };"
    "})()"
)


def test_metrics_chip_is_described_without_a_tab_stop(
    browser: AgentBrowser, bridge_server: Server
) -> None:
    """The metrics chip's explanation reaches assistive tech, adds no tab stop, and has a
    visible legend in the help panel for touch users (#1306)."""
    browser.goto(bridge_server.url)
    browser.expect_visible('[data-project="gamma"]')
    open_desktop_launch(browser, "gamma")
    trust_and_start(browser, "gamma")
    browser.expect_visible(STOP_BUTTON, timeout_ms=STATUS_TIMEOUT)
    # The chip shows on the metrics poll (4 s), after the row reaches Running.
    browser.expect_visible('[data-test="metrics-chip"]', timeout_ms=STATUS_TIMEOUT)

    got = browser.eval_json(_METRICS_A11Y)
    assert got["id"], got  # the running row names a description
    assert got["inRow"], got  # ...and it is THIS row's own hidden text
    assert got["text"].startswith("Live usage of the bridge process tree"), got
    assert got["text"] == got["title"], got  # same sentence the mouse tooltip shows
    assert got["width"] <= 1, got  # visually hidden, not on screen
    assert got["rendered"], got  # ...but still in the reading order a screen reader walks
    assert not got["chipOrDescIsStop"], got  # no new tab stop
    assert set(got["stopTags"]) <= {"A", "BUTTON"}, got  # only the row's real controls

    # Touch and sighted keyboard users: the legend is visible in the help panel.
    browser.click('[data-test="help-trigger"]')
    browser.expect_visible('[data-test="help-metrics-legend"]')


def test_spawn_options_pass_through_to_bridge_argv(
    browser: AgentBrowser, bridge_server: Server
) -> None:
    """The "More options" panel exposes spawn-mode / Mode pickers (and Permissions), and
    the chosen spawn + permission values reach the spawned bridge's argv."""
    browser.goto(bridge_server.url)
    # alpha is a git repo, so the worktree spawn option and the (POSIX-only) Mode
    # picker both render.
    browser.expect_visible('[data-project="alpha"]')

    open_desktop_launch(browser, "alpha")
    # Permissions live in the popover; the spawn + Mode pickers sit behind the
    # "More options" disclosure.
    browser.select("#perm-alpha", "plan")
    browser.click('[data-project="alpha"] [data-test="launch-more-options"]')
    browser.expect_visible("#spawn-alpha")
    browser.expect_visible("#resume-alpha")
    # Mode picker (standard / pty) is POSIX-only; the E2E host is Linux.
    browser.expect_count("#resume-alpha option", 2)
    browser.select("#spawn-alpha", "session")

    # Trust + start, then verify the picked options reached the bridge argv.
    trust_and_start(browser, "alpha")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    argv = read_launch_argv(bridge_server.state_dir, "alpha")
    assert argv[argv.index("--spawn") + 1] == "session"
    assert argv[argv.index("--permission-mode") + 1] == "plan"


@pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")
def test_pty_mode_start_then_resume_adds_continue(
    browser: AgentBrowser, bridge_server_pty: Server
) -> None:
    """In pty (true-resume) mode the bridge comes up under a PTY keeper; the fresh
    Start carries no ``--continue`` while Resume, after a Stop, re-spawns the flag form
    WITH ``--continue`` (the resume signal)."""
    browser.goto(bridge_server_pty.url)
    browser.expect_visible('[data-project="gamma"]')

    # Trust-on-start (same gate as standard mode), then the pty bridge reaches RUNNING.
    open_desktop_launch(browser, "gamma")
    trust_and_start(browser, "gamma")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    # The fresh start uses the flag form (not the subcommand) and no --continue.
    start_argv = read_launch_argv(bridge_server_pty.state_dir, "gamma")
    assert "--remote-control" in start_argv  # the flag form...
    assert "remote-control" not in start_argv  # ...never the subcommand form
    assert "--continue" not in start_argv

    # Stop leaves a resumable pty bridge in Recent; Resume re-spawns the flag form with
    # --continue.
    browser.click(STOP_BUTTON)
    browser.expect_visible(RECENT_TOGGLE, timeout_ms=STATUS_TIMEOUT)
    browser.click(RECENT_TOGGLE)
    browser.expect_text("section.zone-active", "Stopped", timeout_ms=STATUS_TIMEOUT)
    resume = RESUME_BUTTON
    browser.expect_visible(resume)
    browser.click(resume)
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    resume_argv = read_launch_argv(bridge_server_pty.state_dir, "gamma")
    assert "--remote-control" in resume_argv  # resume stays on the flag form...
    assert "remote-control" not in resume_argv  # ...never the subcommand form
    assert "--continue" in resume_argv  # true-resume restores the prior session


@pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")
def test_pty_resume_picker_forks_past_conversation(
    browser: AgentBrowser, bridge_server_pty: Server, mutable_projects_tree: Path
) -> None:
    """#303: picking a past conversation forks it into the NEW session's argv.

    Seeds one ended conversation transcript under the server's isolated HOME, picks
    it in the launch popover's Conversation select (More options, pty-gated — this
    server defaults to pty mode), and asserts the spawned bridge argv carries
    ``--resume <uuid> --fork-session`` and NOT ``--continue`` (fork ≠ revive).
    """
    from clauster.pointers import sanitize_cwd  # pure cwd→dirname mapping

    uuid = "12345678-1234-4321-8765-1234567890ab"
    gamma = (mutable_projects_tree / "gamma").resolve()
    tdir = (
        bridge_server_pty.state_dir.parent / "home" / ".claude" / "projects" / sanitize_cwd(gamma)
    )
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{uuid}.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-07-16T00:00:00Z",
                "message": {"role": "user", "content": "pick me for the fork"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    browser.goto(bridge_server_pty.url)
    browser.expect_visible('[data-project="gamma"]')
    open_desktop_launch(browser, "gamma")
    browser.click('[data-project="gamma"] [data-test="launch-more-options"]')
    picker = '[data-project="gamma"] [data-test="resume-session-picker"]'
    browser.expect_visible(picker)
    # "New conversation" + the seeded session (loaded on popover open).
    browser.expect_count(f"{picker} option", 2, timeout_ms=STATUS_TIMEOUT)
    browser.select(picker, uuid)
    trust_and_start(browser, "gamma")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    argv = read_launch_argv(bridge_server_pty.state_dir, "gamma")
    assert argv[argv.index("--resume") + 1] == uuid
    assert "--fork-session" in argv
    assert "--continue" not in argv  # a fork is not a revive


# The rendered grid's offsets inside the live-terminal host's content box, in CSS px.
# getBoundingClientRect reflects the fit transform, so a scaled grid reports its scaled size.
_PTY_GRID_GEOMETRY_JS = """(() => {
  const h = document.querySelector('[data-test="pty-screen-host"]');
  const x = h && h.querySelector(".xterm");
  const s = h && h.querySelector(".xterm-screen");
  if (!x || !s || !s.offsetWidth) return null;
  const hr = h.getBoundingClientRect(), xr = x.getBoundingClientRect();
  const cs = getComputedStyle(h);
  return {
    left: xr.left - hr.left - parseFloat(cs.paddingLeft),
    right: hr.right - parseFloat(cs.paddingRight) - xr.right,
    bottom: hr.bottom - parseFloat(cs.paddingBottom) - xr.bottom,
    scaled: x.style.transform !== "",
  };
})()"""


def _wait_for_grid(browser: AgentBrowser, accept) -> dict:
    """Poll the live-terminal grid geometry until ``accept(geometry)`` holds; return it."""
    deadline = time.monotonic() + STATUS_TIMEOUT / 1000
    geo = None
    while time.monotonic() < deadline:
        geo = browser.eval_json(_PTY_GRID_GEOMETRY_JS)
        if geo and accept(geo):
            return geo
        time.sleep(0.2)
    raise AssertionError(f"live-terminal grid geometry never settled: last={geo!r}")


@pytest.mark.skipif(sys.platform == "win32", reason="pty mode is POSIX-only")
def test_live_terminal_grid_is_centered_when_host_is_wider(
    browser: AgentBrowser, bridge_server_pty_screen: Server
) -> None:
    """TASK-270: at scale=1 the fixed 120x40 grid sits centered in a wider host (balanced
    left/right margins, no dead space below), and a narrow viewport still shrinks it to fit
    from the host's left edge (#641), with the re-fit following each viewport resize."""
    browser.goto(bridge_server_pty_screen.url)
    browser.expect_visible('[data-project="gamma"]')
    open_desktop_launch(browser, "gamma")
    trust_and_start(browser, "gamma")
    browser.expect_text("section.zone-active", "Running", timeout_ms=STATUS_TIMEOUT)

    browser.set_viewport(1920, 2000)
    browser.click('section.zone-active [data-test="pty-screen-toggle"]')
    browser.expect_visible('[data-test="pty-screen-host"]', timeout_ms=STATUS_TIMEOUT)

    # Wide: unscaled, centered with real spare width on both sides, and the host hugs the
    # grid height (#673), so nothing is left over below it either.
    wide = _wait_for_grid(browser, lambda g: not g["scaled"] and g["left"] > 10)
    assert abs(wide["left"] - wide["right"]) <= 1, wide
    assert abs(wide["bottom"]) <= 1, wide

    # Narrow: the grid no longer fits, so the shrink-to-fit transform applies. The auto
    # margins resolve to 0, so the scaled grid starts at the host's left edge and fits.
    browser.set_viewport(640, 2000)
    narrow = _wait_for_grid(browser, lambda g: g["scaled"])
    assert abs(narrow["left"]) <= 1, narrow
    assert narrow["right"] >= -1, narrow
    assert abs(narrow["bottom"]) <= 1, narrow

    # Back to wide: the re-fit drops the transform and the grid is centered again.
    browser.set_viewport(1920, 2000)
    again = _wait_for_grid(browser, lambda g: not g["scaled"] and g["left"] > 10)
    assert abs(again["left"] - again["right"]) <= 1, again


def test_background_launch_option_labeled_and_reveals_subfields(
    browser: AgentBrowser, open_server: str
) -> None:
    """The detached/background launch mode reads "Background" (UX-04, #567) and choosing
    it reveals its sub-fields — no spawn, so a read-only server is enough.

    Guards the rename's only surface with no other test: the launch picker. The radio's
    internal value stays ``detached`` (the routing token), only the visible label moved
    Fire-and-forget → Background, and the ``lmode === 'detached'`` sub-UI (the claude.ai
    opt-in + the optional first-prompt box) gates on that unchanged token.
    """
    browser.goto(open_server)
    browser.expect_visible('[data-project="alpha"]')

    # Open the per-project launch popover.
    browser.click('[data-project="alpha"] [data-test="run-launch"]')
    browser.expect_visible('[data-project="alpha"] .launch-pop')

    # The picker offers the mode under the unchanged internal value "detached".
    bg_radio = '[data-project="alpha"] input[name="lm-alpha"][value="detached"]'
    browser.expect_visible(bg_radio)

    # Default mode is desktop, so the detached sub-fields start hidden.
    first_prompt = "#lprompt-alpha"
    cloud_optin = '[data-project="alpha"] [data-test="launch-cloud-optin"]'
    browser.expect_hidden(first_prompt)

    # Selecting it marks its option (.is-sel) and reveals the sub-fields. Assert the
    # SELECTED option's own label reads "Background" (not just that the word appears
    # somewhere in the popover), so a future relabel of *this* option is caught.
    browser.check(bg_radio)
    selected_label = '[data-project="alpha"] label.launch-opt.is-sel .fw-medium'
    browser.expect_text(selected_label, "Background")
    browser.expect_visible(first_prompt)
    browser.expect_visible(cloud_optin)
