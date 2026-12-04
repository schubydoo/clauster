"""Browser E2E for Continue as Interactive Session on a background agent (TASK-590).

Issue 1958: a fork from the Claude desktop app runs as a background agent, and Claude
Code stops an idle one after about an hour. An ended background row with a recorded
session offers Continue as Interactive Session, which starts a new Interactive Session
(pty) from that conversation with ``--resume <uuid> --fork-session``. A live row does
not offer it. ``bg_agents_server`` seeds one ended and one live job in ``alpha``.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest
from _helpers import (
    BG_ENDED_JOB,
    BG_LIVE_JOB,
    BG_SESSION,
    RECENT_TOGGLE,
    STATUS_TIMEOUT,
    launch_argv_files,
    wait_new_launch_argv,
)

if TYPE_CHECKING:
    from _driver import AgentBrowser

    from .conftest import Server

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(sys.platform == "win32", reason="pty (Interactive Session) is POSIX-only"),
]

_CONTINUE = '[data-test="continue-interactive"]'
_ENDED = f'[data-test="bg-row"][data-job="{BG_ENDED_JOB}"]'
_LIVE = f'[data-test="bg-row"][data-job="{BG_LIVE_JOB}"]'


def test_continue_an_ended_background_agent_as_an_interactive_session(
    browser: AgentBrowser, bg_agents_server: Server
) -> None:
    state_dir = bg_agents_server.state_dir
    browser.goto(bg_agents_server.url)

    # The live agent sits in the Active list: Stop, and no Continue.
    browser.expect_text(f"{_LIVE} button.btn-outline-danger", "Stop", timeout_ms=STATUS_TIMEOUT)
    assert not browser.is_visible(f"{_LIVE} {_CONTINUE}")

    # The ended agent sits in Recent and offers Continue next to Resume.
    browser.click(RECENT_TOGGLE)
    browser.expect_visible(f"{_ENDED} {_CONTINUE}")
    assert browser.is_visible(f"{_ENDED} button.btn-outline-primary")
    assert not browser.is_visible(f"{_LIVE} {_CONTINUE}")

    seen = set(launch_argv_files(state_dir, "alpha"))
    browser.click(f"{_ENDED} {_CONTINUE}")
    argv = wait_new_launch_argv(state_dir, "alpha", seen=seen)
    # The flag form of an Interactive Session, forking the agent's conversation.
    assert "--remote-control" in argv
    assert argv[argv.index("--resume") + 1] == BG_SESSION
    assert "--fork-session" in argv

    # The new session shows as an interactive row; the agent's own row stays ended.
    browser.expect_visible(
        'section.zone-active [data-test="interactive-chip"]', timeout_ms=STATUS_TIMEOUT
    )
    browser.expect_enabled(f"{_ENDED} {_CONTINUE}", timeout_ms=STATUS_TIMEOUT)
