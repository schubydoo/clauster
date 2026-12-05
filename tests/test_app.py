from __future__ import annotations

import re
import sys

import pytest
from fastapi.testclient import TestClient

from clauster import app as app_mod
from clauster.app import create_app
from clauster.config import load_config


def _client(write_config) -> TestClient:
    config = load_config(write_config())
    return TestClient(create_app(config))


def test_healthz(write_config):
    # write_config defaults the binary to the fake stub, so the #838 login probe
    # never invokes the real `claude auth status` (this host may run a live account).
    client = _client(write_config)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "instances_running" in body
    # #838: auth is off in this fixture, so the authenticated branch (and its
    # login-status fields) is exercised here. The first read is the neutral cold-start
    # value; wait for the single background probe to land, then re-read for the real
    # result (the fake stub reports logged-in via claude.ai by default).
    assert body["claude_login_ok"] is True  # cold-start neutral (quiet)
    client.app.state.login_status_cache.wait_for_pending_refresh()
    warm = client.get("/healthz").json()
    assert warm["claude_login_ok"] is True
    assert warm["claude_login_method"] == "claude.ai"
    assert "claude_login_expires_at" in warm


def test_dashboard_ships_claude_login_indicator(write_config):
    # #838: the header pill markup + its poll wiring ship, gated on a response with
    # the login field ("known") and only shown while logged out/expired.
    page = _client(write_config).get("/").text
    assert 'x-show="claudeLogin.known && !claudeLogin.ok"' in page
    assert "claude not logged in" in page
    # The badge polls the dedicated cache-only endpoint on its OWN path (loadLoginStatus)
    # + own interval — NOT the core refresh() Promise.all, and NOT /healthz (which runs
    # `claude --version`). So the badge poll never spawns a subprocess and never delays
    # the primary instances/sessions/agents poll.
    assert "async loadLoginStatus()" in page
    assert 'fetch(ROOT + "/api/login-status")' in page
    assert "setInterval(() => this.loadLoginStatus(), 4000)" in page
    assert page.count('fetch(ROOT + "/api/login-status")') == 1
    # The badge must NOT hit /healthz at all. The only /healthz fetch left in the script
    # is the #663 restart-reload poll (cache-busted "?_="); the bare `fetch(ROOT +
    # "/healthz")` must appear ZERO times now that the badge moved off it.
    assert page.count('fetch(ROOT + "/healthz")') == 0
    assert 'fetch(ROOT + "/healthz?_="' in page  # #663 restart poll untouched


def test_api_projects(write_config):
    client = _client(write_config)
    resp = client.get("/api/projects")
    assert resp.status_code == 200
    names = [p["name"] for p in resp.json()]
    assert names == ["alpha", "beta", "gamma"]


def test_dashboard_renders(write_config):
    client = _client(write_config)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Clauster" in resp.text
    assert "alpha" in resp.text


def test_rendered_html_is_not_cacheable(write_config):
    # Every _render'd page carries a per-request CSP nonce and live session state, so it
    # must be no-store: a cached/bfcached copy would replay a stale nonce and could survive
    # a deploy/hot-swap as an outdated render. The dashboard and the HTML 404 both apply.
    client = _client(write_config)
    assert client.get("/").headers["cache-control"] == "no-store"
    missing = client.get("/no-such-page", headers={"accept": "text/html"})
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"


def test_dashboard_phone_overflow_fixes_present(write_config):
    # #1159: on a phone, session action clusters must WRAP (not scroll the page sideways) and
    # the launch popover must be viewport-pinned + height-bounded below the sm breakpoint (not
    # clip off the left edge, and not leak the fixed positioning to desktop). Assert against the
    # APPLIED CSS (_inline_css strips comments, #1097) so a commented-out rule can't pass, and
    # scope the popover fix to the media query so moving it OUT (which would break desktop) or
    # commenting it can't stay green.
    css = _inline_css(_client(write_config).get("/").text)
    # Part 1: session action clusters wrap instead of overflowing the page sideways.
    assert ".sess-row .ms-auto.d-flex.gap-1 { flex-wrap: wrap; min-width: 0; }" in css
    # Part 2: the launch popover is `position: fixed` + `max-height`/`overflow-y` bounded, and
    # that rule lives INSIDE the phone media query — the regex fails if it's moved out of it.
    # `[^}]` (not `.*?`) so no `}` is crossed: the bridge from `@media {` to `.launch-pop {`
    # proves the media block hasn't closed, and the rule closes on its OWN brace — else a rule
    # moved out of the query would still match a `}}` downstream (e.g. prefers-reduced-motion).
    assert re.search(
        r"@media \(max-width: 575\.98px\) \{[^}]*?"
        r"\.launch-pop \{ position: fixed;[^}]*?"
        r"max-height: calc\(100dvh - 1rem\); overflow-y: auto;[^}]*\}",
        css,
    ), "launch-pop must be position:fixed + height-bounded INSIDE the sm-breakpoint media query"


def test_dashboard_error_bridge_stays_visible_with_detail(write_config):
    # #1149: an ERROR-status bridge is neither running nor resumable-stopped, so it used to
    # render in no dashboard zone and vanish with its error_detail. endedBridges() now treats
    # error as ended (parity with endedHosted), and the Recent-zone card surfaces its
    # error_detail. Both are client-side Alpine, so assert the wiring in the rendered page.
    html = _client(write_config).get("/").text
    assert 'i.status === "error"' in html  # endedBridges() includes error rows
    assert 'data-test="bridge-error-detail"' in html
    assert 'x-show="endReasonOf(i.rk)"' in html
    # TASK-608: a startup death that ended crashed or interrupted shows its reason too.
    assert '["error", "crashed", "interrupted"].includes(this.displayStatus(key))' in html


def test_dashboard_non_credential_inputs_opt_out_of_autofill(write_config):
    # #1036: EVERY non-password dashboard input/textarea opts out of password-manager autofill,
    # and no credential field does — audited per field, not just page-wide.
    from conftest import audit_autofill

    html = _client(write_config).get("/").text
    missing, pw_optout = audit_autofill(html)
    assert not missing, f"non-credential inputs missing the opt-out: {missing}"
    assert not pw_optout, f"password inputs wrongly opted out of autofill: {pw_optout}"
    # ...and the full per-vendor set is present (not just data-lpignore).
    for attr in ("data-1p-ignore", "data-bwignore", 'data-form-type="other"'):
        assert attr in html


def test_optout_inputs_declare_an_explicit_type(write_config):
    # #1094: the opt-out attributes are NOT enough on their own — a manager that classifies
    # fields by heuristic can skip the `data-lpignore` check on an input with no `type`.
    # Observed live: the launch popover's First prompt and custom session name were the only
    # two opt-out inputs in the templates without an explicit type, and were the only two
    # LastPass still filled. Everything with `type="text"` was left alone.
    #
    # A filled *prompt* box is worse than a filled config row: whatever lands there is sent
    # to Claude as the session's opening instruction, so a silently injected credential ends
    # up in a transcript.
    from html.parser import HTMLParser

    class _Untyped(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.bad: list[dict] = []

        def handle_starttag(self, tag: str, attrs: list) -> None:
            if tag != "input":
                return
            d = {k: v for k, v in attrs}
            # `textarea` has no `type`, so this applies to `input` only. `type=""` counts
            # as missing: HTML invalid-value-defaults it to Text exactly like an absent
            # attribute, so a heuristic manager sees the same undeclared field.
            if "data-lpignore" in d and not d.get("type"):
                self.bad.append(d)

    p = _Untyped()
    p.feed(_client(write_config).get("/").text)
    assert not p.bad, f"autofill-opt-out inputs missing an explicit type: {p.bad}"


def _inline_style_blocks(html: str) -> list[str]:
    """Return the page's inline ``<style>`` element bodies.

    Parsed rather than regexed: the template mentions a literal ``<style>`` inside a **JS
    comment** in the head script, which any ``<style[^>]*>`` pattern happily matches — so a
    regex hands back a slab of JavaScript as though it were CSS. ``HTMLParser`` puts
    ``<script>`` content in CDATA mode, so it yields only the true style elements.
    """
    from html.parser import HTMLParser

    class _Styles(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.blocks: list[str] = []
            self._in_style = False

        def handle_starttag(self, tag: str, attrs: list) -> None:
            self._in_style = tag == "style"

        def handle_endtag(self, tag: str) -> None:
            if tag == "style":
                self._in_style = False

        def handle_data(self, data: str) -> None:
            if self._in_style:
                self.blocks.append(data)

    parser = _Styles()
    parser.feed(html)
    return parser.blocks


def _inline_css(html: str) -> str:
    """Return the page's inline CSS with paired comments stripped.

    Stripping comments is what makes a caller's assertion mean "the browser will apply
    this", not merely "these characters appear somewhere in the response" — a rule that
    is commented out, or one stranded after an unbalanced ``*/``, must not satisfy a
    style guard (#1097).
    """
    return re.sub(r"/\*.*?\*/", "", "\n".join(_inline_style_blocks(html)), flags=re.S)


def test_popover_consent_gates_stack_their_children(write_config):
    # #1097 (regression of #747): every consent gate in the launch popover is a Tabler
    # `.alert`, and Tabler ships `.alert { display: flex; flex-direction: row }`. Without an
    # explicit override each gate's children — explanation, checkbox/input, action row — lay
    # out SIDE BY SIDE and collapse to a fraction of the 360px popover (measured live: the
    # MCP gate's explanation at 74px, the trust gate's at ~110px, ~2.4 words per line).
    #
    # That text is what tells the operator that trusting a directory lets Claude execute code
    # in it, so these are security-consent surfaces, not decoration.
    #
    # This guard exists because the FIRST attempt at the fix shipped a stray `*/` above the
    # rule, which made the CSS parser discard the whole thing — and a substring-matching
    # version of this test passed anyway. So: strip comments first, then require the rule to
    # survive with a CLEAN prelude. Both checks fail on that broken tree.
    css = _inline_css(_client(write_config).get("/").text)

    marker = ".launch-pop .alert {"
    start = css.find(marker)
    assert start != -1, (
        "the `.launch-pop .alert` rule is gone from the surviving CSS — renamed, or "
        "swallowed by an unbalanced comment?"
    )

    # Everything between the previous rule's `}` and this selector must be whitespace. Prose
    # stranded there (the #1097 defect) becomes part of this rule's selector list, and an
    # invalid selector list makes the browser drop the entire rule.
    prelude = css[css.rfind("}", 0, start) + 1 : start]
    assert not prelude.strip(), (
        "text stranded before `.launch-pop .alert` becomes part of its selector list, so "
        f"the browser discards the rule (#1097). Found: {prelude.strip()[:120]!r}"
    )

    body = css[start + len(marker) : css.index("}", start)]
    assert "display: block" in body, (
        "the popover's consent gates must stack their children; otherwise Tabler's flex-row "
        f"`.alert` squeezes the explanation to ~2 words/line (#1097). Body: {body.strip()!r}"
    )
    # The #747 half of the fix lives in the same rule: without it these gates fall back to
    # Tabler's padding nested inside the popover card's own p-2. The stray-`*/` defect took
    # BOTH declarations down together, so guard both or the regression is only half-caught.
    assert "padding:" in body, (
        f"the consent gates lost their single-source padding (#747). Body: {body.strip()!r}"
    )


def test_dashboard_inline_css_comments_are_balanced(write_config):
    # The #1097 defect was a stray `*/` that terminated a comment early, turning the prose
    # after it into CSS token soup and silently killing the next rule. Nothing else catches
    # that: the page still renders, most rules still apply, and a substring-matching guard
    # stays green. Assert the delimiters pair up across the whole inline stylesheet so this
    # class of bug fails loudly wherever it recurs, not just at the one rule we fixed.
    # Scanned the way CSS actually tokenises, NOT with a nesting depth counter: CSS comments
    # do not nest, so `/* mind the /* token */` is one valid comment that a counter would
    # report as unterminated. Getting that wrong would break the build for the next person who
    # documents this very bug class inside a comment.
    #
    # Caveat, deliberate: without a real tokeniser a `*/` inside a string or url() would read
    # as stray. None exists today, and the alternative is vendoring a CSS parser for one guard.
    for i, block in enumerate(_inline_style_blocks(_client(write_config).get("/").text)):
        pos = 0
        while True:
            opened = block.find("/*", pos)
            stray = block.find("*/", pos)
            # Check the GAP before the next comment, not just the tail. A stray `*/` that
            # happens to sit before a later, well-formed comment is exactly the #1097 shape,
            # and scanning comment-to-comment would step straight over it.
            assert stray == -1 or (opened != -1 and opened < stray), (
                f"<style> block {i}: `*/` at offset {stray} closes a comment that was never "
                "opened, so the text before it is parsed as CSS and the following rule is "
                "discarded (#1097)"
            )
            if opened == -1:
                break
            closed = block.find("*/", opened + 2)
            assert closed != -1, (
                f"<style> block {i}: unterminated `/*` at offset {opened} — the rest of the "
                "stylesheet is swallowed as comment text"
            )
            pos = closed + 2


def test_live_terminal_button_and_xterm_gated_on_pty_screen_flag(write_config, monkeypatch):
    # #534 S5 / #904: the per-bridge "Live terminal" control + the xterm.js assets render ONLY
    # when the (default-off) claude.pty_screen_enabled tap is on AND the optional `pty` extra
    # (pyte) is present. The button is further gated client-side on i.resume_mode === 'pty'.
    monkeypatch.setattr("clauster.deps.probe", lambda entry: True)  # pretend pyte installed
    on = TestClient(create_app(load_config(write_config("claude:\n  pty_screen_enabled: true\n"))))
    body = on.get("/").text
    assert "/static/vendor/xterm/js/xterm.js" in body
    assert "togglePtyScreen(i.rk)" in body  # the button @click (Jinja-gated, not the JS method)
    assert "i.resume_mode === 'pty'" in body
    assert "#ic-terminal" in body

    off = TestClient(create_app(load_config(write_config())))  # default: flag off
    body_off = off.get("/").text
    assert "/static/vendor/xterm/js/xterm.js" not in body_off
    assert "togglePtyScreen(i.rk)" not in body_off


def test_live_terminal_greyed_when_pty_extra_missing(write_config, monkeypatch):
    # #904: tap ON but the optional `pty` extra (pyte) is ABSENT — the control must not vanish
    # silently. It renders greyed + disabled with a static install hint, and neither the
    # functional @click button nor the xterm.js assets (which would be dead weight) are shipped.
    monkeypatch.setattr("clauster.deps.probe", lambda entry: False)  # pyte not importable
    client = TestClient(
        create_app(load_config(write_config("claude:\n  pty_screen_enabled: true\n")))
    )
    body = client.get("/").text
    # Greyed control ships: disabled button + the static hint prose (no Alpine reactivity).
    assert "requires the <code>pty</code> extra" in body
    assert "pip install &#39;clauster[pty]&#39;" in body  # environment-correct hint, autoescaped
    # The functional live-view surface stays out: no toggle @click button, no xterm.js.
    assert "togglePtyScreen(i.rk)" not in body
    assert "/static/vendor/xterm/js/xterm.js" not in body


def test_live_terminal_hint_names_deps_command_when_frozen(write_config, monkeypatch):
    # #904 slice 2b: the frozen binary now bundles pip and installs the pty extra via the managed
    # `clauster deps install pty` command, so the greyed hint reads as a real "run <command>"
    # (same framing as the pip form off-binary), not the old prose docs pointer.
    monkeypatch.setattr("clauster.deps.probe", lambda entry: False)
    monkeypatch.setattr("clauster.deps.is_frozen", lambda: True)
    client = TestClient(
        create_app(load_config(write_config("claude:\n  pty_screen_enabled: true\n")))
    )
    body = client.get("/").text
    assert "requires the <code>pty</code> extra" in body  # still names the extra
    assert "run <code>clauster deps install pty</code>" in body  # runnable managed command
    assert "not bundled in the standalone binary" not in body  # the old prose pointer is gone
    assert "pip install" not in body  # the dead-end pip form is still never shown on the binary


def test_live_terminal_client_side_fit_wiring(write_config):
    # #641: the fixed-geometry (120x40) live terminal scales to the panel client-side with a
    # CSS transform — no wire-protocol/resize change. Assert the fit helper, its open-time +
    # resize-listener + first-frame re-fit hooks, and the cleanup that detaches the listener
    # all ship in the rendered source. (No JS engine in CI; this is a source-level contract.)
    body = (
        TestClient(create_app(load_config(write_config("claude:\n  pty_screen_enabled: true\n"))))
        .get("/")
        .text
    )
    assert "function _fitPtyScreen(reg)" in body
    # the intrinsic grid size MUST be measured off .xterm-screen (xterm sets the fixed px
    # width/height there) — .xterm is a plain block that stretches to the host, so measuring it
    # would yield scale~=1 and the grid would clip silently under overflow:hidden.
    assert 'reg.host.querySelector(".xterm-screen")' in body
    assert "const naturalW = screen.offsetWidth;" in body
    # scales by a transform (shrink-only) and never magnifies past 1
    assert "Math.min(1, avail / naturalW)" in body
    assert 'inner.style.transform = scale < 1 ? "scale(" + scale + ")" : "";' in body
    # fits on open, on every viewport resize (debounced), and once after the first rendered frame
    assert 'window.addEventListener("resize", reg.onResize)' in body
    assert "reg._fitTimer = setTimeout(reg.fit, 100);" in body  # resize is debounced
    assert "_fitPtyScreen(reg);  // first fit once the terminal element is laid out" in body
    assert "if (!reg._fittedOnce) { reg._fittedOnce = true; _fitPtyScreen(reg); }" in body
    # close detaches the resize listener so it can't fire against a disposed terminal
    assert 'window.removeEventListener("resize", reg.onResize)' in body
    # the geometry constants are UNCHANGED — the wire stays fixed 120x40 (locked decision)
    assert "const PTY_COLS = 120;" in body
    assert "const PTY_ROWS = 40;" in body
    # the host clips overflow (the transform shrinks the grid; no scrollbars)
    assert ".pty-screen-host {" in body
    assert "overflow: hidden" in body
    # #673: .xterm is pinned to naturalW so it doesn't stretch past the canvas as a block element
    # on wide viewports (which would leave a dark background strip to the right of the grid).
    assert 'inner.style.width = naturalW + "px";' in body
    # TASK-270: at scale=1 on a wide host the pinned grid is centered (auto inline margins), not
    # parked top-left. The auto margins resolve to 0 when the grid is wider (scale<1), so the
    # top-left transform origin and the shrink-to-fit path stay unchanged.
    assert ".pty-screen-host .xterm { padding: 0; margin-inline: auto; }" in body
    # Guard (not proof of the centering): the scaled grid stays flush left only while the
    # transform origin is the top-left corner. A centered origin would shift it off-box.
    assert 'inner.style.transformOrigin = "top left";' in body
    # #673: host is border-box (Tabler reset), so style.height = total box including padding;
    # both padTop and padBottom are added so the content area inside equals the scaled grid height.
    assert "const padTop = parseFloat(cs.paddingTop) || 0;" in body
    assert "const padBottom = parseFloat(cs.paddingBottom) || 0;" in body
    assert (
        'reg.host.style.height = Math.ceil(naturalH * scale) + padTop + padBottom + "px";'
    ) in body


def test_transcript_viewer_has_sort_toggle_and_search(write_config):
    # #612: the read-only transcript modal gains a sort-direction toggle and an
    # in-message search box. Assert both controls + their wiring ship in the markup,
    # and that turn content is still bound via x-text (never x-html — it's untrusted,
    # server-redacted output and binding it as HTML would be stored XSS).
    page = _client(write_config).get("/").text
    assert 'data-test="transcript-order-toggle"' in page
    assert "toggleTranscriptOrder()" in page
    assert 'data-test="transcript-search"' in page
    assert "onTranscriptSearchInput()" in page
    assert 'data-test="transcript-search-clear"' in page
    assert 'data-test="transcript-no-matches"' in page
    assert 'data-test="transcript-query-short"' in page
    # Untrusted turn content stays x-text; there must be no x-html anywhere near it.
    assert 'class="transcript-content small" x-text="t.content"' in page


def test_transcript_error_is_announced_and_empty_text_names_the_applied_term(write_config):
    # TASK-477: the error alert sits in a role=alert region that is mounted with the
    # modal, outside every x-show, so filling it later is announced.
    page = _client(write_config).get("/").text
    region = re.search(
        r'<div role="alert">\s*<div class="alert alert-danger py-2" data-test="transcript-error"',
        page,
    )
    assert region is not None
    # The empty-search text names appliedQ (the term the list on screen used), never the
    # box text, which runs ahead of the list while a new term waits on the debounce.
    no_match = page[page.index('data-test="transcript-no-matches"') :]
    no_match = no_match[: no_match.index("</div>")]
    assert "transcripts.appliedQ !== ''" in no_match
    assert '<span x-text="transcripts.appliedQ"></span>' in no_match
    assert "transcripts.q" not in no_match.replace("transcripts.queryTooShort", "")
    no_turns = page[page.index('data-test="transcript-no-turns"') :]
    no_turns = no_turns[: no_turns.index("</div>")]
    assert "transcripts.appliedQ === ''" in no_turns
    assert "transcripts.q" not in no_turns.replace("transcripts.queryTooShort", "")


def test_clone_progressbar_exposes_aria_value_attributes(write_config):
    # #607 (a11y): the New-project clone bar is a real ARIA progressbar. It carries
    # role + min/max always, binds aria-valuenow during the determinate phase, and
    # surfaces aria-valuetext (the phase label) during the indeterminate phase — so
    # assistive tech announces progress instead of a silent role="progressbar".
    page = _client(write_config).get("/").text
    assert 'role="progressbar"' in page
    assert 'aria-valuemin="0"' in page
    assert 'aria-valuemax="100"' in page
    # value + text are Alpine-bound, so they ship as `:attr` bindings in the source.
    assert ":aria-valuenow=" in page
    assert ":aria-valuetext=" in page


def test_tabler_sprites_for_hosted_chrome_present(write_config):
    # Icon pass (DES-04): the hosted-transcript chrome swaps structural emoji (🔧/✓/✕) for
    # Tabler sprites — those symbols must exist in the sprite sheet for the `<use>` refs to render.
    page = _client(write_config).get("/").text
    for sym in ('id="ic-tool"', 'id="ic-check"', 'id="ic-x"'):
        assert sym in page, f"missing Tabler sprite {sym}"


def test_tabler_sprites_for_structural_swap_present(write_config):
    # Icon pass (DES-03, #694): the structural-emoji swap (⚠/carets/⏸/←) relies on these
    # Tabler symbols existing in the sheet for the `<use>` refs to render. (The ↻ Re-check
    # reuses the pre-existing ic-restart, which is the same Tabler refresh glyph.)
    page = _client(write_config).get("/").text
    for sym in (
        'id="ic-alert"',
        'id="ic-caret-down"',
        'id="ic-caret-up"',
        'id="ic-caret-right"',
        'id="ic-pause"',
        'id="ic-arrow-left"',
    ):
        assert sym in page, f"missing Tabler sprite {sym}"


def test_static_assets_carry_immutable_cache_control(write_config):
    # #353: vendored assets are cacheable forever (safe because URLs are version-busted).
    resp = _client(write_config).get("/static/alpine.csp.min.js")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_missing_static_asset_has_no_immutable_cache(write_config):
    # Only a 200 file response gets the immutable header — a 404 must not (so a
    # mistyped/removed asset isn't cached-forever as missing).
    resp = _client(write_config).get("/static/does-not-exist.js")
    assert resp.status_code == 404
    assert "immutable" not in resp.headers.get("cache-control", "")


def test_not_modified_static_response_has_no_immutable_cache(write_config):
    # A conditional request that resolves to 304 must not carry the immutable header
    # (only 200 file responses do) — exercises the non-200 branch of get_response.
    client = _client(write_config)
    first = client.get("/static/alpine.csp.min.js")
    assert first.status_code == 200 and "etag" in first.headers
    etag = first.headers["etag"]
    again = client.get("/static/alpine.csp.min.js", headers={"if-none-match": etag})
    assert again.status_code == 304
    assert "immutable" not in again.headers.get("cache-control", "")


def test_large_response_is_gzip_compressed(write_config):
    # #353: responses over the threshold are gzip-compressed for clients that accept it.
    resp = _client(write_config).get("/", headers={"accept-encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"


def test_asset_urls_are_version_busted(write_config):
    # #353: linked assets carry ?v=<app version> so an upgrade busts the immutable cache.
    from clauster import __version__

    page = _client(write_config).get("/").text
    assert f"tabler.min.css?v={__version__}" in page
    assert f"alpine.csp.min.js?v={__version__}" in page
    assert f"favicon.svg?v={__version__}" in page


def test_dashboard_active_zone_precedes_projects_in_dom(write_config):
    # The Active-sessions zone is pinned above Projects, but it must achieve that by DOM
    # source order — NOT a CSS `order` hack — so keyboard / screen-reader focus order matches
    # the visual order (WCAG 2.4.3). Regression guard: a redesign once used `order: -1`, which
    # inverted the tab sequence (Projects' ~25 controls came first). Assert the source order
    # and that no `order:-1` inversion is reintroduced.
    page = _client(write_config).get("/").text
    # Match the class TOKEN, not an exact class string, so adding another class to either
    # section can't break the order check (CodeRabbit hardening).
    active = re.search(r'class="[^"]*\bzone-active\b[^"]*"', page)
    projects = re.search(r'class="[^"]*\bzone-projects\b[^"]*"', page)
    assert active is not None and projects is not None
    assert active.start() < projects.start()
    # Whitespace-tolerant: `order : -1` would also reintroduce the inversion (CodeRabbit).
    assert re.search(r"\border\s*:\s*-1\b", page) is None


# Renders the guard below scans. The config panel is gated on `config_write.enabled`, so a
# render with it off never shows the panel: that is how the hooks mcp_tool inputs (TASK-513)
# passed this guard while they showed on every hook row. There is no allowlist: TASK-493
# fixed the last offender. tests/test_template_xshow_display.py scans the template sources
# too, so a Jinja branch that neither render turns on is still covered.
_XSHOW_GUARD_CONFIGS = [
    pytest.param("", id="default"),
    pytest.param(
        "config_write:\n  enabled: true\n  allow_user_scope: true\n", id="config-write-on"
    ),
]


@pytest.mark.parametrize("extra", _XSHOW_GUARD_CONFIGS)
def test_no_xshow_element_carries_important_display_utility(write_config, extra):
    # Class-level regression guard for the false-banner bug. Alpine's `x-show` hides an element
    # with an inline `display:none`, but Tabler's display utilities (`.d-flex`, `.d-none`,
    # `.d-grid`, …) are all `display:… !important`, which OVERRIDES that inline hide — so any
    # element carrying BOTH `x-show` and a `d-*` display class is pinned to the utility's display
    # regardless of state. Put the display utility on an inner wrapper instead. Scanning the whole
    # rendered dashboard keeps the entire class dead: this caught the live-tail "reconnecting" /
    # "disconnected" banners AND the pty-mode resume hint, all of which stayed visible wrongly.
    page = TestClient(create_app(load_config(write_config(extra)))).get("/").text
    # Match a full opening tag, allowing quoted attribute values to contain '>' (e.g. an x-show
    # expression like `length > 6`), so the tag boundary isn't cut short mid-attribute.
    tag_re = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^>"'])*>""")
    display_util = re.compile(r"\bd-(flex|inline-flex|block|inline-block|grid|none)\b")
    tags = [
        tag.group(0)
        for tag in tag_re.finditer(page)
        if "x-show=" in tag.group(0) and display_util.search(tag.group(0))
    ]
    if extra:
        # The config panel must really be in this render, or the scan proves nothing about it.
        assert 'data-test="cm-mcp-approvals-save"' in page
    offenders = [tag[:140] for tag in tags]
    assert not offenders, (
        "element(s) carry both x-show and an !important `d-*` display utility, which overrides "
        "x-show's inline display:none and pins them visible regardless of state — move the "
        "display utility onto an inner wrapper:\n" + "\n".join(offenders)
    )


def test_hosted_result_frame_does_not_double_render_assistant_reply(write_config):
    # #591: with --include-partial-messages a single assistant turn emits the streamed
    # `assistant` frame AND a trailing `result` frame whose `result` field repeats the
    # same text. The live-view used to render both — the assistant message (white,
    # pre-wrap) and the result echo (green, run-on) — so every reply printed twice. The
    # result branch of _hostedFrameToItems must collapse a SUCCESSFUL turn to a
    # turn-boundary marker (no text echo) and surface text only on the error path, where
    # `result` carries content no assistant frame emits ("Not logged in · Please run
    # /login"). Pure-JS mapping, no JS harness in CI → guard the source text.
    page = _client(write_config).get("/").text
    branch = re.search(r'if \(t === "result"\) \{(.*?)if \(t === "assistant"', page, re.DOTALL)
    assert branch is not None, "result branch of _hostedFrameToItems not found"
    body = branch.group(1)
    # The success path must NOT re-emit the assistant text as its own renderable item.
    assert 'kind: "result"' not in body, (
        "result frame still emits a `result` item — that re-renders the assistant reply "
        "a second time (#591); a successful turn must collapse to a marker instead"
    )
    # Text survives only on the error path, gated on is_error — NOT subtype, which is
    # "success" even on auth failure (hosted-protocol empirical, ARM 1).
    assert "frame.is_error" in body, "result text echo must be gated on is_error"
    assert 'kind: "marker"' in body, "a successful result must collapse to a marker"
    # The error path must emit a kind:"error" item — a renderer that exists. Without this
    # assertion, flipping the error branch to a marker (or any kind with no template) would
    # silently swallow auth-failure text and the test would still pass.
    assert 'kind: "error"' in body, (
        "the error path must emit a kind:error item so failure text stays visible"
    )
    # …and the now-unreachable green `text-success` result renderer is gone from markup.
    assert "it.kind === 'result'" not in page, (
        "the green `text-success` result renderer is unreachable now — remove it (#591)"
    )


def test_projects_show_more_toggle_appears_in_all_sorts(write_config):
    # The Projects-zone "Show all / Show fewer" toggle must appear in EVERY sort, not only A–Z.
    # In a non-name sort the 6-row cap applies by the chosen sort rank; the toggle reveals the
    # rest. Regression: the x-show used to carry `projectSort === 'name'`, so the toggle vanished
    # whenever you sorted by last-used or cost.
    page = _client(write_config).get("/").text
    # #533: the CSP build resolves bare identifiers against component state only, so the
    # directive reads the scoped `projectNames` (surfaced from the PROJECT_NAMES const).
    m = re.search(r'x-show="(projectNames\.length > 6[^"]*)"', page)
    assert m is not None, "Projects show-more toggle button (x-show) not found"
    assert "projectSort" not in m.group(1), (
        "the show-more toggle is gated on the name sort; it must appear in all sorts"
    )


def test_project_visible_caps_via_stable_rank_dep_not_idx_branch(write_config):
    # #585(b): switching the sort back to A–Z used to leave the list STUCK uncapped. Root cause was
    # a branch-varying reactive dep in projectVisible(): the name branch read the literal `idx`,
    # the non-name branch read `projectRanks`. Returning to A–Z re-evaluated rows in the `idx`
    # branch, dropping `projectRanks` from Alpine's tracked deps, so the cap never re-applied. The
    # fix makes the dep set STABLE — projectVisible always caps via projectOrderRank (which reads
    # projectRanks) in EVERY sort. No JS harness, so pin the mechanism in the rendered script.
    page = _client(write_config).get("/").text
    body = re.search(r"projectVisible\(name, idx\) \{(.*?)\n      \},", page, re.S)
    assert body is not None, "projectVisible() not found in rendered script"
    inner = body.group(1)
    # The cap must go through projectOrderRank (the projectRanks read) — the stable dep.
    assert "projectOrderRank(name, idx)" in inner, (
        "projectVisible must cap via projectOrderRank so projectRanks is tracked in every sort"
    )
    # The branch-varying special-case (`this.projectSort !== "name"`) that caused the
    # stuck-uncapped bug must be gone — a single rank-based path, not a per-sort branch.
    assert 'this.projectSort !== "name"' not in inner, (
        "projectVisible must not branch on projectSort; that reintroduces #585(b)"
    )
    # Now that projectRanks is always populated, a freshly fragment-inserted project (insertCard;
    # idx=0 from /api/projects/{name}/row) is absent from the rank map and would otherwise be
    # capped out (rank 9999). The "a just-created project is always shown" contract must hold:
    # a row whose name is not in a populated ranks map is never capped.
    assert "Object.keys(ranks).length && !(name in ranks)" in inner, (
        "projectVisible must keep a fragment-inserted (unranked) project visible"
    )


def test_recompute_project_ranks_populates_name_sort(write_config):
    # #585(b): recomputeProjectRanks() must POPULATE projectRanks for the name sort (ranked by the
    # stable A–Z / PROJECT_NAMES position) instead of clearing it to {}. A populated map in every
    # sort is what keeps projectVisible's reactive dep set stable so the cap re-applies on the
    # return-to-A–Z path. Guard against reverting to the `projectSort === "name" -> {} ` clear.
    page = _client(write_config).get("/").text
    fn = re.search(r"recomputeProjectRanks\(\) \{(.*?)\n      \},", page, re.S)
    assert fn is not None, "recomputeProjectRanks() not found in rendered script"
    inner = fn.group(1)
    assert 'this.projectSort === "name") { this.projectRanks = {}; return; }' not in inner, (
        "name sort must populate projectRanks (A–Z ranks), not clear it to {}"
    )
    assert "PROJECT_NAMES.forEach((n, i) => { ranks[n] = i; });" in inner, (
        "name sort must rank by the stable A–Z PROJECT_NAMES position"
    )


def _script_fn(page: str, head: str) -> str:
    """The body of the dashboard method whose definition starts with ``head``."""
    m = re.search(re.escape(head) + r"(.*?)\n      \},", page, re.S)
    assert m is not None, f"{head!r} not found in rendered script"
    return m.group(1)


def test_project_names_is_a_live_copy_that_insert_card_extends(write_config):
    # TASK-521: `projectNames` was the page-load PROJECT_NAMES array itself and nothing ever
    # changed it, so a project created from the dashboard never reached the config window's
    # Project picker (or the project-wide loops) until a reload.
    page = _client(write_config).get("/").text
    assert "projectNames: [...PROJECT_NAMES]," in page
    assert "projectNames: PROJECT_NAMES," not in page
    insert = _script_fn(page, "async insertCard(name, proj) {")
    assert "this._addProjectName(name);" in insert
    # Added in the place a reload would put it: discovery sorts by lowercased name.
    add = _script_fn(page, "_addProjectName(name) {")
    assert "if (this.projectNames.includes(name)) return;" in add
    assert "const key = (n) => n.toLowerCase();" in add
    assert "this.projectNames = names;" in add  # a new array, so Alpine sees the change
    assert "this._projectNamesSeq += 1;" in add  # an older /api/projects answer is dropped


def test_project_wide_loops_read_the_live_project_names(write_config):
    # TASK-521: the batched readiness load ran over the page-load list only, so a project
    # created since (here, after Trust all) never had its readiness refreshed.
    page = _client(write_config).get("/").text
    preflight = _script_fn(page, "async loadAllPreflight() {")
    assert "const names = this.projectNames.slice();" in preflight
    assert "PROJECT_NAMES" not in preflight
    failed = _script_fn(page, "_allPreflightFailed(seqs, why) {")
    assert "for (const n of Object.keys(seqs)) {" in failed
    init = _script_fn(page, "async init() {")
    assert "const names = this.projectNames.slice();" in init
    assert "PROJECT_NAMES" not in init
    trust_all = _script_fn(page, "async trustAll() {")
    assert "this._setProjectNames(projects);" in trust_all
    assert trust_all.index("this._setProjectNames(projects);") < trust_all.index(
        "this.loadAllPreflight();"
    )


def test_refresh_project_names_is_single_flight_and_fails_soft(write_config):
    # TASK-521: opening the config window re-reads the discovered projects, one request at a
    # time, and keeps the list it has when the read fails.
    page = _client(write_config).get("/").text
    # A second caller waits on the read in flight instead of going on with the old list.
    shared = _script_fn(page, "refreshProjectNames() {")
    assert "if (!projectNamesInflight) {" in shared
    assert "return projectNamesInflight;" in shared
    assert ".finally(() => { projectNamesInflight = null; });" in shared
    assert "let projectNamesInflight = null;" in page  # script scope, not Alpine state
    read = _script_fn(page, "async _readProjectNames() {")
    assert 'fetch(ROOT + "/api/projects", { signal: ctrl.signal })' in read
    assert "setTimeout(() => ctrl.abort(), this.projectNamesTimeoutMs)" in read  # bounded
    assert "if (seq !== this._projectNamesSeq || !Array.isArray(list)) return;" in read
    assert "console.error(" in read  # a failed read keeps the list but leaves a trace
    # A non-OK answer logs its status too; a 401 stays silent (it redirects to log in).
    assert "if (this._authExpired(res)) return;" in read
    assert "if (!res.ok) {" in read
    assert 'console.error("project list refresh: HTTP " + res.status' in read
    assert "this._authExpired(res) || !res.ok" not in read
    # The answer REPLACES the list (a merge would keep a removed project offered).
    replace = _script_fn(page, "_setProjectNames(projects) {")
    assert "this.projectNames = projects.map((p) => p && p.name)" in replace


def test_project_row_order_style_uses_object_not_clobbering_string():
    # The bug #655 MISSED: the non-name-sort CSS `order` must be applied via an Alpine OBJECT
    # :style binding ({ order: ... }) — NOT a STRING ('order:' + n). Alpine writes a string :style
    # as the whole style attribute, clobbering the `display:none` that x-show sets on capped rows,
    # so the 6-row cap silently uncaps on any non-name sort. The object form MERGES, so the
    # display:none survives. Source-level guard only (no JS harness catches the DOM clobber — the
    # fix itself was verified in a real browser).
    from pathlib import Path

    from clauster import app as _app

    tpl = (Path(_app.__file__).parent / "templates" / "_project_row.html").read_text(
        encoding="utf-8"
    )
    assert "{ order: projectOrderRank(" in tpl, "row order :style must use the Alpine object form"
    assert "'order:' +" not in tpl, "row order :style must not be the clobbering string form"


def test_load_sort_meta_swaps_ranks_without_clearing_first(write_config):
    # #585(a): the flash on sort change came from loadSortMeta() clearing projectRanks = {} BEFORE
    # the async fetch, which uncapped the whole list for the duration of the round-trip. The fix
    # swaps (recomputeProjectRanks reassigns in one shot) instead of clear-then-fetch, so the cap
    # stays applied throughout. Pin that the up-front clear is gone from loadSortMeta().
    page = _client(write_config).get("/").text
    fn = re.search(r"async loadSortMeta\(\) \{(.*?)\n      \},", page, re.S)
    assert fn is not None, "loadSortMeta() not found in rendered script"
    inner = fn.group(1)
    # The fetch must still happen; the destructive pre-fetch clear must not.
    assert "/api/projects/sortmeta" in inner, "loadSortMeta must still fetch the sort keys"
    pre_fetch = inner.split("fetch(", 1)[0]
    assert "this.projectRanks = {}" not in pre_fetch, (
        "loadSortMeta must not clear projectRanks before fetch (the #585(a) flash)"
    )


def test_project_name_uses_responsive_width_cap(write_config):
    # DES-07: the project name truncates at a viewport-relative width (clamp 10rem→28rem), not a
    # fixed 16rem cap, so long names adapt to the screen. Guards against reverting to a fixed cap.
    # The cap moved from an inline style="" to the .project-name class (#533, nonce-gated
    # style-src), so assert the class is applied AND the clamp value survives in the CSS.
    page = _client(write_config).get("/").text
    assert "max-width: clamp(10rem, 40vw, 28rem)" in page
    assert re.search(r'class="[^"]*\bproject-name\b[^"]*"', page), (
        "the project name must carry the .project-name class that holds the width cap"
    )


def test_session_url_scheme_guard_present(write_config):
    # FE-03: sessionUrlOf() must filter the session URL to http(s) before it's bound to :href in
    # the Active list, so a non-http value can never reach the sink. No JS unit harness, so pin the
    # guard by presence in the rendered inline script (mirrors test_dashboard_log_ws_and_refresh).
    page = _client(write_config).get("/").text
    assert "sessionUrlOf" in page
    assert "^https?:" in page, "the sessionUrlOf http(s)-scheme guard is missing"


def test_dashboard_friendly_labels_and_label_associations(write_config):
    # Polish-2: no raw permission/filter enum tokens shown inline, and form controls are
    # label-associated (a11y). No JS harness — guard the wiring by presence in the rendered page.
    page = _client(write_config).get("/").text
    assert 'x-text="permLabel(lperm)"' in page  # Run button shows a friendly permission label
    assert 'x-text="filterLabel(f)"' in page  # Active-zone filter chips use friendly names
    assert "permLabel(" in page  # the helper is wired (also used by the hosted row when enabled)
    assert 'for="lprompt-' in page  # the "First prompt" field is label-associated
    # #1114: both launch free-text fields must be <textarea>, never <input>. LastPass
    # claimed them as login fields and autofilled a saved username; a textarea is not in
    # the population it scans. Asserted on the rendered markup because this is exactly the
    # change a later "tidy-up" would revert without knowing why it exists.
    assert '<textarea id="lprompt-' in page
    assert '<textarea id="name-' in page
    assert '<input id="lprompt-' not in page
    assert '<input id="name-' not in page
    assert 'aria-labelledby="np-type-label"' in page  # New-project "Type" radio group is labelled


def test_dashboard_log_ws_and_refresh_robustness(write_config):
    # Audit fixes (frontend, no JS unit harness — guard the wiring by presence):
    #  FIX 3 — the bridge-log tail AUTO-RECONNECTS a dropped-but-live socket (mirroring the hosted
    #          live-view) instead of stranding on a manual-Reconnect "disconnected" banner. onclose
    #          gates the reconnect on the bridge still being live + the per-tail token, so a
    #          genuinely-stopped bridge stays on the disconnect banner and a retired socket can't
    #          reconnect; only a live bridge surfaces "reconnecting…" and retries.
    #  FIX 4 — the 4s refresh poll has an in-flight guard so a slow tick can't resolve after
    #          a newer one and clobber this.instances / this.hosted with stale data.
    page = _client(write_config).get("/").text
    # Liveness gate: reconnect only while the bridge is running/starting (whitespace-tolerant
    # pin so a reformat doesn't break it — CodeRabbit).
    assert re.search(
        r'\["running",\s*"starting"\]\.includes\(\s*self\.statusOf\(name\)\s*\)', page
    )
    assert re.search(
        r"s\.reconnecting\s*=\s*true", page
    )  # transient drop surfaces "reconnecting…"
    # The reconnect timer gates on the per-tail TOKEN + open (not object identity, which is
    # always-true through the Proxy) or a genuinely-dropped live tail would never re-open.
    assert re.search(r"s2\s*&&\s*s2\.token\s*===\s*token\s*&&\s*s2\.open", page)
    # Retry cap (CodeRabbit): consecutive failed reconnects are bounded by MAX_LOG_RECONNECTS so a
    # stale "running" snapshot can't loop forever; a streamed frame resets the counter.
    assert "const MAX_LOG_RECONNECTS" in page
    assert re.search(r"s\.attempts\s*>=\s*MAX_LOG_RECONNECTS", page)
    # A streamed frame resets the counter (onmessage) so a healthy tail reconnects without limit;
    # pin it so dropping the reset can't silently let a working tail cap out (@claude).
    assert re.search(r"s\.attempts\s*=\s*0\b", page)
    assert "Live tail dropped" in page  # FIX 3 reconnecting UI surface
    assert "Live tail disconnected" in page  # FIX 3 disconnect UI surface (bridge actually gone)
    # openLogs is idempotent + state-bound: a reconnect retires the prior state and binds the
    # new socket's handlers to its own tail, token-checked against the live logs[name], so two
    # tails can't stream into one view and a retired socket can't flip the fresh panel. The
    # check compares a per-tail TOKEN, not the object reference: assigning `state` into Alpine's
    # reactive `this.logs` wraps it in a Proxy, so an object-identity check (`logs[name] !==
    # state`) is always true and drops every frame — the token survives the Proxy.
    assert "const token = ++this._logSeq;" in page
    # The retire check compares a per-tail TOKEN, not object identity. Pin it whitespace-
    # tolerantly (CodeRabbit: an exact-string pin breaks on harmless reformatting) and assert
    # liveState() RETURNS the live proxy (so handlers mutate through Alpine's reactivity and
    # each frame repaints immediately) rather than the raw `state`, whose mutations bypass the
    # Proxy set-traps and only surface on the next reactive flush.
    assert re.search(
        r"return\s+s\s*&&\s*s\.open\s*&&\s*s\.token\s*===\s*token\s*\?\s*s\s*:\s*null", page
    )
    assert re.search(
        r"const\s+s\s*=\s*liveState\(\)\s*;", page
    )  # onmessage uses the resolved proxy
    # Negative guard (CodeRabbit): reintroducing the object-identity comparison (always true
    # through the Proxy, which drops every frame) must FAIL this test, not survive on the
    # token substring above. The bug compared `logs[name]` to the raw `state` object.
    assert "logs[name] !== state" not in page
    assert "logs[name] === state" not in page
    # Single-flight guard that QUEUES a trailing refresh (so action-flow refreshes aren't
    # dropped), plus the reset + trailing run — assert all three so a regression fails.
    assert "if (this._refreshing) { this._refreshQueued = true; return; }" in page
    assert "this._refreshing = false;" in page
    assert "this._refreshQueued = false; this.refresh();" in page


def test_dashboard_reconnect_button_resets_retry_cap(write_config):
    # #584: once auto-reconnect hits MAX_LOG_RECONNECTS the tail gives up ("lost"). The
    # operator's Reconnect button must NOT carry that capped `attempts` forward, or the very
    # first onclose re-trips the cap and the button is a dead no-op. The button passes
    # `manual=true`, and openLogs resets attempts to 0 for a manual retry (carries it only on
    # the auto-reconnect re-entry, so the cap still bounds an unattended retry burst).
    page = _client(write_config).get("/").text
    assert re.search(r"openLogs\(i\.rk,\s*true\)", page)  # the Reconnect button
    assert re.search(r"openLogs\(name,\s*manual\s*=\s*false\)", page)  # default = auto-reconnect
    assert re.search(r"attempts:\s*\(prev\s*&&\s*!manual\)\s*\?\s*prev\.attempts\s*:\s*0", page)


def test_dashboard_live_tail_banners_are_mutually_exclusive(write_config):
    # #498: the reconnecting/lost live-tail banners must never stack. Even though the state
    # machine sets one and clears the other on every transition, the info banner is gated on
    # `!lost` too so a missed clear (an Alpine reactivity edge, cf. #310/#315) can't render BOTH.
    page = _client(write_config).get("/").text
    assert re.search(r"logs\[i\.rk\]\.reconnecting\s*&&\s*!logs\[i\.rk\]\.lost", page)


def test_dashboard_disconnect_copy_is_liveness_aware(write_config):
    # #498: don't claim "the bridge may have stopped" while the snapshot still reports the
    # bridge running/starting — a live-tail WebSocket can drop while the bridge keeps running.
    # The alarming copy is gated on NOT alive; a live bridge gets the transient-drop wording.
    page = _client(write_config).get("/").text
    assert "the bridge may have stopped" in page  # only when not alive
    assert "the bridge is still running" in page  # transient tail drop, bridge alive
    # The alarming copy must be liveness-gated, not unconditional.
    assert re.search(r"!isRunning\(i\.rk\)\s*&&\s*!isBusy\(i\.rk\)", page)
    assert re.search(r"isRunning\(i\.rk\)\s*\|\|\s*isBusy\(i\.rk\)", page)


def test_dashboard_hosted_view_token_guard(write_config):
    # openHosted retires a prior socket and binds each socket's onmessage/onclose to its own
    # `view`, checked against the live hostedView[id]. That check must compare a per-view TOKEN,
    # not the object reference: assigning `view` into Alpine's reactive `this.hostedView` wraps
    # it in a Proxy, so an object-identity check (`hostedView[id] !== view`) is ALWAYS true and
    # drops every streamed frame — and silently disables the onclose reconnect/ended path. This
    # is the same Proxy footgun that bit openLogs; the token survives the Proxy.
    page = _client(write_config).get("/").text
    assert "const token = ++this._hostedSeq;" in page
    # Pin the liveness helper whitespace-tolerantly (CodeRabbit: an exact-string pin breaks on
    # harmless reformatting). liveView() must return the live PROXY (or null) — not a bool — so
    # the handlers mutate THROUGH Alpine's reactivity and the panel repaints immediately; a
    # raw-`view` mutation bypasses the Proxy set-traps and the "link dropped" banner would only
    # surface on the next reactive flush.
    assert re.search(
        r"return\s+w\s*&&\s*w\.open\s*&&\s*w\.token\s*===\s*token\s*\?\s*w\s*:\s*null", page
    )
    assert re.search(
        r"(?<![\w.])w\.connLost\s*=\s*true", page
    )  # dropped-link flag set THROUGH the proxy
    # The reconnect timer must also gate on the token, not the always-false `w === view`
    # (raw vs Proxy), or a genuinely-dropped live link would never reconnect.
    assert re.search(r"w2\s*&&\s*w2\.token\s*===\s*token\s*&&\s*w2\.open", page)
    # Negative guards: the buggy identity comparisons AND the reactivity-bypassing raw
    # mutations must be gone from the hosted path. Strip comment-only lines first — the token
    # comment legitimately *names* `this.hostedView[id] !== view` as the bug — then reject both
    # receiver forms (`this.`/`self.`) and both operators (`!==`/`===`) as executable code, so
    # the original regression can't slip back in under either spelling. Strip BOTH `/* ... */`
    # block comments and `//` comment-only lines first, so a future comment naming the buggy
    # pattern in either style can't mask a real regression (CodeRabbit).
    hosted_code = re.sub(r"/\*.*?\*/", "", page, flags=re.DOTALL)
    hosted_code = "\n".join(
        ln for ln in hosted_code.splitlines() if not ln.lstrip().startswith("//")
    )
    assert "this.hostedView[id] !== view" not in hosted_code
    assert "this.hostedView[id] === view" not in hosted_code
    assert "self.hostedView[id] !== view" not in hosted_code
    assert "self.hostedView[id] === view" not in hosted_code
    assert "if (w === view && w.open)" not in hosted_code
    assert (
        re.search(r"(?<![\w.])view\.connLost\s*=", hosted_code) is None
    )  # raw (non-reactive) write
    assert re.search(r"(?<![\w.])view\.ws\s*=\s*ws", hosted_code) is None  # ws now via the proxy


def test_dashboard_hosted_view_reconnects_after_a_recovered_session(write_config):
    # TASK-526 (Greptile on PR 1854): a retried session replaces the HostedSession, so an
    # open View that read the retired one, and whose `lost` frame ended it, must reconnect.
    # Two paths, both pinned: the server's `reattached` frame, handled BEFORE the lastSeq
    # update (it carries no event_seq), and the poll's fallback for a socket that is gone.
    page = _client(write_config).get("/").text
    assert re.search(
        r'if\s*\(e\.type\s*===\s*"reattached"\)\s*\{\s*if\s*\(v\.open\)\s*this\.openHosted\(id\);'
        r"\s*return;",
        page,
    )
    assert page.index('e.type === "reattached"') < page.index("v.lastSeq = e.event_seq")
    assert re.search(
        r"this\.hosted\s*=\s*await\s+hRes\.json\(\);\s*this\._reopenRecoveredHosted\(\);", page
    )
    # Only an open view that ended, never a hidden or healthy one.
    assert re.search(r"!v\.open\s*\|\|\s*!v\.ended\)\s*continue;", page)
    # "running" only: a hosted row reads "starting" while a restore pass reattaches it,
    # with no session to connect to yet.
    assert re.search(r'const\s+live\s*=\s*!!h\s*&&\s*h\.status\s*===\s*"running";', page)
    # Only after the row was seen not live once the view ended (a poll, or onclose): a
    # stale poll computed before the `lost` frame still reads "running".
    assert re.search(r"if\s*\(!live\)\s*\{\s*v\.deadSeen\s*=\s*true;\s*continue;\s*\}", page)
    assert re.search(r"self\._markHostedEnded\(id\);\s*w\.deadSeen\s*=\s*true;", page)
    # The reopen gets a fresh retry budget, and a give-up at the reconnect cap against a
    # row that is not running counts as seen not live (Greptile's second round).
    assert re.search(
        r"if\s*\(v\.deadSeen\)\s*\{\s*v\.attempts\s*=\s*0;\s*this\.openHosted\(id\);\s*\}", page
    )
    cap = page.index("if (w.attempts >= MAX_LOG_RECONNECTS) {")
    give_up = page[cap : page.index("return;", cap)]
    assert "self._markHostedEnded(id);" in give_up
    assert 'if (h.status !== "running") w.deadSeen = true;' in give_up


def test_dashboard_footer_credits_vendored_assets(write_config):
    # The footer must credit the bundled MIT front-end assets (Tabler + Alpine.js)
    # and link the third-party notices. This regressed once when a card redesign
    # silently replaced the attribution with a tagline (#143); this guards it.
    # Assert the visible credit (link text + phrasing), not the raw hrefs: a
    # `"https://host" in page` check trips CodeQL's url-substring rule, and the
    # anchor text is footer-specific (stray Tabler/Alpine mentions elsewhere in
    # the page — CSS link, JS comments — can't satisfy these).
    page = _client(write_config).get("/").text
    assert "Built with" in page
    assert ">Tabler</a>" in page
    assert ">Alpine.js</a>" in page
    assert "MIT licensed" in page
    assert "THIRD_PARTY_NOTICES.md" in page


def test_dashboard_ux_polish_followups(write_config):
    # Follow-up UX polish from the multi-agent review: (P2-12) untrusted projects get an
    # explicit muted shield with an aria-label — not just the absence of the trusted one, so
    # screen readers can tell "untrusted" from "no data"; (P2-7) the bypass typed-confirm's
    # "Start with bypass" stays disabled until the typed name matches the project; (P2-6)
    # hosted status badges gain a dot helper so browser/desktop/detached present status the
    # same way (dot + capitalized) instead of a dotless lowercase pill.
    page = _client(write_config).get("/").text
    assert 'aria-label="Directory not yet trusted"' in page  # explicit untrusted signal
    # Assert the actual binding, not a loose token (CodeRabbit): the Start-with-bypass button
    # is gated on the typed name matching, and the hosted status-dot helper ships. Its USE in
    # the (claustrum-gated) hosted row is asserted in test_app_hosted's enabled render.
    assert ":disabled=\"(bypassTyped['alpha'] || '') !== 'alpha'\"" in page
    assert "hostedStatusDot(status) {" in page  # the helper is defined and shipped


def test_dashboard_permission_effect_renders_inline(write_config):
    # #427 UX-01: the riskiest per-launch choice (permission mode) explained its 6
    # modes only in a hover title= — invisible on touch (phone-first product). The
    # selected mode's plain-language effect now renders inline beneath the <select>,
    # reusing the launch-mode m.sub pattern. Assert the helper ships + is bound, and
    # the select is wired to it for screen readers.
    page = _client(write_config).get("/").text
    assert "permissionEffect(mode) {" in page  # the helper is defined and shipped
    assert 'x-text="permissionEffect(lperm)"' in page  # bound to the selected mode
    assert 'aria-describedby="perm-effect-alpha"' in page  # select points at the hint
    assert 'id="perm-effect-alpha"' in page  # and the hint exists per project


def test_dashboard_explains_missing_connect_url(write_config):
    # #427 UX-02 + #665: a running bridge whose session_url hasn't arrived yet (async capture
    # gap) used to show 'Running' with the 'Open in Claude' + QR affordances silently gone and
    # unexplained. A disabled spinner placeholder 'Preparing connect link…' fills the gap. This
    # now applies to BOTH modes: pty DOES get a connect URL (the keeper scrapes it from the
    # reassembled pty screen, #665), so the old permanent 'No web link — use Logs' pty split is
    # gone — never claim a pty bridge has no link.
    page = _client(write_config).get("/").text
    assert "connectUrlMissing(name) {" in page  # the transient-gap helper
    assert "connectUrlUnavailable(name) {" not in page  # the pty 'no URL ever' split is removed
    assert "No web link" not in page  # the false 'permanent no link' copy is gone for good
    # Single placeholder gate, both modes — now also suppressed when the backend named a
    # reason the link is not coming (#1390); a spinner promising a link that will never
    # arrive is worse than no chip.
    assert 'x-show="connectUrlMissing(i.rk) && !connectNoticeOf(i.rk)"' in page
    assert "Preparing connect link" in page  # the transient spinner copy (visual chip)
    # The visual chip is aria-hidden; the SR announcement is a PERSISTENT aria-live region
    # (always mounted, content-toggled) — a live region shown in via x-show is silently skipped
    # by NVDA/VoiceOver (Greptile P2). Assert that wiring.
    assert "connectStatusText(name) {" in page  # the live-region text helper ships
    assert (
        '<span class="visually-hidden" aria-live="polite" x-text="connectStatusText(i.rk)">'
        in page
    )
    # The announced string mirrors the visible chip label word-for-word, so the SR and sighted
    # experiences match (pin it — it's otherwise unasserted and could drift).
    assert '"Preparing connect link…"' in page  # transient SR text == spinner chip label


def test_dashboard_shows_the_reason_a_connect_link_is_not_coming(write_config):
    # #1390: when the pty keeper gave up on the connect URL because its screen would not
    # render, the backend puts the reason on the row as `notice` and the card shows it
    # where the Open in Claude button would be. Before this the operator saw a green
    # Running row with the affordances gone and nothing saying why.
    page = _client(write_config).get("/").text
    assert "connectNoticeOf(name) {" in page  # the helper ships
    # Read from `notice`, NOT `error_detail`: that field is bound to the error/ended zones,
    # so an advisory routed through it would render nowhere on a RUNNING row (or paint a
    # healthy session as failed). Pin the field name — the split is the whole design.
    assert "(this.rowOf(name) || {}).notice || null" in page
    assert 'data-test="connect-notice"' in page  # the chip exists and is selectable in E2E
    assert 'x-text="connectNoticeOf(i.rk)"' in page  # renders the backend string verbatim
    # Advisory, not danger — and the EMPHASIS token, not plain `text-warning`: Tabler's
    # #f59f00 is ~2.1:1 on the light theme's white surface, failing WCAG 1.4.3 AA for what
    # is now the only sentence explaining the missing buttons.
    assert "text-warning-emphasis small align-self-center" in page
    assert 'class="text-warning small" data-test="connect-notice"' not in page
    # The chip is NOT aria-hidden, unlike its transient spinner sibling: this state is
    # permanent and survives a reload, so it has to be readable in the a11y tree at any
    # time rather than announced once. It is therefore kept OUT of the live region below,
    # or a screen reader would meet the same sentence twice.
    chip = page[page.index('data-test="connect-notice"') :].split("</span>")[0]
    assert "aria-hidden" not in chip
    assert "return this.connectUrlMissing(name) && !this.connectNoticeOf(name)" in page
    assert page.count('x-text="connectStatusText(i.rk)"') == 1  # still exactly one region


def test_metrics_chip_explanation_reaches_keyboard_touch_and_screen_readers(write_config):
    # #1306: the metrics chip explained itself only through `title` on a non-focusable
    # span, which a keyboard, touch, or screen-reader user never meets. The explanation
    # now also ships as visually hidden text that the ROW names with aria-describedby,
    # plus a one-line legend in the help panel. Nothing here may add a tab stop.
    page = _client(write_config).get("/").text

    # The running row: the only element carrying the spawn-mode binding.
    row_open = page.index(':data-spawn-mode="i.spawn_mode"')
    row_start = page.rindex("<div", 0, row_open)
    row_tag = page[row_start : page.index(">", row_open) + 1]
    row = page[row_start : page.index("</template>", row_start)]

    # The row names the description only while the chip shows, so a row with no chip
    # carries no reference to empty text.
    described = re.search(
        r':aria-describedby="metricsLabel\(i\.rk\) \? \(\'([\w-]+)\' \+ i\.rk\) : null"', row_tag
    )
    assert described, row_tag

    # The hidden text lives INSIDE that row, under the id the row points at, and renders
    # the same sentence the mouse tooltip shows.
    def opening_tag(marker: str) -> str:
        # The WHOLE opening tag, so an attribute placed before `data-test` is checked too.
        at = row.index(marker)
        return row[row.rindex("<span", 0, at) : row.index(">", at) + 1]

    desc = opening_tag('data-test="metrics-desc"')
    assert 'class="visually-hidden"' in desc
    assert f":id=\"'{described.group(1)}' + i.rk\"" in desc
    assert 'x-text="metricsTitle(i.rk)"' in desc
    # Hidden with the utility class, not x-show/aria-hidden: display:none or aria-hidden
    # would take it out of the reading order a screen reader walks.
    assert "x-show" not in desc and "aria-hidden" not in desc

    # No new tab stop: neither the chip nor its description is focusable.
    chip = opening_tag('data-test="metrics-chip"')
    for part in (chip, desc, row_tag):
        assert "tabindex" not in part
    assert ':title="metricsTitle(i.rk)"' in chip  # the mouse tooltip stays
    assert page.count('data-test="metrics-desc"') == 1

    # Touch and sighted keyboard users: a legend in the help panel, on the page itself.
    legend = page[page.index('data-test="help-metrics-legend"') :].split("</li>", 1)[0]
    assert "% CPU · MB" in legend
    assert "metrics.normalize_cpu" in legend  # names what makes CPU% a host share


def test_dashboard_restart_note_says_sessions_survive(write_config):
    # #663: the config-save note previously WARNED 'N session(s) running — a restart will
    # end them', contradicting the actual shutdown (runner.shutdown() leaves bridges
    # running; hosted.aclose() detaches, not stops) — the in-app re-exec PRESERVES live
    # sessions and reattaches them. The note now reassures ('they keep running and
    # reconnect') instead of warning. Counts only "running"/"starting" (not "stopping" —
    # a bridge mid-Stop is on its way out, so it would overstate the "N running" copy).
    page = _client(write_config).get("/").text
    assert "restartImpactCount() {" in page  # the count helper is defined and shipped
    assert 'const liveStatuses = ["running", "starting"];' in page
    assert 'data-test="cfg-restart-note"' in page  # renamed: it's a note, not a warning
    assert 'x-show="restartImpactCount() > 0"' in page  # gated on live sessions
    # The reassuring copy (with singular/plural verb agreement) — and NOT the old
    # false "will end them" warning.
    assert "restartImpactCount() === 1 ? 'reconnects' : 'reconnect'" in page
    assert "after the restart" in page
    assert "will end" not in page
    assert "How do I restart?" in page  # the docs affordance
    # #579: the link must point at a LIVE docs target (it previously rotted to a
    # nonexistent README #running anchor). Pin the operations#restart URL so a silent
    # rot fails the suite rather than shipping another dead help link.
    #
    # DELIBERATELY UNVERSIONED, unlike the /latest/ links in README.md and SECURITY.md
    # (#1084). This one is compiled into the dashboard, so a dead target cannot be
    # fixed without cutting a release — it has to degrade gracefully. The unversioned
    # form is correct in BOTH worlds: it resolves directly today, and once the site is
    # versioned mike/404.html forwards it to /latest/operations/ with the #restart
    # fragment preserved. A hard-coded /latest/ URL has no such fallback — 404.html's
    # loop guard treats an already-versioned path as a genuine 404 — so it would ship
    # dead for anyone whose install predates the alias existing.
    #
    # The real fix is to link the docs version matching the running build; until then
    # prefer the form that cannot rot.
    assert "https://schubydoo.github.io/clauster/operations/#restart" in page


def test_restart_handler_polls_healthz_then_reloads(write_config):
    # #663: the in-app re-exec rebinds the SAME port, so the WS reconnects but the page
    # never reloads itself — the old handler left the button stuck on "Restarting…"
    # forever. The handler now polls /healthz after the 202, then reloads; it is bounded
    # so a restart that never returns re-enables the button instead of spinning.
    page = _client(write_config).get("/").text
    assert "async restartClauster()" in page  # the handler is defined and shipped
    assert "async awaitRestartThenReload()" in page  # the poll-then-reload helper ships
    assert 'ROOT + "/healthz?_="' in page  # polls the auth-exempt health endpoint (cache-busted)
    assert "window.location.reload()" in page  # and reloads once the new image binds
    # The confirmation reassures (sessions survive) rather than warning they end.
    assert '(n === 1 ? "reconnects" : "reconnect") + " automatically."' in page


def test_dashboard_renders_in_app_restart_action(write_config):
    # #483: the config editor exposes a "Restart Clauster" action that POSTs the
    # auth-gated restart endpoint, gated behind the same #427 restart-impact confirm.
    page = _client(write_config).get("/").text
    assert 'data-test="cfg-restart"' in page  # the button is rendered in the modal footer
    assert "async restartClauster()" in page  # the handler is defined and shipped
    assert 'fetch(ROOT + "/api/restart", { method: "POST" })' in page  # POSTs the endpoint
    # Reuses the #427 impact confirmation rather than a new typed-confirm.
    assert "this.restartImpactCount()" in page


def test_restart_action_polls_health_then_reloads_and_handles_failure(write_config):
    # #663 (supersedes #483's "honest catch"): the in-app re-exec rebinds the SAME port,
    # so the page never reloads itself — the handler now polls /healthz after the 202, then
    # reloads. A DEFINITE reject (e.g. 503 no live server) re-enables the button and returns
    # (nothing restarted — retriable). The catch (an ambiguous mid-restart drop OR a
    # pre-flight failure) falls through to the SAME bounded poll, which resolves both
    # (/healthz answers at once if the server is still up) and re-enables on timeout so the
    # button never strands on "Restarting…".
    page = _client(write_config).get("/").text
    assert "if (res.ok || res.status === 202)" not in page  # no dead 2xx condition
    assert "if (!res.ok) {" in page  # the definite-reject branch
    # The definite-reject path re-enables + bails before the poll (server still up).
    assert re.search(r"if \(!res\.ok\) \{.*?c\.restarting = false;.*?return;", page, re.DOTALL)
    # Both the 2xx path and the catch fall through to the one bounded poll-then-reload.
    assert "await this.awaitRestartThenReload();" in page
    # The poll is BOUNDED (a deadline) and re-enables on timeout instead of spinning forever.
    assert "Date.now() + 60000" in page
    assert re.search(
        r"async awaitRestartThenReload\(\) \{.*?this\.configEditor\.restarting = false;",
        page,
        re.DOTALL,
    )


def test_desktop_stop_confirms_and_error_toasts_stick(write_config):
    # #577: two error-UX consistency papercuts.
    # A) the desktop-bridge Stop was the only destructive action with no window.confirm
    #    (siblings forget/stopAgent/stopHosted/killHosted all confirm) — add one.
    # B) every toast auto-dismissed after 4.5s, so an "error" toast (sometimes a
    #    failure's only record) vanished — errors now persist until dismissed.
    page = _client(write_config).get("/").text
    # A: stop() confirms before the optimistic DELETE.
    assert 'window.confirm("Stop the session in ' in page
    # B: only non-error toasts get the 4.5s auto-dismiss timer.
    assert 'if (type !== "error") setTimeout(' in page


def test_dashboard_surfaces_crashed_instance_error_detail(write_config):
    # #313: a bridge that spawns then CRASHES has `error_detail` set (None on success), but the
    # card never rendered it — the failure reason was invisible (a silent dead card). The
    # `detailOf(name)` helper already returns the instance's error_detail; the card must both
    # GATE on it (x-show — error_detail is only set on ERROR/CRASHED, so presence == a failure
    # to surface) AND RENDER it (x-text, which auto-escapes — no XSS from the captured stderr
    # tail). This is distinct from `errorOf` (a transient ACTION error, already shown).
    page = _client(write_config).get("/").text
    # detailOf must be USED in the markup (it was defined-but-unused before), keyed per project.
    assert re.search(r"x-show=\"detailOf\(\s*'alpha'\s*\)\"", page)  # gated on the failure reason
    assert re.search(r"x-text=\"detailOf\(\s*'alpha'\s*\)\"", page)  # and actually displayed


def test_dashboard_has_readiness_panel(write_config):
    # Readiness is now a header pill (severity-aware: "blocking" vs "check(s)") that
    # opens a collapsible panel titled "Before you start a session". The pill logic
    # + the /api/doctor wiring must ship. TASK-291: the pill shows in every state
    # (see test_readiness_pill_shows_every_state).
    resp = _client(write_config).get("/")
    assert "Before you start a session" in resp.text  # the collapsible panel title
    assert "readinessBlockers()" in resp.text  # severity split: blocking vs warning
    assert "readinessWarnings()" in resp.text
    assert "blocking" in resp.text  # the solid-red pill copy
    assert "loadReadiness" in resp.text
    assert "/api/doctor" in resp.text


def test_readiness_pill_shows_every_state(write_config):
    # TASK-291: the header pill used to render only with an issue, so "all passed" and
    # "the checks never ran" looked the same. It must now render unconditionally (no
    # x-show gate), with a passed count and a distinct "Checks not run" state, and a
    # failed load must clear the earlier rows. The browser behaviour is pinned in
    # tests/e2e/test_readiness_e2e.py; this guards the shipped markup + script.
    page = _client(write_config).get("/").text
    pill = re.search(r'<button[^>]*data-test="readiness-pill"[^>]*>', page, re.S)
    assert pill, "the readiness pill hook is missing"
    assert "x-show" not in pill.group(0)  # never hidden: every state is visible
    assert ':data-state="readinessState()"' in pill.group(0)
    assert "readinessState()" in page and "readinessPillText()" in page
    assert '" checks passed"' in page  # the calm all-green pill text
    assert 'if (st === "unavailable") return "Checks not run";' in page  # never a pass
    # The summary names why the run failed; the pill carries its scope for a screen reader.
    assert 'return "Checks not run" + (this.readiness.error ? ": "' in page
    assert 'class="visually-hidden">System readiness:</span> <span' in page
    # Both failure paths of the loader report "not run", and busy always resets.
    load = page[page.index("async loadReadiness() {") :]
    load = load[: load.index("_readinessFailed(why) {")]
    assert 'if (!r.ok) { this._readinessFailed("the server answered HTTP "' in load
    assert "} catch (e) {\n          this._readinessFailed(" in load
    assert "finally { clearTimeout(timer); this.readiness.busy = false; }" in load
    # A hung run cannot stay "Checking…" for good: one deadline for every browser (no
    # AbortSignal.timeout feature test with a no-deadline fallback).
    assert "setTimeout(() => ctrl.abort(), this.readiness.timeoutMs)" in load
    assert 'fetch(ROOT + "/api/doctor", { signal: ctrl.signal })' in load
    assert "AbortSignal.timeout(" not in load
    assert "timeoutMs: 60000," in page
    # A failed run drops the stale rows, so an old pass cannot survive a failed re-check.
    failed = page[page.index("_readinessFailed(why) {") :]
    assert "this.readiness.checks = [];" in failed[: failed.index("},")]
    # "passed" needs a non-empty list and ok=true; the unavailable branch precedes it.
    state = page[page.index("readinessState() {") :]
    state = state[: state.index("},")]
    assert '!r.checks.length || !r.ok) return "unavailable"' in state
    assert state.index('"unavailable"') < state.index('return "passed"')
    for hook in ("readiness-panel", "readiness-summary", "readiness-unavailable", "readiness-row"):
        assert f'data-test="{hook}"' in page
    # The one live region sits in the header beside the pill, outside the collapsed panel
    # and any x-show, so the first result and each re-check result is announced.
    header = page[page.index('data-test="readiness-pill"') : page.index("</header>")]
    live = re.search(r'<span[^>]*data-test="readiness-live"[^>]*>', header, re.S)
    assert live and 'role="status"' in live.group(0)
    assert "x-show" not in live.group(0)
    assert 'x-text="readinessLiveText()"' in live.group(0)
    live_hooks = [
        m.group(1)
        for m in re.finditer(r'<[a-z]+[^>]*data-test="(readiness-[a-z-]+)"[^>]*>', page, re.S)
        if 'role="status"' in m.group(0)
    ]
    assert live_hooks == ["readiness-live"]  # no second region inside the hidden panel
    # AA text on the outline-warning pill: emphasis token at rest, black once filled.
    # The measured ratios are pinned in tests/e2e/test_readiness_e2e.py.
    assert (
        ".btn.readiness-pill.btn-outline-warning { color: var(--tblr-warning-text-emphasis); }"
        in page
    )
    assert ".btn.readiness-pill.btn-outline-warning:is(:hover, :active, :focus-visible)" in page
    assert 'class="btn btn-sm readiness-pill"' in page
    assert 'aria-controls="readiness-panel"' in page and 'id="readiness-panel"' in page


def test_readiness_vocab_is_unified_and_scoped(write_config):
    # UX-07: both pre-launch warning systems share ONE user-facing term ("readiness
    # checks"), distinguished by scope wording — the header pill is System-wide
    # ("affects every launch"), the per-project pill is "for this project". The jargon
    # word "preflight" is gone from visible copy; internal preflight* names/routes/
    # test hooks (data-test="preflight-pill", preflightWarnCount, /api/.../preflight)
    # intentionally stay, so this asserts the rendered COPY, not the identifiers.
    page = _client(write_config).get("/").text
    # header (global) readiness pill now carries the System-wide scope cue
    assert "System readiness" in page
    assert "affects every launch on this host" in page
    # per-project pill: scoped tooltip (pluralized to match the pill, no literal "(s)")
    # + the per-project "Readiness checks" detail heading
    assert "=== 1 ? ' readiness check' : ' readiness checks'" in page
    assert "for this project before launch" in page
    assert "Readiness checks for" in page
    # the detail group is programmatically labelled by its heading (a11y association)
    assert 'aria-labelledby="readiness-detail-head-alpha"' in page
    assert 'id="readiness-detail-head-alpha"' in page
    # the pill's visible token is pluralized check/checks — the bare "preflight" text node is gone
    assert "=== 1 ? 'check' : 'checks'" in page


def test_project_readiness_pill_shows_not_run_instead_of_hiding(write_config):
    # TASK-489: a per-project check run that failed or returned no rows shows a visible
    # "Checks not run" pill (click re-runs it), never the silent all-good row. The
    # behaviour itself is pinned in tests/e2e/test_project_readiness_e2e.py.
    page = _client(write_config).get("/").text
    assert 'data-test="preflight-unavailable"' in page
    assert "x-show=\"preflightState('alpha') === 'unavailable'\"" in page
    assert "@click=\"recheckPreflight('alpha')\"" in page
    assert "x-show=\"preflightState('alpha') === 'warning'\"" in page
    assert "Checks not run" in page
    # Both loaders record why a run failed, and each of the two has a deadline.
    assert 'this._preflightFailed(name, "the server answered HTTP " + res.status);' in page
    assert 'this._preflightFailed(name, "the request failed or timed out");' in page
    assert 'this._allPreflightFailed(seqs, "the request failed or timed out");' in page
    assert page.count("setTimeout(() => ctrl.abort(), this.preflightTimeoutMs);") == 2
    # A failed run keeps the earlier result (the MCP soft-block fails closed), and the
    # save paths set the block and supersede in-flight requests BEFORE their reload, so a
    # failed reload or a pre-write answer cannot leave the gate open. The behaviour is
    # pinned in tests/e2e/test_config_mgmt_e2e.py (the mcp_gate tests).
    assert "delete this.preflight[name]" not in page
    assert (
        page.count(
            "this.mcpBlockUntilReloaded[c.project] = true; this._preflightTake(c.project); "
            "await this._loadMcp(gen); await this.loadPreflight(c.project); }"
        )
        == 2
    )
    # Only the newest request's answer lands, on the success and the failure path.
    assert "if (seq !== this._preflightSeq[name]) return false;  // a newer request owns" in page
    assert page.count("if (seq !== this._preflightSeq[name]) return false;") == 2
    assert "if (!applied) return;" in page
    # An applied batch answer was sent after any write, so it clears the write's block.
    assert "delete this.mcpBlockUntilReloaded[n];" in page
    assert "if (seqs[n] !== this._preflightSeq[n]) continue;  // a newer request owns" in page
    # The old silent-on-failure paths are gone.
    assert "advisory — pill hides on failure" not in page
    assert "advisory — leave per-project pills hidden" not in page


def test_dashboard_has_bg_agent_dispatch_and_stop_controls(write_config):
    # BG-4 (redesign): background agents are now launched as the "Background"
    # outcome in the per-project launch popover (_launchDetached -> POST /api/agents,
    # with an optional "also register on claude.ai"), and stopped via the per-row
    # Stop button (stopAgent -> DELETE /api/agents/{id}) in the unified Active list.
    page = _client(write_config).get("/").text
    assert "Background" in page  # the launch-mode label
    assert "_launchDetached" in page  # routes the background launch
    assert "also register on claude.ai" in page  # the claude.ai opt-in checkbox
    assert "stopAgent" in page and "agentStopping" in page  # per-row stop control
    assert "/api/agents" in page


def test_dashboard_has_interrupted_status_logic(write_config):
    # The "interrupted vs stopped" distinction (a bridge that ended without a Stop)
    # is derived client-side from intentional_stop; the helper + state map + the card
    # note must ship in the page.
    resp = _client(write_config).get("/")
    assert "displayStatus" in resp.text
    assert "interrupted:" in resp.text  # present in the STATUS_* maps
    assert "statusNote" in resp.text  # the recoverable-state nudge


def test_dashboard_pty_bridge_is_resumable(write_config):
    # Regression (true-resume reachability): a stopped pty bridge must keep its Resume
    # button — it is the only path to POST /resume -> spawn(resume=True) ->
    # `claude --continue`. Without it only "Start bridge" shows, which is a fresh
    # session with no --continue.
    #
    # This used to assert `i.resume_mode === "pty"` appeared in the page, because pty was
    # carved out of an environment_id gate. #1145 deleted that gate outright, so the
    # carve-out is gone too — pty rows are resumable now for the same reason every other
    # ended row is. Assert the property (a status-only gate, which cannot exclude a pty
    # row) rather than a string that could drift into an unrelated function and keep the
    # test green while testing nothing.
    #
    # Anchored to isResumable's own body rather than searched page-wide: that return
    # line is generic enough that some future `isEnded` helper could carry it verbatim
    # while isResumable itself grew an early return excluding pty rows — the test would
    # stay green while the thing it guards had broken. Slicing the function is the same
    # drift the comment above warns about, applied to this assertion too.
    page = _client(write_config).get("/").text
    gate = page.split("isResumable(key) {", 1)[1].split("},", 1)[0]
    assert 'return i.status === "stopped" || i.status === "crashed";' in gate


def test_dashboard_flags_a_resume_the_cap_will_decline(write_config):
    """Say a Resume cannot run BEFORE the click, not only after (#1145 follow-up).

    Standard bridges are capped at one live per project and the cap RETURNS the live
    bridge rather than raising, so a Resume against a stopped sibling revives nothing.
    #1145 made the server report that honestly; this surfaces it up front.

    This guard could not work before #1144: the project-keyed map structurally could not
    hold a stopped row and its live sibling at the same time, so the predicate returned
    null every time. It is only satisfiable now that rows key by instance_id.

    The server's ``created === false`` handling stays in place regardless — a client-side
    prediction must never be the only thing between the operator and a false success.
    """
    page = _client(write_config).get("/").text
    assert "resumeBlockedReason(key) {" in page
    # The reason is VISIBLE text, not a tooltip: a disabled control's title never fires
    # on touch, and this is a phone-first product.
    assert 'data-test="resume-blocked"' in page
    # "/ resumable" in the group label means resumable NOW.
    assert "this.endedBridges().some((i) => !this.resumeBlockedReason(i.rk))" in page

    # NOTE on assertion style: the two substring pins below (`some(...)` above and the
    # click short-circuit) are brittle BY DESIGN — a rename or reflow breaks them with no
    # behaviour change, which is the point: this guard was deleted once for being
    # unfireable, so a rewrite should force a re-read rather than pass silently. The
    # load-bearing, property-based assertions are the `:disabled` absence (a whole class
    # of markup) and the created===false backstop.

    # a11y: the Resume control must stay FOCUSABLE (aria-disabled), never `disabled` —
    # a disabled button leaves the tab order, so a keyboard or screen-reader user lands
    # on Forget having never been told Resume existed, let alone why it cannot run.
    button = page.split('data-test="resume-session"', 1)[1].split(">", 1)[0]
    assert ":aria-disabled=" in button
    assert ":aria-describedby=" in button
    assert ":disabled=" not in button, "disabled removes the control from the tab order"

    # The status note must not tell you to Resume while Resume is blocked: the two render
    # side by side, so an unconditional " — Resume to continue." puts the opposite
    # instruction next to the reason. Nothing else can catch this — the strings live in a
    # Jinja template, so the coverage gate sees no change when they revert.
    assert 'const tail = this.resumeBlockedReason(name) ? "." : " — Resume to continue.";' in page

    # A blocked activation must be perceivable, not a silent no-op: `.btn.disabled` sets
    # pointer-events:none, so Enter/Space is the only path that reaches the handler.
    assert "refuseResume(key) {" in page
    assert "refuseResume(i.rk) || resume(i.rk)" in button

    # The server-side backstop is untouched: the prediction supplements it, never replaces it.
    assert "if (body.created === false) {" in page


def test_dashboard_resume_not_gated_on_environment_id(write_config):
    """Resume must not require ``environment_id`` (#1145).

    ``resume()`` never reads that field — it re-spawns in the same cwd and the
    bridge-pointer.json drives the reconnection — and the field is not persisted, so a
    card rebuilt from a DB row never carries one. Gating on it meant every stopped
    Server Mode bridge lost its Resume button permanently at the first restart.

    Resumable does not mean resumable *now*: standard bridges are capped at one live per
    project and the cap RETURNS the live bridge instead of raising, so a Resume against a
    stopped sibling is a silent no-op. That case must be explained, not offered.
    """
    page = _client(write_config).get("/").text
    # The gate no longer mentions environment_id in either polarity.
    assert "!!i.environment_id" not in page
    assert "i.environment_id ||" not in page
    # A declined resume (nothing revived — the cap returned the project's already-live
    # bridge) must not be reported as success. The client reads `created`.
    assert "if (body.created === false) {" in page
    # ...and says which card it is about, at "warning" not "info": unlike start()'s
    # idempotent branch, this means the requested action did not happen.
    # ...unconditionally, so a decline that arrived without a `reason` still says
    # something rather than silently snapping the card back to stopped.
    assert 'this.toast(label + ": " + (body.reason || "nothing was resumed"), "warning");' in page
    # The declined body is NOT absorbed. It shares the clicked row's project, so
    # absorbing would write the other instance over that row's slot — the card would
    # vanish and a running one appear in its place, reading as "the resume worked".
    # _absorbRow therefore lives only in the else branch.
    absorbed = page.index("this._absorbRow(body);", page.index("if (body.created === false) {"))
    assert page.index("} else {", page.index("if (body.created === false) {")) < absorbed


def test_dashboard_resume_controls_render(write_config):
    # Redesign: "Start new session" is gone (launching is now "Run Claude here").
    # The Recent / resumable group still offers Resume for a terminated bridge
    # (resume(i.project) -> POST /resume). The hosted resume affordance
    # (resumeHosted) is claustrum-gated and asserted in test_app_hosted.py.
    resp = _client(write_config).get("/")
    assert resp.status_code == 200
    assert ">Resume</button>" in resp.text
    assert "resume(i.rk)" in resp.text  # bridge resume affordance
    assert ">Start new session</button>" not in resp.text  # the start-new button is gone


def test_recent_zone_rows_decoupled_from_live_filter(write_config):
    # #421: the live-session filter chips are about LIVE/active sessions, so the Recent
    # group's ended rows must NOT be gated on activeFilter — otherwise recentCount()
    # (filter-unaware) counts a row the x-show hides ("Recent (1)" with the row invisible).
    # Active-zone rows stay filtered; only the Recent zone is decoupled.
    page = _client(write_config).get("/").text
    assert "Recent / resumable" in page, (
        "Anchor comment not found in rendered HTML — was the Recent zone comment changed?"
    )
    recent_start = page.index("Recent / resumable")
    active, recent = page[:recent_start], page[recent_start:]

    live_filter = re.compile(
        r"activeFilter === 'all' \|\| activeFilter === '(?:browser|detached|desktop)'"
    )
    # Active zone keeps filtering (detached macro row + desktop bridge row).
    assert live_filter.search(active)
    # Recent zone has its ended rows rendered (detached macro + ended-bridge row)…
    assert (
        'badge bg-purple-lt mode-badge me-1">background' in recent
    )  # detached_row(filtered=False)
    assert "resume(i.rk)" in recent  # ended-bridge row still present
    # …but NONE of them carry the live-session-filter x-show.
    assert not live_filter.search(recent)


def test_trust_on_start_replaces_trust_button(write_config):
    # Trust-on-Start: there is NO standalone "Trust directory" button. Instead Start
    # gates on trust — an untrusted dir gets a confirm dialog (with a safety checkbox)
    # that trusts then spawns, like Claude Code's "Do you trust the files in this
    # folder?". Trusted dirs skip the prompt.
    txt = _client(write_config).get("/").text
    assert "Trust directory" not in txt  # the standalone button is gone
    assert "I trust the files in this directory" in txt  # the safety checkbox
    assert "confirmTrustStart(" in txt  # the "Trust & start" handler
    assert 'this.trustState[name] !== "trusted"' in txt  # the start() trust gate


def test_trust_on_start_guards(write_config):
    # Guards (now in the per-project row, rendered by the dashboard loop): the
    # trust-on-start confirm opens on confirmTrust; "Trust & start" stays disabled
    # until the "I trust…" checkbox is ticked; a trusted dir shows a green shield by
    # its name (no prompt needed).
    txt = _client(write_config).get("/").text
    assert "x-show=\"confirmTrust['alpha']\"" in txt  # the trust-on-start confirm
    assert ':disabled="!trustConfirmed[' in txt  # checkbox gates Trust & start
    assert "Trust &amp; start" in txt  # the confirm button copy
    assert "Directory trusted" in txt  # the trusted-shield tooltip


def test_bulk_trust_all_banner_and_handler_present(write_config):
    # #1224 reconciliation: after Claude Code 2.1.232 dropped nested-repo trust inheritance,
    # a projects-root grant no longer covers the git repos under it. A dashboard-level
    # "Trust all" banner (shown only while any project is untrusted) plus its handler let
    # the operator grant every discovered repo its own trust key at once — without the
    # per-row standalone button that trust-on-start deliberately replaced.
    txt = _client(write_config).get("/").text
    assert 'data-test="trust-all-banner"' in txt
    assert 'x-show="anyUntrusted()"' in txt  # banner hidden when everything is trusted
    assert "async trustAll()" in txt  # the bulk handler
    assert "/api/projects/trust-all" in txt  # posts to the bulk route
    assert "Trust directory" not in txt  # still no per-row standalone trust button


def test_dashboard_renders_resume_mode_picker(write_config):
    # Redesign: the Mode picker now lives in the launch popover's "More options"
    # disclosure (Desktop launch, #686). Its JS wiring is platform-independent
    # (DEFAULT_RESUME_MODE seed + the resume_mode posted in the spawn body); the
    # <select> itself is gated on pty_supported (POSIX only).
    resp = _client(write_config).get("/")
    assert resp.status_code == 200
    assert "DEFAULT_RESUME_MODE" in resp.text
    assert "resume_mode:" in resp.text  # posted in the /api/instances body
    # A fresh start on a resumable bridge (Mode picker hidden) must keep the
    # bridge's recorded mode, not silently post the global default.
    assert "existing.resume_mode" in resp.text
    if sys.platform != "win32":
        assert "x-model=\"resumeMode['alpha']\"" in resp.text  # popover More-options picker
        assert "Interactive Session (single-session, true-resume)" in resp.text
        assert "!== 'pty'" in resp.text  # Spawn selector gated off in pty mode
        assert 'id="resume-hint-alpha"' in resp.text  # hint element rendered
        assert 'aria-describedby="resume-hint-alpha"' in resp.text  # a11y wiring


def test_dashboard_transcript_viewer_trigger_and_modal_render(write_config):
    # #431 frontend: every project row carries a "View transcript" trigger wired to
    # openTranscripts, and the read-only viewer modal ships with its session-list +
    # turn-page chrome and the Alpine fetch methods that hit the transcripts API.
    page = _client(write_config).get("/").text
    # Per-project trigger (rendered once per row — alpha/beta/gamma).
    assert 'data-test="transcript-trigger"' in page
    assert "openTranscripts('alpha')" in page
    assert "</svg>Transcript" in page  # the trigger's visible label
    # The viewer modal + its session/turn affordances.
    assert 'data-test="transcript-modal"' in page
    assert 'data-test="transcript-session"' in page  # session-list rows
    assert 'data-test="transcript-turn"' in page  # rendered turn cards
    assert 'data-test="transcript-load-more"' in page  # pagination control
    assert 'data-test="transcript-empty"' in page  # empty state
    assert 'data-test="transcript-error"' in page  # error state
    # "Load more" is hidden when next_cursor is exhausted (null).
    assert "transcripts.nextCursor !== null" in page
    # Alpine fetch wiring: the methods + the transcripts API path ship in the page.
    assert "async openTranscripts(name)" in page
    assert "async openTranscriptSession(session)" in page
    assert "async loadMoreTranscriptTurns()" in page
    assert '"/transcripts"' in page  # session-list endpoint suffix
    assert '"/transcripts/"' in page  # per-session endpoint suffix
    # 401 → bounce to login (copied from the usage/config fetchers).
    assert page.count('window.location.assign(ROOT + "/login")') >= 1


def test_dashboard_transcript_position_indicator(write_config):
    # Backlog TASK-268: the paged viewer rendered no position, so a long transcript paged
    # blind. It now shows "showing X of Y turns" from the endpoint's post-filter total and
    # puts the remaining count on Load more. The browser behaviour is pinned by
    # tests/e2e/test_transcript_e2e.py; this pins the wiring that must ship in the page.
    page = _client(write_config).get("/").text
    # A polite live region, rendered for the paged list only (the live tail polls, so its
    # count must stay out of a live region or it would announce every poll).
    assert (
        '<span data-test="transcript-position" role="status" aria-live="polite"\n'
        '                      x-show="!transcripts.live" x-text="transcriptPositionLabel()">'
    ) in page
    # The position line sits OUTSIDE the loading gate, so the live region stays in the
    # accessibility tree across a reload instead of being display:none when it updates.
    assert page.index('data-test="transcript-position"') < page.index(
        '<div x-show="!transcripts.loading">'
    )
    # The separator dot is outside the region, so an announcement starts with "showing".
    assert '<span aria-hidden="true"' in page
    assert "x-show=\"!transcripts.live && transcriptPositionLabel() !== ''\">·</span>" in page
    assert "transcriptPositionLabel() {" in page
    assert 'if (t.loading || (t.total === 0 && t.error)) return "";' in page
    assert 'const noun = (t.appliedQ ? " matching" : "")' in page
    # A search with no hits is announced too: the visual empty states are not live regions.
    assert 'if (t.total === 0) return "0" + noun;' in page
    assert 'return "showing " + t.turns.length + " of " + t.total + noun;' in page
    # "matching" and Load more follow the APPLIED search, recorded per request (and per
    # live re-derive), never the box text that may wait on the debounce or be too short.
    assert 'appliedQ: "",' in page
    assert page.count("t.appliedQ = this._transcriptTerm();") == 2
    assert 'if (t.appliedQ) qs += "&q=" + encodeURIComponent(t.appliedQ);' in page
    # Load more names what is left, in the direction of the current sort.
    assert '<span x-text="transcriptLoadMoreLabel()">Load more</span>' in page
    assert "const left = Math.max(t.total - t.turns.length, 0);" in page
    assert '(t.order === "asc" ? " newer)" : " older)")' in page
    # Load more refreshes the total, so "X of Y" tracks the latest response.
    assert 'if (typeof d.total === "number") t.total = d.total;' in page


def test_dashboard_live_session_row_has_transcript_button(write_config):
    # #866: the live desktop/bridge session row carries its own read-only Transcript
    # trigger (distinct data-test from the project-row one), wired to openTranscripts
    # with the row's project. TASK-488: it is NOT hidden for a worktree-spawn bridge any
    # more, since the project-keyed list and the live set both include worktree sessions.
    page = _client(write_config).get("/").text
    assert 'data-test="transcript-trigger-session"' in page
    assert "openTranscripts(i.project)" in page  # dynamic, per live session
    tag = page[page.rindex("<button", 0, page.index('data-test="transcript-trigger-session"')) :]
    tag = tag[: tag.index(">")]
    assert "x-show" not in tag, "the row's Transcript button must show for every bridge row"
    assert "spawn_mode" not in tag
    assert "i.spawn_mode !== 'worktree'" not in page


def test_dashboard_bridge_session_row_has_live_transcript_button(write_config):
    # Backlog TASK-269: each live session under a bridge gets an in-app Live transcript
    # button next to its id, beside (not instead of) the claude.ai Open link.
    page = _client(write_config).get("/").text
    row = page[page.index('data-test="bridge-session-row"') :]
    row = row[: row.index("</template>")]
    button = row[row.rindex("<button", 0, row.index('data-test="bridge-session-transcript"')) :]
    button = button[: button.index("</button>")]
    # It opens the viewer for THIS session (its project + uuid), not the project list.
    assert '@click="openBridgeSessionTranscript(i.project, bridgeSessionUuid(s))"' in button
    assert 'x-show="bridgeSessionUuid(s)"' in button
    # A <button> with a visible label that its accessible name repeats (WCAG 2.5.3).
    assert button.startswith('<button type="button"')
    assert "Live transcript</button>" in row
    assert ":aria-label=\"'Live transcript of session ' + bridgeSessionShortId(s)\"" in button
    # It sits next to the id, ahead of the uptime + Open group, and the Open link is
    # unchanged: same external target, same claude.ai URL builder.
    assert row.index('x-text="bridgeSessionShortId(s)"') < row.index(
        'data-test="bridge-session-transcript"'
    )
    assert row.index('data-test="bridge-session-transcript"') < row.index('target="_blank"')
    assert ':href="bridgeSessionUrl(s)"' in row
    assert 'return u ? "https://claude.ai/code/" + u : null;' in page
    # One UUID gate serves both destinations.
    assert "bridgeSessionUuid(s) {" in page
    assert "return UUID.test(u) ? u : null;" in page


def test_dashboard_bridge_session_row_has_its_own_metrics_chip(write_config):
    # Backlog TASK-342: each live session under a bridge shows its own CPU/RAM, from the
    # bridge row's instance-keyed sample, and only while a figure exists for it.
    page = _client(write_config).get("/").text
    row = page[page.index('data-test="bridge-session-row"') :]
    row = row[: row.index("</template>")]
    chip = row[row.rindex("<span", 0, row.index('data-test="bridge-session-metrics"')) :]
    chip = chip[: chip.index("</span>")]
    assert 'x-show="bridgeSessionMetricsLabel(i.rk, s)"' in chip  # absent → no chip, never 0
    assert 'x-text="bridgeSessionMetricsLabel(i.rk, s)"' in chip  # x-text, never x-html
    assert ':title="bridgeSessionMetricsTitle(i.rk, s)"' in chip
    assert "tabindex" not in chip  # no new tab stop on every session row
    # The explanation is in reading order for a screen reader, as on the bridge chip.
    assert '<span class="visually-hidden" x-text="bridgeSessionMetricsTitle(i.rk, s)">' in row
    # The lookup matches the session on uuid AND pid, own properties only.
    assert "Object.prototype.hasOwnProperty.call(per, id)" in page
    assert "return e && e.pid === s.pid ? e : null;" in page
    # The help legend tells touch users what the session figure is.
    legend = page[page.index('data-test="help-metrics-legend"') :].split("</li>", 1)[0]
    assert "part of the bridge figure" in legend


def test_dashboard_bridge_session_transcript_selects_the_session(write_config):
    # TASK-269: the button reuses the project list load, then selects the session, so a
    # live session engages the existing tail. A stale load (closed or reopened) is
    # dropped, and a session the list lacks shows a status line instead of a blank view.
    page = _client(write_config).get("/").text
    fn = page[page.index("async openBridgeSessionTranscript(project, session) {") :]
    fn = fn[: fn.index("\n      },")]
    assert "if (t.open || t.loading) return;" in fn
    assert "const listed = this.openTranscripts(project);" in fn
    # The gen is read AFTER openTranscripts bumped it and BEFORE the await: swapped
    # either way, the check would drop every run and the button would never navigate.
    assert fn.index("const listed = this.openTranscripts(project);") < fn.index(
        "const myGen = t.gen;"
    )
    assert fn.index("const myGen = t.gen;") < fn.index("await listed;")
    assert "if (t.gen !== myGen || !t.open || t.session || t.error) return;" in fn
    assert "await this.openTranscriptSession(session);" in fn
    assert 't.jumpMissing = session.split("-")[0];' in fn
    # The note lives in the list view, is a status region, and is reset on every open
    # and on every session pick.
    # The status region is mounted with the modal, outside the loading-gated picker, so
    # filling it is announced.
    region = page.index(
        '<div role="status">\n              <div class="text-secondary small mb-2"'
    )
    assert region < page.index('data-test="transcript-jump-missing"')
    assert page.index('data-test="transcript-jump-missing"') < page.index(
        '<div x-show="!transcripts.loading && !transcripts.error && !transcripts.session"'
    )
    assert 'x-show="transcripts.jumpMissing && !transcripts.session"' in page
    assert 'jumpMissing: "",' in page
    assert page.count('t.jumpMissing = "";') == 2
    # Focus goes back to the bridge row when the session's own button left the DOM.
    assert 't.triggerRow = t.trigger && t.trigger.closest ? t.trigger.closest(".sess-row")' in fn
    assert "const back = this._transcriptFocusTarget(t);" in page


def test_dashboard_transcript_close_focus_fallback_order(write_config):
    # TASK-269: when the session row's button left the DOM, closing the viewer must never
    # drop keyboard focus to the body. The fallback walks the bridge row in a fixed order
    # (a worktree bridge hides its Transcript button, and the sessions toggle hides once
    # the last session ends, so the always-present Logs toggle closes the gap), skips Stop,
    # and ends on the focusable Active sessions heading when the bridge row is gone too.
    page = _client(write_config).get("/").text
    fn = page[page.index("_transcriptFocusTarget(t) {") :]
    fn = fn[: fn.index("\n      },")]
    assert fn.index("if (t.trigger && t.trigger.isConnected) return t.trigger;") < fn.index(
        "if (!t.triggerRow) return t.trigger;"
    )
    order = '["bridge-sessions-toggle", "transcript-trigger-session", "bridge-logs-toggle"]'
    assert f"const order = {order};" in fn
    assert "stop-session" not in fn
    # Shown and enabled: a hidden or disabled control can't take focus.
    assert "el.isConnected && el.offsetParent !== null && !el.disabled" in fn
    assert fn.index("if (t.triggerRow.isConnected) {") < fn.index("const order")
    assert fn.rstrip().endswith(
        "return document.querySelector('[data-test=\"active-zone-heading\"]');"
    )
    # Every fallback target exists on the page, and the heading is focusable by script
    # but stays out of the tab order.
    for name in ("bridge-sessions-toggle", "transcript-trigger-session", "bridge-logs-toggle"):
        assert f'data-test="{name}"' in page
    assert '<h2 tabindex="-1" data-test="active-zone-heading">Active sessions</h2>' in page


def test_dashboard_transcript_content_uses_x_text_not_x_html(write_config):
    # CRITICAL safety (#431): turn content is server-redacted but still untrusted
    # agent/user output — rendering it as HTML would be stored XSS. The turn body MUST
    # use x-text, and the dashboard must carry no x-html anywhere near the turn render.
    page = _client(write_config).get("/").text
    assert 'x-text="t.content"' in page  # turn body bound via x-text
    # No x-html DIRECTIVE anywhere on the page — the attribute form is the XSS sink
    # (a literal "x-html" inside prose/comments isn't, so match the binding, not the word).
    assert "x-html=" not in page and "x-html =" not in page
    # role / model / timestamp are likewise x-text-bound, never interpolated as HTML.
    # (The role badge renders "you" for user turns, so match the x-text binding by prefix.)
    assert 'x-text="t.role' in page
    assert 'x-text="t.model"' in page


def test_dashboard_transcript_live_is_single_list(write_config):
    # #614 Part 2 follow-up (0.12.9): a LIVE session is ONE unified, tailing transcript —
    # not a separate "live tail" box alongside a static list. Regression guards for the
    # duplication / divergence / ordering / label / fragile-key bug set.
    page = _client(write_config).get("/").text
    # Single list: there is exactly ONE turn x-for, over transcripts.turns. The old
    # separate tail loop (x-for over tailTurns, keyed 'tail-'+i) must be gone.
    assert page.count('data-test="transcript-turn"') == 1  # one rendered turn card block
    assert "transcripts.tailTurns" not in page  # the second list is gone
    assert ":key=\"'tail-' + i\"" not in page  # ...and so is its fragile index key
    # The live header is just a badge strip (no turns of its own); turns render in the
    # single list below. It shows only while live.
    assert 'data-test="transcript-tail"' in page
    assert 'x-show="transcripts.live"' in page
    assert 'data-test="transcript-tail-live"' in page
    # New live turns flow through tailRaw (the oldest-first master) into the one list via
    # _rebuildLiveTurns, which honors the active sort + search.
    assert "transcripts.tailRaw" in page
    assert "_rebuildLiveTurns()" in page
    assert "_liveMatch(" in page  # search filters the live list client-side
    # Sort toggle flips in place while live (no re-fetch); both label + aria-label
    # describe the same STATE (the old aria-label described the opposite ACTION).
    assert "if (t.live) this._rebuildLiveTurns();" in page  # flip re-derives, no re-fetch
    assert "transcripts.order === 'asc' ? 'Sorted oldest first' : 'Sorted newest first'" in page
    assert "transcripts.order === 'asc' ? 'Oldest first' : 'Newest first'" in page
    # Stable keys, not the bare index (#720): the single list keys on the per-turn _key
    # when present (live), else a timestamp+role+index composite. The old `:key="i"` is
    # gone. The fallback lives in keyOf() (#533: the CSP-build parser has no `??`, and
    # `||` would wrongly discard a legitimate _key of 0).
    assert ':key="keyOf(t, i)"' in page
    assert "t._key !== undefined && t._key !== null" in page  # falsy-0 _key preserved
    assert '(t.timestamp || "") + ":" + t.role + ":" + i' in page
    assert ':key="i"' not in page
    # Live path bumps t.gen before starting the tail (it no longer calls the paged loader
    # that used to do it) so an in-flight non-live fetch from a prior session is gen-voided
    # and can't write its stale turns over the live view.
    assert "t.gen = (t.gen || 0) + 1;\n          t.turns = []" in page
    # Idle polls (no new turns, no reset) must NOT trigger the O(n) rebuild; the rebuild is
    # gated on the master actually changing.
    assert "if (changed) this._rebuildLiveTurns();" in page
    # closeTranscripts clears tailOffset + tailTruncated alongside the other live-state
    # fields (matching backToTranscriptList) so the two teardown paths don't diverge.
    assert (
        "t.live = false; t.tailRaw = []; t.tailOffset = 0; t.tailKey = 0; "
        't.tailError = ""; t.tailTruncated = false;  // clear live state on close'
    ) in page


def test_dashboard_live_tail_cap_bounds_tailraw(write_config):
    # issue 735: tailRaw was append-only with no bound; a long-running session could grow
    # the array and DOM unbounded. The poll loop now front-splices tailRaw to MAX_TAIL_TURNS
    # after each push, and sets tailTruncated=true so the header can show a visible notice
    # ("showing last N turns") rather than silently dropping history.
    page = _client(write_config).get("/").text
    # The cap constant must be defined in the script.
    assert "const MAX_TAIL_TURNS = 1000;" in page
    # tailTruncated field is declared on the transcripts state object.
    assert "tailTruncated: false" in page
    # After each push the poll loop slices tailRaw to the cap when it grows over the limit.
    assert "t.tailRaw.length > MAX_TAIL_TURNS" in page
    assert "t.tailRaw = t.tailRaw.slice(t.tailRaw.length - MAX_TAIL_TURNS);" in page
    assert "t.tailTruncated = true;" in page
    # On file-rotation (d.reset) the master is replaced from scratch — tailTruncated resets.
    assert "t.tailTruncated = false; changed = true;" in page
    # A visible indicator (not a silent drop): the cap span uses x-show on tailTruncated.
    assert 'data-test="transcript-tail-cap"' in page
    assert 'x-show="transcripts.tailTruncated"' in page
    # Directives reference the SCOPED mirror (CSP-build-safe, issue 533), which is
    # initialized from the JS constant.
    assert "maxTailTurns: MAX_TAIL_TURNS" in page
    assert "'— showing last ' + transcripts.maxTailTurns + ' turns'" in page
    # live→ended on a CAPPED tail hands off to the paged backend path — a capped list
    # can't pose as the complete static transcript (and hiding the live card hides the
    # truncation banner), so the ended view reloads from the start instead.
    assert (
        "if (t.tailTruncated) { t.tailTruncated = false; this.loadTranscriptTurnsFromStart(); }"
        in page
    )


def test_clone_cancel_has_confirm_before_cancel_dialog(write_config):
    # #659 item 3: the dedicated "Cancel clone" button arms an inline confirm rather than
    # aborting outright — cancel discards a partial download, so a stray click shouldn't
    # destroy it. The button calls promptCancelClone(); the confirm shows a destructive
    # "Yes, cancel clone" + a non-destructive "Keep cloning", mirroring the trust/bypass
    # confirms. The button hides while the confirm is open so the inline Yes/No is the
    # only live control.
    page = _client(write_config).get("/").text
    assert "promptCancelClone()" in page  # the button arms the confirm, not a direct cancel
    assert 'x-show="np.confirmCancel"' in page  # the inline confirm dialog
    assert ">Yes, cancel clone<" in page
    assert ">Keep cloning<" in page
    assert 'x-show="np.cloning && !np.confirmCancel"' in page  # button hides under the confirm


def test_clone_reattach_badge_present_for_cross_tab(write_config):
    # #659 item 4: a clone started in another tab reattaches here and shows a badge marking
    # it as started elsewhere. The badge is gated on np.cloning && np.reattached so it
    # auto-hides the moment the clone settles.
    page = _client(write_config).get("/").text
    assert 'x-show="np.cloning && np.reattached"' in page
    assert "started in another tab" in page
    assert 'aria-live="polite"' in page  # the reactive badge is announced to assistive tech


def test_clone_reattach_is_detach_only(write_config):
    # #659 item 4: a tab that reattached to a clone started ELSEWHERE must not server-cancel
    # it when its panel closes/resets — it didn't start the job. reattachActiveClones installs
    # the watch with detachOnly=true; a deliberate "Cancel clone" still tears it down via the
    # direct cancel POST in cancelClone (gated on _cloneDetachOnly).
    page = _client(write_config).get("/").text
    assert "/* detachOnly */ true" in page  # reattach watch is detach-only
    assert "this._cloneDetachOnly && this._cloneJobId" in page  # confirmed Cancel still POSTs


def test_dashboard_actions_deref_displayed_instance_id(write_config):
    """Name-keyed actions pin the DISPLAYED row's instance_id at click time (#778).

    Re-resolving a project name server-side can drift to a bridge registered after
    the client's last poll (Greptile P1s on #797) — so Stop/Resume/Forget/QR and the
    log/pty websockets all deref ``bridgeIdOf(name)`` (instance_id of the rendered
    row). There is NO name fallback: the only id-less row is start()'s optimistic
    placeholder — an identity not yet minted — so actions on it refuse with a toast
    (``_requireBridgeId``) instead of letting the server re-resolve the name onto a
    possibly-hidden other bridge.
    """
    page = _client(write_config).get("/").text
    assert "bridgeIdOf(key) {" in page  # the deref helper ships (key-aware, #779)
    assert ".instance_id || null; }" in page  # no name fallback — null means refuse
    # Every action entry point routes through the refuse-while-unminted guard:
    # resume / stop / forget / log-tail ws / pty-screen ws.
    by_name = page.count("this._requireBridgeId(name)")
    by_key = page.count("this._requireBridgeId(key)")
    assert by_name + by_key >= 5
    assert "still starting — try again in a moment" in page  # the refusal is explained
    # No raw project-name identity remains on the instance API/ws call sites.
    assert 'fetch(ROOT + "/api/instances/" + encodeURIComponent(name)' not in page
    assert '"/ws/pty-screen/" + encodeURIComponent(name)' not in page
    assert '"/ws/bridge-log/" + encodeURIComponent(name)' not in page


def test_dashboard_multi_session_client_plumbing(write_config):
    """The client splits pty sessions out of the project-keyed map (#779).

    N interactive sessions per project render as id-keyed rows (rk = instance_id)
    beside the single standard bridge; a pending pty launch shows an explicit stub;
    spawn advisories (warnings[]) surface as toasts.
    """
    page = _client(write_config).get("/").text
    # The fold: pty rows go to the flat id-keyed collection, standard rows to the
    # rk-keyed map — neither is keyed by project (#1143).
    assert "ptySessions" in page
    assert 'if (i.resume_mode === "pty") pty.push(i); else next[i.rk] = i;' in page
    assert "_stamp(i) { i.rk = i.instance_id || i.project; return i; }" in page
    # Rows key by rk in both zones (the project name is not unique any more).
    assert page.count(':key="i.rk"') == 2  # Active + Recent bridge loops
    # Pending interactive-launch stub (no row exists until the POST returns).
    assert 'data-test="pty-pending-row"' in page
    assert "Starting interactive session…" in page
    # Spawn advisories from the outcome keys (#778) surface as toasts.
    assert 'for (const w of body.warnings || []) this.toast(w, "warning");' in page
    assert "body.created === false && body.reason" in page
    # Session-shape chips: interactive + worktree markers on the row head.
    assert ">interactive</span>" in page
    assert ">worktree</span>" in page
    # Project-level rollups see the split-out pty collection too (Greptile P2s on #800):
    # the restart-impact count includes live interactive sessions, and _absorbRow drops
    # a stale project-keyed placeholder from the id index.
    assert "const pty = this.ptySessions.filter((s) => liveStatuses.includes(s.status));" in page
    assert "delete this._byId[body.project];" in page


def test_dashboard_live_bridge_row_shows_the_running_claude_version(write_config):
    """The live bridge card carries an instance-keyed `claude` version label (#1275).

    Guarded on the value itself, so a bridge whose version could not be resolved renders
    nothing rather than an "unknown" placeholder — and bound to `i.claude_version` rather
    than to the project, since co-located bridges can run different releases (#1109).
    """
    page = _client(write_config).get("/").text
    assert 'data-test="bridge-claude-version"' in page
    assert 'x-show="i.claude_version"' in page
    # The label reads on its own ("claude 2.1.251"), so the meaning survives without the
    # tooltip — a `title` never fires on touch and a non-interactive span can't be focused,
    # which would leave a bare "v2.1.251" adrift for keyboard and screen-reader users.
    # The ternary keeps `textContent` EMPTY (not "claude null") while the row is hidden, so
    # the data-test hook can't hand an E2E assertion a version that isn't there.
    assert "x-text=\"i.claude_version ? 'claude ' + i.claude_version : ''\"" in page
    # The LIVE loop only. A stopped bridge has no running process to report a version for,
    # so a Recent-zone copy of this label could only ever show a stale one.
    assert page.count('data-test="bridge-claude-version"') == 1


def test_dashboard_live_bridge_row_shows_the_task_limit_alert(write_config):
    """A running bridge card shows refusals of its task limit (TASK-589), live rows only."""
    page = _client(write_config).get("/").text
    assert page.count('data-test="bridge-task-limit-alert"') == 1
    assert 'x-text="taskLimitAlertOf(i.rk)"' in page
    assert 'x-show="taskLimitAlertOf(i.rk)"' in page
    assert "(this.rowOf(key) || {}).task_limit_alert || null" in page


def test_dashboard_never_keys_bridge_rows_by_project(write_config):
    """No SERVER row may be keyed by project name (#1143).

    A project contributes several standard rows since #1109. On the common shape a
    project-keyed map did not merely lose rows, it kept the wrong one: a pid-less
    stopped row is carded in rediscover's third pass, after every live one, so the
    RUNNING bridge was the row dropped and the dashboard reported "nothing running"
    while a bridge was alive.

    The one sanctioned project-keyed write is start()'s optimistic placeholder, whose
    instance_id is not minted yet (`_stamp` falls its rk back to the project name) —
    do not "fix" that one to satisfy the title.

    Caveat on strength: the negative assertion below is textual, so an equivalent
    spelling (`const k = i.project; next[k] = i`) would slip past it. It stops the
    literal regression and a careless revert, not a determined rewrite. The predecessor
    of this test pinned the buggy line *verbatim as correct*, which is why #1109 and
    #1118 could invalidate its assumption without turning anything red — that is the
    failure this test exists to not repeat.
    """
    page = _client(write_config).get("/").text
    # The regression itself, and any equivalent reintroduction.
    assert "next[i.project]" not in page
    assert "this.instances[body.project] =" not in page
    # The positive pin for the fold lives HERE too, not only in the neighbouring test:
    # relaxing one assertion elsewhere must not leave the fold unguarded.
    assert 'if (i.resume_mode === "pty") pty.push(i); else next[i.rk] = i;' in page
    # Rows are absorbed under their own identity.
    assert "this.instances[body.rk] = body;" in page
    # "The standard bridge for this project" is answered by an explicit helper rather
    # than by whichever row a map collapse happened to keep.
    assert "standardFor(name) {" in page

    # Deliberately NOT pinned here: the bodies of rowOf / runningCountFor / the
    # stopping-preservation loop / the optimistic-placeholder guard. Asserting those
    # verbatim pins SPELLING, not behaviour — a reflow or a rename turns them red with
    # nothing changed, while the failure that actually produced #1143 was a line staying
    # byte-identical as the invariant under it stopped holding. The negative assertions
    # above are the durable half; the HTTP-level test in test_app_instances.py
    # (test_instances_serves_every_standard_row_for_one_project) is what pins the
    # property itself and would survive a client rewrite.


def test_dashboard_bounds_optimistic_stopping_row(write_config):
    """A preserved optimistic "stopping" row must age out, and only on confirmations (#1146).

    `refresh()` keeps a locally-optimistic "stopping" row alive until the server confirms
    it is gone. Unbounded, a row the server had genuinely dropped (failed DELETE leaves it
    "stopping"; then it is forgotten elsewhere or pruned as a phantom) was re-preserved on
    every poll forever, unclearable — isResumable is false so no Forget renders, and Stop
    would 404. That is the misleading state the fail-closed invariant exists to prevent.

    Two properties matter and both are asserted below:

    1. A bound exists, with the values that are the actual product decision.
    2. It only advances on a poll where /api/instances ANSWERED and omitted the row.
       A backend that stopped answering is not a backend confirming the row is gone, so
       the counting must sit inside the `iRes.ok` branch, and the wall clock alone must
       not be sufficient (an outage spends it for free) — hence the ANDed poll floor.

    Strength caveat, same as the neighbouring #1143 test: this is textual, so a rewrite
    that preserves behaviour under different spelling turns it red, and an equivalent
    unbounded rewrite could slip past the negative. There is no JS harness in the unit
    suite; the rendered script is the only surface Python can reach. The value assertions
    are the durable half — they are what a careless "simplify the loop" revert would drop.
    """
    page = _client(write_config).get("/").text

    # 1. The bound, and its values.
    assert "STOPPING_ABSENT_MS: 30000," in page
    assert "STOPPING_ABSENT_POLLS: 2," in page
    # ANDed, not OR: the poll floor is what survives an outage that spent the clock.
    assert ">= this.STOPPING_ABSENT_POLLS &&" in page
    # The exact unbounded line this fixes — a revert must not pass.
    assert (
        'if (this.instances[k] && this.instances[k].status === "stopping" && !next[k]) '
        "next[k] = this.instances[k];"
    ) not in page

    # 2. Counting happens only on a successful /api/instances response. The preservation
    # loop must fall between the `iRes.ok` gate and the next response's gate; outside it,
    # an outage would age rows out on the clock alone.
    i_ok = page.index("if (iRes.ok) {")
    s_ok = page.index("if (sRes.ok)")
    assert page.count("row._absentPolls++") == 1
    assert i_ok < page.index("row._absentPolls++") < s_ok


@pytest.mark.skipif(sys.platform == "win32", reason="the pty launch controls are POSIX-only")
def test_launch_popover_pty_worktree_controls(write_config):
    """The Spawn picker applies to interactive sessions; the collision hint warns (#779).

    pty honors same-dir/worktree (worktree = `claude --worktree`), so the picker is no
    longer hidden in pty mode; only the standard-only `session` option is disabled
    (and coerced away). The no-worktree collision hint warns without blocking. The
    whole block is `pty_supported`-gated markup, so it never renders on Windows.
    """
    page = _client(write_config).get("/").text
    # The old pty gate hid the whole Spawn column — it must be gone.
    assert '''x-show="(resumeMode['alpha'] || defaultResumeMode) !== 'pty'"''' not in page
    # `session` stays standard-only: disabled in pty mode, coerced back to same-dir.
    assert "coercePtySpawn(" in page
    assert '''=== 'pty'"''' in page  # the :disabled gate renders
    # The warn-don't-block collision hint (git projects, where worktree is offered).
    assert 'data-test="pty-collision-hint"' in page
    assert "choose\n                              Spawn: worktree to isolate this one." in page


# --- Interactive Session mode-picker gate: _pty_supported (#914) ---


def test_pty_supported_true_on_posix(monkeypatch):
    monkeypatch.setattr(app_mod.sys, "platform", "linux")
    assert app_mod._pty_supported() is True


def test_pty_supported_on_windows_reflects_conpty_keeper(monkeypatch):
    # On Windows the picker offers Interactive Session only when the ConPTY keeper (pywinpty)
    # is present; without it a `launch_mode: pty` request would fall back to Server Mode.
    monkeypatch.setattr(app_mod.sys, "platform", "win32")
    monkeypatch.setattr(app_mod, "_conpty_keeper_available", lambda: True)
    assert app_mod._pty_supported() is True
    monkeypatch.setattr(app_mod, "_conpty_keeper_available", lambda: False)
    assert app_mod._pty_supported() is False
