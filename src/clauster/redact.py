"""Redaction + ANSI stripping for the WebSocket bridge-log stream (feature 6).

Per decision D11 the bridge log is *hybrid*: verbatim on disk, redacted over the
WebSocket. So whatever ``redact_session_url`` is set to, the WS stream always
strips the session/env identifiers (they are effectively bearer credentials —
anyone with ``env_<ULID>`` can open a New Session composer for that bridge).

Two layers do it (#1621). The values Clauster itself knows are masked by EXACT match, which is
the guarantee (:func:`remember_known_values`, at the end of this module). Everything else is
masked by SHAPE, which is best effort with documented residue.
"""

from __future__ import annotations

import bisect
import functools
import heapq
import itertools
import re
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import NamedTuple

# CSI / escape sequences (colors, cursor moves, and the C1 string sequences OSC / DCS /
# SOS / PM / APC).
#
# ⚠️ The alternation ORDER is load-bearing. `]` is 0x5D, which falls inside the
# two-character alternative's `\\-_` (0x5C-0x5F) range, and Python alternation is
# ordered first-match-wins — so while that alternative came first it consumed `ESC ]`
# on its own and the OSC alternative was unreachable, leaving every OSC payload
# (terminal title, hyperlink target, clipboard) in the text as readable junk (#1329).
# `P` (DCS, 0x50), `X` (SOS, 0x58), `^` (PM, 0x5E) and `_` (APC, 0x5F) sit in that same
# range and had exactly the same bug (#1344), so they share the OSC alternative's class
# and its position ahead of the two-character branch.
# Both 7-bit terminators are accepted: BEL, and ST (`ESC \`). The 8-bit C1 introducers
# (0x9B CSI / 0x9D OSC / 0x9C ST) are deliberately NOT matched *here* — a raw C1 byte
# from the bridge never survives to get here (every path into redact decodes with
# ``errors="replace"``: logstream.py:118, runner.py:2346), and a deliberately
# UTF-8-encoded U+009B that did arrive keeps its payload as plain text. The redaction
# view below still treats such a character as a boundary-destroying cut.
#
# The string-sequence body excludes ESC and BEL so an *unterminated* one can only scan to
# the next escape rather than to the end of the input, and excludes CR/LF because a real
# OSC/DCS never spans a line: without that, `redact_for_disk` (which runs over a multi-line
# chunk, not a single line) would let one stray `ESC ]` swallow every line up to the next
# BEL and delete them from the public log mirror and from `error_detail`. Together they keep
# the pattern linear: every star is followed by a class disjoint from it, so no alternative
# can backtrack into another (see test_strip_ansi_is_linear_on_osc).
_ANSI_PATTERN = (
    r"\x1B(?:"
    r"[\]PX^_][^\x07\x1B\r\n]*(?:\x07|\x1B\\)"  # OSC/DCS/SOS/PM/APC … BEL or ST
    r"|\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|[@-Z\\-_]"  # two-character escapes (incl. a bare, unterminated `ESC ]`)
    r")"
)
_ANSI_RE = re.compile(_ANSI_PATTERN)

# Control characters that a browser `<pre>` renders as NOTHING, so removing one joins the
# text either side of it exactly as the reader already sees it. TAB/CR/LF are excluded —
# they are visible separators, and CR/LF additionally carry the line structure
# `redact_for_disk` must preserve. DEL (0x7F) and the 8-bit C1 range (0x80-0x9F) are
# included for the same reason: they print nothing, and a C1 introducer that arrived
# UTF-8-encoded is exactly the boundary-destroying byte `_ANSI_PATTERN` declines to parse.
#
# The second run is the Unicode Default_Ignorable_Code_Point set — the property whose whole
# meaning is "a conforming renderer shows nothing here": zero-width spaces and joiners, the
# bidirectional controls, the word joiner, the BOM, the soft hyphen, the variation selectors,
# the combining grapheme joiner, the Hangul fillers and the plane-14 tag block. One inside an
# identifier splits it past the `\b`-anchored masks exactly as a C0 control does (#1434, the
# #1370 shape: `env_01AB<U+200B>CDEFGHJK` reaches the reader whole while its BEL sibling is
# masked). Removing each here turns it into a cut the cut-anchored pass masks, and the union of
# cuts can only ever mask MORE (#1379), never legitimate text.
#
# This is the RIGHT property, not the `Cf` (Format) category, which is both too wide and too
# narrow. Too wide: the prepended-concatenation marks (U+0600, U+06DD ARABIC END OF AYAH, ...)
# are `Cf` but DO draw a sign, so stripping them would delete visible text; Default_Ignorable
# excludes them. Too narrow: the variation selectors (U+FE0F), U+034F and the Hangul fillers are
# invisible joiners that are NOT `Cf`, so a `Cf`-only strip would leave the same leak one code
# point over. The ranges are `(Cf | Variation_Selector | Other_Default_Ignorable)` minus the
# code points Unicode excludes because they render: the prepended-concatenation marks, the
# interlinear-annotation controls (U+FFF9-FFFB) and the Egyptian format controls (U+13430-1343F).
# `test_invisible_pattern_is_default_ignorable_not_cf` rebuilds that set from `unicodedata` and
# reds if a Unicode bump adds a member outside these frozen ranges. U+2028/U+2029 are
# deliberately absent: they are LINE separators (Zl/Zp) a `<pre>` renders as a line break, so
# they SEPARATE rather than weld.
# WARNING: a variation selector or ZWJ is stripped too, so a joined emoji sequence in the log
# renders as its separate base glyphs — accepted: redaction (invariant 4) beats emoji fidelity.
_INVISIBLE_PATTERN = (
    r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x9F"
    r"\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8"
    r"\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff"
    r"]"
)

# Each mask below is written ONCE, as a bare CORE with no `\b` on either end, and compiled
# from that core three ways: `\b`core`\b` (what the existing passes use), core`\b` (a start
# supplied by a cut) and core alone (both ends supplied by a cut). One source means the
# variants can never drift apart — `test_cut_masks_cannot_drift_from_the_anchored_ones`
# re-derives each from the others.

# API identifiers that act as bearer credentials in a URL.
_ID_CORE = r"(env|session|cse)_[A-Za-z0-9]{6,}"
_ID_RE = re.compile(rf"\b{_ID_CORE}\b")

# Bare UUIDs (e.g. organization_uuid, bridgeId) — account/instance identifiers
# the bridge prints in full. Not bearer credentials, but we still don't surface
# them over the WS stream (the on-disk log keeps them verbatim per D11).
_UUID_CORE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(rf"\b{_UUID_CORE}\b")

# A conservative set of obvious secret shapes, as defense-in-depth — the bridge
# already prints "[REDACTED]" for most secrets, but never rely on that alone.
#
# KNOWN LIMITATION (by design): this is a shape ALLOW-LIST anchored on word
# boundaries. It will NOT catch a novel/unstructured high-entropy secret — a
# bearer value that isn't literally "Bearer …", a raw JWT, or a vendor token whose
# prefix isn't listed below all pass through. That is acceptable because this layer
# is defense-in-depth: the GUARANTEE is the exact-value masking of the ids Clauster knows
# (`remember_known_values`, #1621), backed by the env_/session_/cse_ + UUID shapes above
# and the bridge's own "[REDACTED]". Add new shapes here as they appear rather than
# assuming coverage.
_SECRET_CORES: tuple[tuple[str, int], ...] = (
    (r"gh[pousr]_[A-Za-z0-9]{16,}", 0),  # GitHub tokens
    (r"github_pat_[A-Za-z0-9_]{20,}", 0),  # GitHub fine-grained PAT
    (r"glpat-[A-Za-z0-9_-]{16,}", 0),  # GitLab PAT
    (r"AKIA[0-9A-Z]{16}", 0),  # AWS access key id
    (r"sk-[A-Za-z0-9_-]{16,}", 0),  # OpenAI/Anthropic-style (keys can contain `_`)
    (r"xox[baprs]-[A-Za-z0-9-]{10,}", 0),  # Slack tokens
    (r"clauster_pat_[A-Za-z0-9_-]{16,}", 0),  # clauster API token (#360)
    (r"bearer\s+[A-Za-z0-9._-]{12,}", re.IGNORECASE),  # Authorization: Bearer …
)
_SECRET_RES = tuple(re.compile(rf"\b{core}\b", flags) for core, flags in _SECRET_CORES)

#: A core is one greedy class run only when it ends in an OPEN-ended quantifier (``{n,}`` or
#: ``+``), not a fixed ``{n}`` count, and matches no whitespace at all. The check reads the
#: pattern TEXT, so it must reject both the ``\s`` escape AND a literal whitespace character.
_GREEDY_TAIL_RE = re.compile(r"(?:\{\d+,\}|\+)$")
_WS_RE = re.compile(r"\s")


def _is_single_class_run(core: str) -> bool:
    r"""Report whether ``core`` is one greedy character-class run that matches no whitespace.

    Only then can :func:`_cut_spans` mask the whole run from a cut and skip the cuts it
    covers: a same-shape match that starts inside one greedy class run ends no later than the
    run. A FIXED-length core (``_UUID_CORE``, the AWS ``AKIA`` key) is not such a run -- a
    second match can start inside one and end past it (two ``UUID``s that share eight hex
    digits), so ``opened``'s end is not the run end. A core that can match whitespace (the
    ``bearer`` header, whether written ``\s`` or with a literal space) can resume past the run
    on that whitespace. Both stay precise, mask only to ``closed``'s end and never advance
    ``reach`` (#1379). Both are cheap to leave unskipped -- a fixed core scans O(1) per cut,
    and ``bearer``'s whitespace bounds every scan.

    Rejecting a literal-space core (``bearer +...``) as well as the ``\s`` escape is a guard
    on a future core: a literal space would otherwise pass and make the skip unsound.
    """
    return (
        r"\s" not in core
        and _WS_RE.search(core) is None
        and _GREEDY_TAIL_RE.search(core) is not None
    )


#: Every mask, in the order the sequential passes apply them, as
#: ``(anchored, opened, closed, keeps_prefix, single_run)``: ``\b``core``\b`` for an ordinary
#: match, core alone and core``\b`` for a match whose start a cut supplies. Only the id mask
#: keeps a readable ``env_``/``session_``/``cse_`` prefix; ``single_run`` marks a core
#: :func:`_cut_spans` may mask a whole run of and skip.
_MASKS: tuple[tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str], bool, bool], ...] = (
    (
        _ID_RE,
        re.compile(_ID_CORE),
        re.compile(rf"{_ID_CORE}\b"),
        True,
        _is_single_class_run(_ID_CORE),
    ),
    (
        _UUID_RE,
        re.compile(_UUID_CORE),
        re.compile(rf"{_UUID_CORE}\b"),
        False,
        _is_single_class_run(_UUID_CORE),
    ),
    *(
        (
            anchored,
            re.compile(core, flags),
            re.compile(rf"{core}\b", flags),
            False,
            _is_single_class_run(core),
        )
        for anchored, (core, flags) in zip(_SECRET_RES, _SECRET_CORES, strict=True)
    ),
)

_INVISIBLE_RE = re.compile(_INVISIBLE_PATTERN)

#: Zero-width probe: ``.match(text, i)`` is truthy exactly when ``\b`` holds at ``i``. Asking
#: the engine avoids re-deriving "word character" by hand and getting `-`/`.` wrong.
_BOUNDARY_RE = re.compile(r"\b")

_REDACTED = "<redacted>"

#: The tail every secret core ends in: one character class with a ``{n}`` or ``{n,}`` count.
#: :func:`_secret_start` cuts a core there into its literal prefix and that tail.
_CORE_TAIL_RE = re.compile(r"\[[^\]]+\]\{(\d+),?\}\Z")


class _SecretStart(NamedTuple):
    """One secret (or id) core, set up so its match is found at EVERY start in a text."""

    prefix: re.Pattern[str]  #: the core up to its class tail: ``ghp_``, ``bearer\s+``
    opened: re.Pattern[str]  #: the whole core with no ``\b`` on either end
    single_run: bool  #: see :func:`_is_single_class_run`
    tail_min: int  #: the ``n`` of the tail's count


def _secret_start(core: str, flags: int, opened: re.Pattern[str]) -> _SecretStart:
    """Split ``core`` into its prefix and its counted class tail, for the every-start scan.

    That is :data:`_SECRET_STARTS` and :data:`_ID_START`. Raise :class:`ValueError` at import
    for a core of any other shape, so a new core cannot slip past the scan unnoticed.
    """
    tail = _CORE_TAIL_RE.search(core)
    if tail is None:
        raise ValueError(f"secret core {core!r} does not end in one counted character class")
    prefix = re.compile(core[: tail.start()], flags)
    return _SecretStart(prefix, opened, _is_single_class_run(core), int(tail.group(1)))


#: Every secret core, in :data:`_SECRET_CORES` order. ``opened`` is reused from :data:`_MASKS`,
#: so it stays inside the anti-drift guard rather than becoming another compile of the core.
_SECRET_STARTS = tuple(
    _secret_start(core, flags, mask[1])
    for (core, flags), mask in zip(_SECRET_CORES, _MASKS[2:], strict=True)
)

#: The id core, set up the same way, for an id welded onto a masked token (#1617). Its prefix
#: ends in ``_``, which is outside its class run, so no two of its starts share a run.
_ID_START = _secret_start(_ID_CORE, 0, _MASKS[0][1])

#: The real id shape -- the ``01`` an Anthropic ULID carries after the prefix, then eight or
#: more characters -- with no ``\b`` on either end, the open-tail id scan (#1508):
#: ``session_01<...>_backup`` has no trailing boundary. The plain id core is left out: a
#: look-alike such as ``session_timeout_ms`` must stay readable. Both paths use it: the screen
#: masks every match (:func:`_screen_open_tail_spans`), and :func:`_open_spans` keeps a match
#: that starts at a word boundary or a cut, as it keeps a secret (#1619).
#:
#: It finds EVERY start, overlapping ones included, through the zero-width lookahead (#1612).
#: A greedy match runs over the prefix of the next id in a welded chain (``env_01<a>env_01<b>``
#: reads as ``env_01<a>env`` up to the ``_``), so a plain ``finditer`` resumed after it and
#: skipped every second id. The anchored fixed point does not catch those when nothing after
#: the chain gives its last id a trailing ``\b``. The cost stays linear: a match can start only
#: after a ``_01`` it owns, so no two matches share the run of characters after it.
_OPEN_TAIL_ID_RE = re.compile(r"(?=((?:env|session|cse)_01[A-Za-z0-9]{8,}))")


def _every_start(rx: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """Yield the match of ``rx`` at every start in ``text``, overlapping ones included.

    ``finditer`` resumes after each match, so it skips a match that starts inside the one
    before it. Resuming one character after each START finds those too. Every pattern this
    walks begins with a literal or a fixed-length shape, so the search stays fast.
    """
    hit = rx.search(text)
    while hit is not None:
        yield hit
        hit = rx.search(text, hit.start() + 1)


def _uuid_spans(text: str) -> list[tuple[int, int]]:
    r"""Return every UUID in ``text``, at every start, with no ``\b`` on either end (#1615).

    A UUID is masked wherever it appears: welded onto the word before it (``run_<UUID>``), onto
    the word after it, or onto another UUID, overlapping ones included. The 8-4-4-4-12 hex shape
    with its four hyphens is distinctive enough that no ordinary word matches it. It is
    fixed-length, so the walk is linear: each start reads at most 36 characters.
    """
    return [hit.span() for hit in _every_start(_MASKS[1][1], text)]


def _secret_candidates(text: str) -> Iterator[tuple[int, int]]:
    """Yield every match of every secret core in ``text``, overlapping ones included, in order.

    A plain ``finditer`` resumes after each match, so it skips a token that starts INSIDE the
    one before it. That is the welded chain (#1615): ``ghp_<a>ghp_<b>`` reads as ``ghp_<a>ghp``
    up to the next ``_``, ``AKIA<a>AKIA<b>`` as two fixed-length keys end to end, and
    ``bearer <a>bearer <b>`` as ``bearer <a>bearer`` up to the space. Each prefix is found at
    every start (:func:`_every_start`) and the core is matched there on its own. The matches
    come as ``(start, end)`` in sorted order, merged from one stream per core, so a long run of
    them is never held in memory.
    """
    return heapq.merge(*(_core_candidates(secret, text) for secret in _SECRET_STARTS))


def _core_candidates(secret: _SecretStart, text: str) -> Iterator[tuple[int, int]]:
    """Yield the match of one secret core at every start in ``text``, in order.

    The cost stays linear. A core whose prefix leaves its class run (the ``_`` of ``ghp_``, the
    space of ``bearer``) or that has a fixed length (``AKIA``) cannot start two matches in one
    run, so each run is read once. A :func:`_is_single_class_run` core whose prefix is inside
    its own class (``sk-``, ``xoxb-``) CAN: ``("sk-" + "A" * 16) * n`` has ``n`` starts in one
    run. A start whose prefix ends inside the run the last match of that core read ends where
    that match ended, so its end is taken from there and the run is not read again.
    """
    run_lo = run_hi = -1  # the class run the last single-run match read
    for start in _every_start(secret.prefix, text):
        q, body = start.span()
        if secret.single_run and run_lo <= body <= run_hi:
            if run_hi - body >= secret.tail_min:
                yield q, run_hi
            continue
        hit = secret.opened.match(text, q)
        if hit is None:
            continue
        yield hit.span()
        if secret.single_run:
            run_lo, run_hi = body, hit.end()


def _open_spans(
    text: str, cuts: tuple[int, ...], seeds: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    r"""Return every UUID in ``text``, and every secret or id that starts where a mask may start.

    Both paths union these with their other spans (#1615). A secret here has no trailing ``\b``,
    so one welded to the word after it (``ghp_<a>_x``) masks too. It is kept when its start is:

    * a word boundary, as for the anchored mask,
    * a position in ``cuts``, where a removed escape stood (the log path's #1379 signal), or
    * inside, or right at the end of, a span in ``seeds`` or one kept before it. That is a
      token welded onto a masked token: the second secret of ``ghp_<a>ghp_<b>``, a key after
      a UUID. A kept secret is a span for the next one, so a whole chain masks in one pass.

    An ``env_``/``session_``/``cse_`` id with no trailing ``\b`` is kept by the third test
    (#1617): ``AKIA<a>session_01<b>``, ``<UUID>env_<b>``. Only a real ``01``-shape id
    (:data:`_OPEN_TAIL_ID_RE`) is kept by all three, as a secret is (#1619):
    ``x session_01<a>_backup``, and the head of the escape-free chain ``x env_01<a>session_01<b>``,
    whose greedy match reads over ``session`` so the next id starts inside it. Any other id at a
    word boundary would mask ordinary names such as ``session_timeout_ms``, and an id at a
    boundary or a cut that ends at a ``\b`` already has its anchored and cut-anchored masks. A
    kept id is a span for the next token too.

    A secret welded onto an ordinary word (``agentghp_<a>``) has none of these and stays
    visible, the residue both paths document.

    The spans come back MERGED, sorted and disjoint, and the kept secrets are merged as they
    are found. Every start of ``("sk-" + "A" * 16) * n`` is its own span to the end of the run,
    so unmerged, a coverage test per span (:func:`_apply_spans`) would read the run ``n`` times.
    """
    uuids = _uuid_spans(text)
    masked = sorted(seeds + uuids)
    at_cut = frozenset(cuts)
    kept: list[tuple[int, int]] = []
    reach = -1  # the furthest end of a masked span that starts before `q`, or of a kept one
    i = 0
    secrets = ((q, end, False) for q, end in _secret_candidates(text))
    # An id candidate and an open-tail match at `q` read the same greedy class run, so this
    # match only asks whether that run has the `01` shape.
    ids = (
        (q, end, _OPEN_TAIL_ID_RE.match(text, q) is None)
        for q, end in _core_candidates(_ID_START, text)
    )
    for q, end, welded_only in heapq.merge(secrets, ids):
        while i < len(masked) and masked[i][0] < q:
            reach = max(reach, masked[i][1])
            i += 1
        if q <= reach or not welded_only and (q in at_cut or _BOUNDARY_RE.match(text, q)):
            # A kept span counts for the next start at once. A later candidate at this same
            # start is a secret kept or not by the same three tests, so nothing changes for it:
            # no secret prefix and no id prefix can match at one position.
            reach = max(reach, end)
            if kept and q <= kept[-1][1]:
                kept[-1] = (kept[-1][0], max(kept[-1][1], end))
            else:
                kept.append((q, end))
    return _merged(uuids + kept)


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return the union of ``spans`` as sorted, disjoint spans; touching ones are joined."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _fast_path_misses(text: str) -> list[tuple[int, int]] | None:
    r"""Return :func:`_open_spans` for an escape-free ``text``, or None if the anchors cover it.

    None means the sequential path masks every character the union path would, so
    :func:`_sanitize` keeps it. That needs two things. First, every character those spans mask
    is inside an anchored match. Second, no two anchored matches overlap or touch (#1617). The
    sequential path masks the ids first, and a mask it has applied can break a later match
    that overlaps it. In ``Bearer <UUID>.<tail>`` the UUID becomes ``<redacted>``, the bearer
    mask then finds no value, and ``.<tail>`` shows. The union of the same anchored matches
    masks all of it. A mask that touches a later match can break it too: in
    ``xoxb-<a>--ghp_<b>`` the ``<`` of the masked ``ghp_`` token leaves no ``\b`` after the
    ``-``, so the ``xoxb-`` match backs off and its ``--`` shows. With no two anchored matches
    overlapping or touching, the characters around each match stay as they were, so each one
    masks as it did in the text. Otherwise the spans are handed on, so the union path does not
    find them a second time. With no escape, that path's other span sources are exactly the
    anchored matches, the seeds used here.

    With no secret shape in the line, only the UUIDs are left to compare: a UUID with a ``\b``
    on both sides is exactly an anchored ``_UUID_RE`` match, because two UUIDs that both start
    at a ``\b`` cannot overlap. An anchored id cannot overlap one either: an id holds no ``-``,
    and a UUID holds no ``_``. Nor can an id be welded onto either of them, because each ends
    at a ``\b`` before a character that no id starts with. So a line of ordinary bridge output,
    UUIDs included, does not pay for a second run of the anchored masks. A line with a welded
    UUID gets every open span, because an id can be welded onto that UUID.

    The ``01``-shape ids (:data:`_OPEN_TAIL_ID_RE`) are the other open span such a line can hold
    (#1619). One that starts at a ``\b`` and ends at one is exactly an anchored ``_ID_RE`` match,
    because both read the same greedy class run. One that does not start at a ``\b`` is kept only
    inside a kept span or right at its end. With no secret and every UUID anchored, only an id
    that starts at a ``\b`` and does not end at one can start such a span: one that ends at a
    ``\b`` is followed by a non-word character, and every id starts with a word character. So
    the line leaves the sequential path exactly when a ``01``-shape id starts at a ``\b``
    and does not end at one: ``x session_01<a>_backup``, or the head of the chain
    ``x env_01<a>session_01<b>``.
    """
    if next(_secret_candidates(text), None) is None:
        uuids = _uuid_spans(text)
        if all(_BOUNDARY_RE.match(text, s) and _BOUNDARY_RE.match(text, e) for s, e in uuids) and (
            "_01" not in text  # in every open-tail id: skips the regex walk on an ordinary line
            or all(
                _BOUNDARY_RE.match(text, hit.end(1)) or not _BOUNDARY_RE.match(text, hit.start())
                for hit in _OPEN_TAIL_ID_RE.finditer(text)
            )
        ):
            return None
        return _open_spans(text, (), [])
    anchored = sorted(m.span() for mask in _MASKS for m in mask[0].finditer(text))
    spans = _open_spans(text, (), anchored)
    if any(start <= end for (_, end), (start, _) in itertools.pairwise(anchored)):
        return spans  # two anchored matches overlap or touch: sequential masks can break one
    covered = bytearray(len(text))
    for start, end in anchored:
        covered[start:end] = b"\x01" * (end - start)
    return spans if any(covered.find(0, s, e) >= 0 for s, e in spans) else None


def strip_ansi(text: str) -> str:
    r"""Remove ANSI/CSI escape sequences (colors, cursor moves, OSC/DCS/SOS/PM/APC).

    String sequences are removed whole — introducer, payload and terminator — in both the
    BEL and 7-bit ST (``ESC \``) terminated forms. An unterminated one keeps its payload:
    only the two-character ``ESC ]`` introducer goes, as for any other bare escape.

    This is the *display* strip other modules scan against (``pty_screen``,
    ``login_shepherd``). Redaction uses the wider :func:`_views`, which also
    removes invisible control characters and records where it cut.
    """
    return _ANSI_RE.sub("", text)


class _Removals(NamedTuple):
    """Where one strip pass deleted characters, as parallel run lists in SOURCE offsets."""

    starts: list[int]
    ends: list[int]
    before: list[int]  #: characters already removed before this run


def _strip_runs(text: str, rx: re.Pattern[str]) -> tuple[str, _Removals]:
    """Remove every ``rx`` match from ``text`` and record the runs that went."""
    parts: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    before: list[int] = []
    pos = removed = 0
    for m in rx.finditer(text):
        parts.append(text[pos : m.start()])
        starts.append(m.start())
        ends.append(m.end())
        before.append(removed)
        removed += m.end() - m.start()
        pos = m.end()
    parts.append(text[pos:])
    return "".join(parts), _Removals(starts, ends, before)


def _map_offset(offset: int, runs: _Removals) -> int:
    """Re-express a SOURCE offset in the stripped text ``runs`` describes.

    An offset inside a removed run collapses to that run's cut position, which is what a
    span endpoint touching deleted characters should become. A bisect keeps this O(log n)
    per lookup, so nothing here walks the text a second time.
    """
    index = bisect.bisect_right(runs.starts, offset) - 1
    if index < 0:
        return offset
    return offset - (runs.before[index] + min(offset, runs.ends[index]) - runs.starts[index])


def _views(text: str) -> tuple[str, str, tuple[int, ...], _Removals]:
    r"""Split ``text`` into the two views redaction needs, plus the cuts between them.

    ``strip_ansi`` alone throws away the one signal that separates a real welded identifier
    from ordinary compound text: *where* a sequence was removed. After stripping,
    ``user\x1bP...\x07env_<ULID>`` is byte-identical to a literal ``userenv_<ULID>`` and no
    ``\b``-anchored mask can match either (#1379).

    * ``stripped`` -- escape sequences removed. This is exactly the view every release up to
      now masked against, and masking it again is what makes this change unable to mask
      LESS than before.
    * ``visible`` -- ``stripped`` with invisible control characters removed too: what a
      browser ``<pre>`` actually shows the operator, and the string that is returned. It is
      the only view in which a control-split identifier (#1370) is one token.
    * ``cuts`` -- offsets in ``visible`` where something vanished, from either removal. A
      cut is a word boundary and nothing else is; that is the whole of the fix.
    * the removals of the second pass, for re-expressing a ``stripped`` span in ``visible``.
    """
    stripped, ansi = _strip_runs(text, _ANSI_RE)
    visible, invisible = _strip_runs(stripped, _INVISIBLE_RE)
    cuts = {_map_offset(_map_offset(start, ansi), invisible) for start in ansi.starts}
    cuts |= {_map_offset(start, invisible) for start in invisible.starts}
    return stripped, visible, tuple(sorted(cuts)), invisible


def _visible(text: str) -> str:
    """Return only what a browser ``<pre>`` shows for ``text`` (no cut bookkeeping)."""
    return _INVISIBLE_RE.sub("", _ANSI_RE.sub("", text))


def _span(hit: re.Match[str], end: int, keeps_prefix: bool) -> tuple[int, int, str]:
    """Build one ``(start, end, replacement)`` mask span for :func:`_apply_spans`."""
    return (hit.start(), end, f"{hit.group(1)}_{_REDACTED}" if keeps_prefix else _REDACTED)


def _cut_spans(
    visible: str,
    cuts: tuple[int, ...],
    opened: re.Pattern[str],
    closed: re.Pattern[str],
    keeps_prefix: bool,
    single_run: bool,
) -> list[tuple[int, int, str]]:
    r"""Find matches of one mask that begin exactly where :func:`_views` cut.

    Anchoring at each cut in turn, rather than scanning for the pattern and filtering, is
    deliberate: a scan returns non-overlapping matches, so a longer match starting at a
    position with no cut would swallow -- and hide -- the welded identifier inside it. The
    fuzz harness found exactly that (``sesession_01Yaenv_Giscon``, where the leaked
    ``env_Giscon`` sat inside a longer unreachable ``session_...``).

    For a ``single_run`` mask (one greedy character-class run, see
    :func:`_is_single_class_run`), a ``closed`` match means a real trailing ``\b`` is
    reachable, so the whole greedy run from the cut is maskable. Masking it as ONE span -- to
    ``opened``'s greedy end, not to ``closed``'s -- and skipping the cuts it covers is what
    keeps the pass linear: without it every cut in ``("\x01sk-" + "A" * 16) * n`` starts a
    greedy match that scans to the end of the input (640 KB took 8.3 seconds, and
    ``redact_for_disk`` is handed a whole bridge log, 10 MB by default). Skipping the covered
    cuts is safe because a same-shape match that starts inside one greedy class run ends no
    later than that run, so the single span already covers it. Masking to the run end (not
    ``closed``'s, which BACKTRACKS onto an interior ``-`` for a ``-``-bearing class like
    ``sk-``/``glpat-``/``xoxb-``) is what stops a second token welded further along the same
    run (``xoxb-...-xoxb-...``) from leaking. Masking the whole run can only ever mask MORE.

    A mask that is NOT ``single_run`` stays precise -- it masks to ``closed``'s end and never
    advances ``reach``. Two shapes need this, and both are already linear without a skip:

    * a FIXED-length core (``_UUID_CORE``, the AWS ``AKIA`` key). ``opened``'s end is the
      pattern's end, not the class run's, so a second match can start inside one run and end
      past it -- two ``UUID``s that share eight hex digits leak the tail of the second. A
      fixed core scans O(1) per cut, so it needs no skip.
    * a core with internal whitespace (the ``bearer`` header). It can RESUME past the run on
      its next ``\s+``, so a later cut is not contained. Its ``\s+`` bounds every scan.

    ``closed`` failing means no real trailing ``\b`` is reachable; an end supplied by a later
    cut is accepted instead. Testing only the LARGEST cut in range suffices -- each such core
    is a ``{n,}`` run over a single class, so if a shorter prefix matches a longer one does
    too. A cut-bounded span never advances ``reach``, because the greedy run continued past
    that cut and a differently-prefixed match can begin at an interior cut and reach a real
    ``\b`` beyond it (``xsession_AAAcse_<ULID>`` fullmatches ``session_AAAcse`` to the cut
    before ``_``, with ``cse_<ULID>`` welded to start at an interior cut).
    """
    spans: list[tuple[int, int, str]] = []
    reach = 0
    for cut in cuts:
        if cut < reach:
            continue
        loose = opened.match(visible, cut)
        if loose is None:
            continue
        hit = closed.match(visible, cut)
        if hit is not None:
            if single_run:
                spans.append(_span(hit, loose.end(), keeps_prefix))
                reach = loose.end()
            else:
                spans.append(_span(hit, hit.end(), keeps_prefix))
            continue
        candidate = bisect.bisect_right(cuts, loose.end()) - 1
        if candidate < 0 or cuts[candidate] <= cut:
            continue
        hit = opened.fullmatch(visible, cut, cuts[candidate])
        if hit is not None:
            spans.append(_span(hit, cuts[candidate], keeps_prefix))
    return spans


def _trailing_cut_spans(
    visible: str, cuts: tuple[int, ...], opened: re.Pattern[str], keeps_prefix: bool
) -> list[tuple[int, int, str]]:
    r"""Find matches that start at a real ``\b`` but whose trailing ``\b`` a cut deleted.

    The mirror of :func:`_cut_spans`, so ``env_<ULID><BEL>_x`` masks whether the escape sits
    before the identifier or after it. A scan is enough here where it was not there: this
    only ever ADDS a span, and :func:`_sanitize`'s fourth source already covers whatever the
    previous pipeline masked.
    """
    spans: list[tuple[int, int, str]] = []
    for candidate in opened.finditer(visible):
        start = candidate.start()
        if not _BOUNDARY_RE.match(visible, start):
            continue
        index = bisect.bisect_right(cuts, candidate.end()) - 1
        if index < 0 or cuts[index] <= start:
            continue
        hit = opened.fullmatch(visible, start, cuts[index])
        if hit is not None:
            spans.append(_span(hit, cuts[index], keeps_prefix))
    return spans


def _apply_spans(visible: str, spans: list[tuple[int, int, str]]) -> str:
    """Replace the UNION of ``spans`` in ``visible``, clipping rather than dropping.

    A span that overlaps an accepted one is clipped to its uncovered sub-ranges, never
    discarded. Discarding it was a real leak: in ``clauster_pat_...<ESC>[menv_AAAAAA-Xenv_``
    the short id span lands inside the long token span, and dropping the long one left
    everything past the id unmasked -- masking LESS than the previous pipeline, which is the
    one thing this design must never do. Every offered byte ends up covered, so the result
    is a union in the literal sense and cannot fall below any single source.

    Spans are offered in mask order -- ids, then UUIDs, then each secret shape -- so an id
    keeps its readable prefix rather than collapsing into a wider secret match: the id span
    lands first and reports ``env_<redacted>``. A wider secret span that overlaps it (a
    ``Bearer env_<ULID>`` header) is then clipped, so its uncovered prefix becomes a SECOND
    neutral ``<redacted>``: ``hdr:Bearer env_<ULID>`` on the union path reads
    ``hdr:<redacted>env_<redacted>``, not ``hdr:Bearer env_<redacted>``. The clipped remainder
    uses the neutral token because the readable prefix is only correct for a whole id span.
    A line with no escape renders the same way, because two overlapping anchored matches take
    it off the sequential fast path (:func:`_fast_path_misses`, #1617).

    ``bytearray.find`` rather than a slice test: ``any(covered[start:end])`` copies the
    slice before ``any`` can short-circuit, which is quadratic once many spans cover one
    large region.
    """
    if not spans:
        return visible
    covered = bytearray(len(visible))
    pieces: list[tuple[int, int, str]] = []
    for start, end, replacement in spans:
        if covered.find(0, start, end) < 0:
            continue  # every byte already masked
        if covered.find(1, start, end) < 0:
            pieces.append((start, end, replacement))
            covered[start:end] = b"\x01" * (end - start)
            continue
        pos = start
        while pos < end:
            gap = covered.find(0, pos, end)
            if gap < 0:
                break
            stop = covered.find(1, gap, end)
            stop = end if stop < 0 else stop
            pieces.append((gap, stop, _REDACTED))
            covered[gap:stop] = b"\x01" * (stop - gap)
            pos = stop
    pieces.sort()
    parts: list[str] = []
    pos = 0
    for start, end, replacement in pieces:
        parts.append(visible[pos:start])
        parts.append(replacement)
        pos = end
    parts.append(visible[pos:])
    return "".join(parts)


def _sanitize(text: str) -> str:
    r"""Mask every id/secret an operator can READ in ``text``, and return what they read.

    Four sources of mask spans, unioned -- never counted, never compared. A union can only
    mask more than any one source, which is what makes the fix unable to introduce a leak,
    and it is why the rejected two-view *count* approach is not used here.

    #. the ``\b``-anchored masks over ``visible`` -- catches an identifier a control
       character used to split into two too-short fragments (#1370);
    #. the same masks anchored at a cut, and
    #. the same masks ending at a cut -- together these catch an identifier a removed
       sequence welded to the word before or after it, deleting a boundary the masks need
       (#1379);
    #. the same masks over ``stripped``, mapped across -- byte-for-byte the view every
       earlier release masked, so nothing that was masked before can stop being.

    A fifth source, :func:`_open_spans`, adds every UUID wherever it appears and every secret
    whose start is a word boundary, a cut, or inside a masked token, with no trailing ``\b``
    (#1615). That masks each secret of a welded chain (``ghp_<a>ghp_<b>``, ``AKIA<a>AKIA<b>``,
    ``bearer <a>bearer <b>``) and a UUID welded onto the word before it (``run_<UUID>``). It
    also adds every id that starts inside a masked token (``AKIA<a>session_01<b>``, #1617), and
    every real ``01``-shape id that starts at a word boundary or a cut, with no trailing ``\b``
    (``x session_01<a>_backup``, the chain ``x env_01<a>session_01<b>``, #1619).

    A line with no escapes and no invisible controls takes the old path verbatim unless the
    fifth source masks a character the anchored masks leave, or two anchored matches overlap
    or touch (:func:`_fast_path_misses`). So an ordinary line costs a few ``search`` calls and
    nothing else.

    KNOWN RESIDUE (by design, #1379): an identifier whose start in ``visible`` is neither a
    word boundary nor a cut stays visible -- one an attacker wrote with the preceding
    characters as literal bytes (``xyzenv_<ULID>``). That is a different threat: producing
    it means already controlling the line, and an attacker who can print arbitrary text
    beside an identifier has no need to smuggle it past the mask. The escape-weld case is
    the one that matters, because there clauster's OWN bridge prints the identifier and the
    injected escape only deletes the boundary. The same holds for a secret welded onto an
    ordinary word (``agentghp_<a>``); one welded onto a masked token is not residue.

    A sixth source has no residue of this kind: every value Clauster KNOWS
    (:func:`remember_known_values`), found by exact match over ``visible`` wherever it stands,
    welded or split (:func:`_known_spans`, #1621). A line whose known spans are not all inside
    an anchored shape match leaves the sequential path, so its spans join the union too.
    """
    missed: list[tuple[int, int]] | None = None
    known: list[tuple[int, int]] | None = None
    if _ANSI_RE.search(text) is None and _INVISIBLE_RE.search(text) is None:
        known = _known_spans(text)  # with no escape and no invisible, `visible` is `text`
        missed = _fast_path_misses(text)
        if missed is None and (not known or _known_inside_anchored(text, known)):
            return redact_secrets(redact_ids(text))
    stripped, visible, cuts, invisible = _views(text)
    spans: list[tuple[int, int, str]] = []
    for anchored, opened, closed, keeps_prefix, single_run in _MASKS:
        spans += [_span(m, m.end(), keeps_prefix) for m in anchored.finditer(visible)]
        spans += _cut_spans(visible, cuts, opened, closed, keeps_prefix, single_run)
        spans += _trailing_cut_spans(visible, cuts, opened, keeps_prefix)
        spans += [
            (
                _map_offset(m.start(), invisible),
                _map_offset(m.end(), invisible),
                f"{m.group(1)}_{_REDACTED}" if keeps_prefix else _REDACTED,
            )
            for m in anchored.finditer(stripped)
        ]
    if missed is None:  # an escape: the seeds are every span above, cut-anchored ones included
        missed = _open_spans(visible, cuts, [(start, end) for start, end, _ in spans])
    spans += [(start, end, _REDACTED) for start, end in missed]
    if known is None:
        known = _known_spans(visible)
    spans += [(start, end, _REDACTED) for start, end in known]
    return _apply_spans(visible, spans)


def redact_ids(text: str) -> str:
    """Mask ``env_/session_/cse_`` identifiers (prefix kept readable) and bare UUIDs."""
    text = _ID_RE.sub(lambda m: f"{m.group(1)}_{_REDACTED}", text)
    return _UUID_RE.sub(_REDACTED, text)


def redact_secrets(text: str) -> str:
    """Mask obvious secret shapes (API tokens, bearer headers) as defense-in-depth."""
    out = text
    for rx in _SECRET_RES:
        out = rx.sub(_REDACTED, out)
    return out


#: The words that make a flag name secret. The same list as
#: ``config_write._SECRET_KEY_RE``, which masks these flags in a stored ``args`` list
#: (TASK-558); ``test_secret_flag_names_match_the_args_mask`` keeps the two the same.
_SECRET_FLAG_NAME_RE = re.compile(
    r"(?:token|secret|password|passwd|api[-_]?key|apikey|"
    r"auth(?!ors?\b)|credential|bearer)",
    re.IGNORECASE,
)

#: A command-line flag and the separator before its value, as a process prints its own argv
#: (TASK-569). Claude Code's debug log copies what an MCP server writes to stderr, so a server
#: that echoes its args puts ``--token X`` in the bridge log. The forms are ``--name=value``,
#: ``--name value`` and the list form ``"--name", "value"``. :func:`_flag_value_end` reads the
#: value after it.
#:
#: A flag starts only at the start of the text or after whitespace, a quote, ``[`` or ``(``
#: (Go prints ``os.Args`` as ``[--token X]``). The separator is in a lookahead, so it is not
#: consumed: a secret flag inside the value of another flag is still found. The name is
#: possessive and holds none of the start characters, so each name is read once.
_FLAG_RE = re.compile(
    r"(?<![^\s\"'\[(])-{1,2}(?P<name>[A-Za-z0-9][\w.\-]*+)"
    r"(?=(?P<sep>=|[ \t]+|[\"'][ \t]*,[ \t]*))"
)

#: What ends a quoted value: the next quote of its kind (kept in the value), or a CR or LF
#: (kept out). With none, the value runs to the end of the text. Each scan starts at a quote
#: and ends at the next one of its kind, so no two scans of one kind share a character.
_QUOTE_STOP_RES = {q: re.compile(rf"[{q}\r\n]") for q in "\"'"}

#: An unquoted value: a run with no whitespace, quote or escape. Brackets and parentheses are
#: part of it (``--password p[ss]``), so a flag can start inside one: :func:`_flag_value_end`
#: reads each run once and reuses its end.
_BARE_VALUE_RE = re.compile(r"[^\s\"'\x1b]+")


def _flag_value_end(text: str, start: int, run: list[int]) -> int:
    """Return where the flag value that starts at ``start`` ends, or ``start`` for none.

    ``run`` holds ``[run start, run end]`` of the last unquoted run read, so a value that
    starts inside it takes its end from there instead of reading the run again.
    """
    quoted = _QUOTE_STOP_RES.get(text[start : start + 1])
    if quoted is not None:
        stop = quoted.search(text, start + 1)
        if stop is None:
            return len(text)
        return stop.end() if stop.group() == text[start] else stop.start()
    if not run[0] <= start < run[1]:
        hit = _BARE_VALUE_RE.match(text, start)
        if hit is None:
            return start
        run[:] = hit.span()
    return run[1]


def _mask_flag_values(text: str) -> str:
    """Mask the value of each secret-named command-line flag in ``text`` (TASK-569).

    A flag is secret-named when its name holds one of the words in
    :data:`_SECRET_FLAG_NAME_RE`. An unquoted value after a space that starts with ``-`` is
    read as another flag, and a ``--no-*`` flag takes no value. (The stored ``args`` mask,
    ``config_write.mask_secret_args``, reads both of those as values since TASK-568, because
    it sees each item apart. A log line has no item bounds.) ``--api-key=x``
    shows as ``--api-key=<redacted>``. An unquoted value of a flag written after ``[`` or
    ``(`` keeps one ``]`` or ``)`` that ends it readable: ``[--token X]``.

    This runs over text that the shape masks already masked, and it only replaces more of it
    with ``<redacted>``, so it never masks less. Best effort, by flag name only: a secret
    under another flag name, a flag written directly after a word (``x--token``), or a value
    on another line than its flag stays visible.
    """
    if "-" not in text:
        return text
    spans: list[tuple[int, int]] = []
    run = [0, 0]
    for hit in _FLAG_RE.finditer(text):
        name = hit["name"]
        if not _SECRET_FLAG_NAME_RE.search(name):
            continue
        start = hit.end("sep")
        end = _flag_value_end(text, start, run)
        if end == start:
            continue
        if hit["sep"] != "=" and (text[start] == "-" or name.lower().startswith("no-")):
            continue
        opener = text[hit.start() - 1 : hit.start()]
        closer = {"[": "]", "(": ")"}.get(opener)
        if closer and text[start] not in "\"'" and end - start > 1 and text[end - 1] == closer:
            end -= 1
        spans.append((start, end))
    # Merged first: every flag inside one unquoted run masks to the end of that run, and
    # `_apply_spans` would read the covered part again for each of them.
    return _apply_spans(text, [(start, end, _REDACTED) for start, end in _merged(spans)])


def _sanitize_line(line: str, *, strip_ansi_seq: bool, mask: Callable[[str], str]) -> str:
    """Sanitize one line as :func:`sanitize_line` does, with ``mask`` run after the masks."""
    stripped_safe = mask(_sanitize(line))
    if strip_ansi_seq:
        return stripped_safe
    colored = mask(redact_secrets(redact_ids(line)))
    # If rendering the colored result reveals a secret the colored pass missed
    # (ANSI bytes split or welded the identifier), the colored line is unsafe — fall back.
    return colored if _visible(colored) == stripped_safe else stripped_safe


def _unchanged(text: str) -> str:
    """Return ``text`` as it is: :func:`sanitize_line` adds no mask of its own."""
    return text


def sanitize_line(line: str, *, strip_ansi_seq: bool = True) -> str:
    r"""Full sanitization for one streamed log line.

    Redaction always runs against the *rendered* view (:func:`_views`) — escape
    sequences and invisible control characters removed — so neither can split an identifier
    past the ``\b``-anchored regexes, and a sequence removed between a word character and an
    identifier cannot weld the two into something those regexes decline to match (#1379,
    #1370). When ``strip_ansi_seq`` is False the colored line is kept in the output — but
    only if it is provably as redacted as that view; otherwise the stripped+redacted form is
    emitted (color sacrificed for safety on that one line).
    """
    return _sanitize_line(line, strip_ansi_seq=strip_ansi_seq, mask=_unchanged)


def sanitize_log_line(line: str, *, strip_ansi_seq: bool = True) -> str:
    """Sanitize one bridge debug-log line: :func:`sanitize_line`, then the flag values.

    The bridge log can hold what an MCP server printed to stderr, its own args included, so
    the value of a secret-named command-line flag is masked too (:func:`_mask_flag_values`,
    TASK-569), in both forms. Only the bridge-log readers use this. :func:`sanitize_line`
    also redacts hosted frames, where a permission request shows the tool input that Allow
    runs: masking a flag value there could hide a shell command from the person who
    approves it.
    """
    return _sanitize_line(line, strip_ansi_seq=strip_ansi_seq, mask=_mask_flag_values)


def redact_for_disk(text: str) -> str:
    r"""Redact a multi-line chunk of bridge/agent text for at-rest storage and other egress.

    Named for its original caller — the ``logs.redact_session_url`` on-disk mirror, where the
    bridge writes a verbatim private parse-source (which Clauster still reads for readiness
    markers + the session-URL deep-link recovery) and this produces the public copy. It is now
    also the general chunk-at-a-time redactor for text leaving over the API/WS rather than
    line-by-line (clone-job errors, ``instance.error_detail``, agent result text), so a change
    here is NOT confined to the disk mirror.

    Unlike :func:`sanitize_line` it works over a multi-line chunk, but applies the identical
    pipeline — mask against the rendered view (:func:`_views`) so no escape sequence
    or invisible control character can split *or* weld an ``env_/session_/cse_`` id (or a
    secret) past the ``\b``-anchored regexes — so the output never carries a bearer-equivalent
    session/env identifier or a listed secret shape (the ``_SECRET_RES`` allow-list note above
    bounds what "secret" covers). Line structure survives: CR/LF are never cut.
    """
    return _sanitize(text)


def redact_log_for_disk(text: str) -> str:
    """Redact a chunk of bridge log text: the public on-disk copy, and the stderr tail.

    :func:`redact_for_disk`, then the value of each secret-named command-line flag, as
    :func:`sanitize_log_line` masks the same log for the stream (TASK-569).
    """
    return _mask_flag_values(_sanitize(text))


#: The screen's one UNANCHORED match: a real id a consumed escape welded onto the word before
#: it. The pty screen has no cut to confirm a weld, so a glued id is indistinguishable from a
#: literal compound word. Requiring the real id shape -- the ``01`` an Anthropic ULID carries
#: after the prefix, then eight or more characters -- keeps ordinary names like
#: ``resolve_session_transcript`` and ``venv_project1`` readable. The anchored ``_ID_RE`` still
#: masks a standalone id of any shape; RESIDUE: a welded id that lacks the ``01`` shape is not
#: caught, and (see :func:`_redact_screen_row`) neither is a secret welded onto an ordinary word.
_SCREEN_GLUED_ID_RE = re.compile(r"(env|session|cse)_01[A-Za-z0-9]{8,}\b")

#: The UUID shape with NO ``\b`` on either end, for finding a UUID that a greedy core welded
#: onto (#1496). Reused from the UUID mask's cut-supplied (core-alone) variant rather than
#: recompiled, so it stays inside the anti-drift guard
#: (:func:`test_cut_masks_cannot_drift_from_the_anchored_ones`) instead of becoming a fourth
#: independent compile of the same core. See :func:`_screen_welded_uuid_spans`.
_UUID_CORE_RE = _MASKS[1][1]


def _screen_welded_uuid_spans(
    text: str, greedy_spans: list[tuple[int, int]]
) -> list[tuple[int, int, str]]:
    r"""Mask a UUID whose leading hex group a greedy core consumed (#1496).

    A greedy core such as ``(env|session|cse)_[A-Za-z0-9]{6,}`` (an id), ``ghp_[A-Za-z0-9]{16,}``
    or ``github_pat_[A-Za-z0-9_]{20,}`` (a secret) runs over a class that INCLUDES the UUID's
    leading ``[0-9a-fA-F]{8}`` group but NOT the ``-`` that separates it, so welded with no
    separator (``ghp_<16 hex chars>12345678-...``) it eats that first group and stops at the
    ``-``. The anchored ``_UUID_RE`` needs eight leading hex digits behind a ``\b``, and neither
    is left, so it never matches and the middle ``-1234-...`` reaches the browser. The id or
    secret itself still masks (it stays anchored -- the residue policy the issue keeps intact);
    this only adds the UUID the greedy match would otherwise hide. ``greedy_spans`` are the
    anchored id and secret matches AND the unanchored ``_SCREEN_GLUED_ID_RE`` matches that
    :func:`_screen_spans` already found, passed in so this does not re-scan ``_ID_RE``,
    ``_SECRET_RES`` or ``_SCREEN_GLUED_ID_RE``. The glued-id shape is another greedy id core
    (an open-ended ``[A-Za-z0-9]{8,}`` run, no leading ``\b``), so a UUID welded onto it eats
    the leading hex group exactly the same way (#1496).

    This masks EVERY UUID whose start falls strictly inside a greedy span, which never masks
    LESS than before in either direction. A pure-word-char greedy core (an id, a glued id,
    ``ghp_``, ``github_pat_``) stops at the ``-`` and leaves the UUID's middle bare -- the
    residue this helper exists to cover. A core whose run carries an interior boundary -- a
    hyphen-bearing class (``sk-``, ``glpat-``, ``xox``, ``clauster_pat_``) or ``bearer``'s
    ``\s+`` -- has already swallowed the whole UUID, so re-masking that already-covered UUID
    through :func:`_apply_spans` is a harmless union. A standalone UUID at a real boundary is
    caught by the anchored ``_UUID_RE`` and is not welded, so it is not this helper's concern.

    A UUID that starts exactly where a span ENDS is masked too, and so is a UUID that starts
    exactly where a UUID this helper masked ends. That unwinds a chain of UUIDs welded end to
    end in one pass, left to right (#1612).

    This helper feeds the fixed points only. ``_UUID_CORE_RE.finditer`` is non-overlapping, so
    here a second UUID that overlaps the first by its leading hex group is missed (two all-hex
    UUIDs sharing eight digits). The open-tail pass (:func:`_screen_open_tail_spans`) masks every
    UUID at every start, overlapping ones included, and joins every path at render (#1615).
    """
    if not greedy_spans:
        return []
    spans: list[tuple[int, int, str]] = []
    chained = -1  # the end of the last UUID masked here
    for uuid in _UUID_CORE_RE.finditer(text):
        start = uuid.start()
        if start == chained or any(s < start <= e for s, e in greedy_spans):
            spans.append((start, uuid.end(), _REDACTED))
            chained = uuid.end()
    return spans


def _screen_spans(text: str) -> list[tuple[int, int, str]]:
    """Return every redaction span for one rendered screen line.

    The spans are the anchored id/secret masks (:data:`_MASKS`), the one unanchored welded-id
    shape (:data:`_SCREEN_GLUED_ID_RE`), and a UUID that a greedy id or secret core welded onto
    (:func:`_screen_welded_uuid_spans`). The caller unions them through :func:`_apply_spans`.
    See :func:`_redact_screen_row` for why each mask stays anchored.
    """
    spans: list[tuple[int, int, str]] = []
    greedy_spans: list[tuple[int, int]] = []
    for anchored, *_rest in _MASKS:
        matches = [(m.start(), m.end()) for m in anchored.finditer(text)]
        spans += [(s, e, _REDACTED) for s, e in matches]
        if anchored is _ID_RE or anchored in _SECRET_RES:  # reuse these; do not re-scan in helper
            greedy_spans += matches
    glued = [(m.start(), m.end()) for m in _SCREEN_GLUED_ID_RE.finditer(text)]
    spans += [(s, e, _REDACTED) for s, e in glued]
    greedy_spans += glued  # a glued id core is greedy too: a UUID can weld onto it (#1496)
    spans += _screen_welded_uuid_spans(text, greedy_spans)
    return spans


def _screen_open_tail_spans(text: str, *, cuts: tuple[int, ...]) -> list[tuple[int, int, str]]:
    """Return the open-tail spans in ``text``: tokens with no trailing boundary (#1508).

    The spans are :data:`_OPEN_TAIL_ID_RE` and :func:`_open_spans`, seeded with those ids
    and the anchored ``_ID_RE`` matches: every UUID wherever it appears, and every secret that
    starts at a word boundary, at a soft-wrap seam in ``cuts``, or inside a masked token, so
    each secret of a welded chain masks (#1615). A seam counts because the soft-wrap view joins
    the rows with nothing between them: a chain the TUI moved onto its own rows is welded onto
    the last word of the row above. A token welded to the word after it (``<UUID>zz``) has no
    trailing boundary, so the anchored mask never matches it. It used to mask only when the
    caller's width-refit trim happened to cut the following word away, so whether it showed
    depended on how long the rest of the row rendered.

    These are scanned ONCE over the unmasked text and unioned at render; they never feed a
    fixed point. A greedy open-tail match runs over the prefix of the next token in a welded
    chain (``env_01<a>env_01<b>...`` reads as ``env_01<a>env`` up to the ``_``). Fed back as
    masked cells, it would erase the prefixes the anchored fixed point needs to unwind that
    chain from its end, and the chain would show.
    """
    ids = [m.span(1) for m in _OPEN_TAIL_ID_RE.finditer(text)]
    seeds = ids + [m.span() for m in _ID_RE.finditer(text)]
    return [(s, e, _REDACTED) for s, e in ids + _open_spans(text, cuts, seeds)]


def _fixed_point_coverage(
    text: str,
    ranges: list[tuple[int, int]],
    scan: Callable[[str], list[tuple[int, int, str]]],
    *,
    max_scans: int,
) -> tuple[bytearray, bool]:
    r"""Scan each range of ``text`` to a fixed point; return the coverage and if it settled.

    Stop after ``max_scans`` scans and report ``False`` if the last one still added coverage.
    """
    # Iterate the screen scan over each range until nothing new is covered, marking a map fed
    # ONLY by its own coverage, so no other scan can remove a boundary this one relies on. NUL
    # stands in for a masked cell: it preserves length and matches no core, and gives its
    # neighbours the `\b` a freshly-masked run exposes.
    cov = bytearray(len(text))
    scans = 0
    while scans < max_scans:
        scans += 1
        probe = "".join("\x00" if cov[i] else ch for i, ch in enumerate(text))
        added = False
        for lo, hi in ranges:
            for s, e, _ in scan(probe[lo:hi]):
                s, e = lo + s, lo + e
                if cov.find(0, s, e) >= 0:
                    cov[s:e] = b"\x01" * (e - s)
                    added = True
        if not added:
            return cov, True
    return cov, False


#: The most scans the per-row and hard-run screen fixed points get before they fail closed
#: (#1612): the same cap, for the same reason, as :data:`_SEAM_MAX_SCANS` for the soft-wrap
#: views. Uncapped, a hard-wrapped 40 x 120 chain of welded ids took about 230 ms per frame.
_SCREEN_MAX_SCANS = 16


def _capped_coverage(
    text: str,
    ranges: list[tuple[int, int]],
    scan: Callable[[str], list[tuple[int, int, str]]],
    *,
    max_scans: int,
) -> bytearray:
    """Scan each range of ``text`` to its own capped fixed point; fail closed where one is cut.

    A range still adding coverage after ``max_scans`` scans has every non-space character
    masked, so the cap only bounds the cost: it never leaves visible a non-space character the
    uncapped scan would have hidden. (Whitespace inside a ``bearer`` match can show; no value
    class holds a space, so no secret character does.) Each range is
    independent (the scan sees only its own slice), so capping them one at a time masks
    exactly what one multi-range fixed point masks, and a crafted range fails closed alone.
    """
    cov = bytearray(len(text))
    for lo, hi in ranges:
        part, settled = _fixed_point_coverage(
            text[lo:hi], [(0, hi - lo)], scan, max_scans=max_scans
        )
        cov[lo:hi] = part if settled else _fail_closed(text[lo:hi])
    return cov


def _fail_closed(text: str) -> bytearray:
    """Return the coverage a capped scan falls back to: every non-space character of ``text``."""
    return bytearray(0 if ch.isspace() else 1 for ch in text)


def _render_coverage(text: str, cov: bytearray) -> str:
    """Replace each maximal run of covered cells in ``text`` with one ``<redacted>`` token."""
    runs: list[tuple[int, int, str]] = []
    i = 0
    while i < len(text):
        if cov[i]:
            j = i + 1
            while j < len(text) and cov[j]:
                j += 1
            runs.append((i, j, _REDACTED))
            i = j
        else:
            i += 1
    return _apply_spans(text, runs)


def _redact_screen_row(row: str) -> str:
    r"""Mask id/secret shapes in one pyte-rendered row, plus a real id welded onto a word.

    This surface has no cut signal. pyte renders the grid before redaction runs and erases
    the escape that welded a word onto an identifier: ``agent\x1b[32menv_<ULID>`` arrives as
    the row ``agentenv_<ULID>``, byte-identical to a literal ``userenv_<ULID>``. So the
    log-path cut-anchored pass (:func:`_cut_spans`) cannot help here -- there is nothing left
    to anchor on.

    Every mask runs ANCHORED, exactly as the old ``redact_secrets(redact_ids(row))`` pass, so
    a standalone id or secret masks as before and no ordinary word is over-masked. Two
    UNANCHORED matches join them: :data:`_SCREEN_GLUED_ID_RE`, the real id shape, which covers
    an id a consumed escape welded onto the word before it (``agentenv_01<...>``); and
    :func:`_screen_welded_uuid_spans`, a UUID whose leading hex group a greedy id, glued id or
    secret core ate, welding it onto that core (``ghp_<16 hex chars>12345678-...``, or the
    glued ``agentenv_01<...>12345678-...``, #1496). The secrets stay anchored on purpose: a
    glued secret core (``sk-``, ``glpat-``, ``xoxb-``) matches inside an
    ordinary hyphenated word (``risk-assessment-checklist`` -> ``ri<redacted>``), so with no
    cut to confirm a real weld, unanchoring them destroys readable text.

    Masks replace with the NEUTRAL ``<redacted>`` token here, dropping the readable
    ``env_``/``session_``/``cse_`` prefix the log path keeps. That is what closes an id welded
    to another id: ``env_01<a>session_01<b>`` masks the second id first, and the ``<`` of its
    neutral token gives the first id the trailing boundary it lacked, so the fixed point below
    masks it too. Keeping the prefix would leave ``session_`` (word characters) there and the
    first id would stay bare. The screen is a display surface, so the missing marker is only
    cosmetic; the log path keeps it.

    The spans are UNIONED through :func:`_apply_spans`, not applied by sequential ``sub`` (a
    sequential sub can mask LESS -- a mask inserts a ``<`` that shortens a later match below
    its minimum), and the union runs to a FIXED POINT (a ``<redacted>`` token masking inserts
    is a boundary that can expose a neighbour). It terminates because each pass masks strictly
    more and a ``<redacted>`` token never matches a core. It is also BOUNDED: a row still
    masking after :data:`_SCREEN_MAX_SCANS` passes (a crafted chain of welded tokens needs one
    pass each) fails closed, with every non-space character masked (#1612).

    The TRAILING anchor is a different matter (#1508). A UUID, a secret or a real ``01``-shape
    id welded to the word AFTER it (``<UUID>zz``) is masked by :func:`_screen_open_tail_spans`,
    which keeps the leading ``\b`` and drops the trailing one. Before, such a token masked only
    when the caller's width-refit trim happened to cut the following word away. Those spans
    are unioned with the fixed point's coverage, never fed into it; a row they add nothing to
    renders exactly as the fixed point alone renders it. The same pass masks every UUID
    wherever it appears (``run_<UUID>``, ``agent<UUID>``, a chain of UUIDs) and every secret
    that starts inside a masked token, so each secret of a welded chain (``ghp_<a>ghp_<b>``,
    ``AKIA<a>AKIA<b>``, ``bearer <a>bearer <b>``) masks (#1615).

    RESIDUE on this surface, stated because there is no cut to distinguish it: a SECRET welded
    onto an ordinary word before it (``agentghp_<a>``; secrets keep their leading anchor) and
    a welded id that lacks the ``01`` shape are not masked. (An id of any shape that starts
    inside a masked token, or right at its end, is masked, #1617.) The second includes a look-alike
    welded to the word after it (``session_ABCDEF_x``). The pty screen's width-refit trim can
    still happen to cut the ``_x`` away and mask it, so whether such a look-alike shows depends
    on the row's rendered length; a real ``01``-shape id does not. A welded chain of real
    ``01``-shape ids is masked whole (#1612).

    All of these need an attacker-influenced escape from Clauster's own bridge, and the endpoint
    is AUTH-gated. The split case (a control char INSIDE an id) is not a gap: pyte joins the
    halves into one matchable run the anchored pass catches.
    """
    masked = row
    for _ in range(_SCREEN_MAX_SCANS):
        again = _apply_spans(masked, _screen_spans(masked))
        if again == masked:
            break
        masked = again
    else:  # still masking at the cap: a crafted chain, so fail closed (#1612)
        return _render_coverage(row, _fail_closed(row))
    tail = _screen_open_tail_spans(row, cuts=())
    if not tail:
        return masked
    # The NUL-probe fixed point covers the same cells as the rewrite loop above: no core can
    # match a character of `<redacted>`, and NUL and `<`/`>` give the same `\b` and `\s` answer.
    cov = _capped_coverage(row, [(0, len(row))], _screen_spans, max_scans=_SCREEN_MAX_SCANS)
    if all(cov.find(0, s, e) < 0 for s, e, _ in tail):
        return masked  # the open-tail spans add nothing: keep the row exactly as it was
    for s, e, _ in tail:
        cov[s:e] = b"\x01" * (e - s)
    return _render_coverage(row, cov)


def redact_screen_text(rows: list[str]) -> list[str]:
    r"""Redact a rendered terminal screen (already-plaintext cells) row by row.

    The live pty-screen view (#534) feeds pyte-RENDERED rows here, never raw bytes — pyte has
    already consumed every escape sequence, so this does NOT :func:`strip_ansi`. Each row is
    masked by :func:`_redact_screen_row`. Beyond the standalone id/secret masks the old pass
    ran, it also masks a real id a consumed escape welded onto the word before it (the tight
    :data:`_SCREEN_GLUED_ID_RE` shape), so ``agentenv_01<...>`` masks while an ordinary name
    such as ``resolve_session_transcript`` stays readable (#1433). See that helper for what is
    covered and what is residue on this cut-less surface.

    Row COUNT is preserved (the mask runs per row), but a row's LENGTH can change in EITHER
    direction. A mask usually shrinks a match to the ten-character ``<redacted>`` token, but
    :func:`_apply_spans` also replaces a CLIPPED span-piece shorter than the token with the
    full token, so a row can GROW (``Bearer env_01ABCDEF`` -> ``<redacted><redacted>``, one
    longer). Re-fitting each row to the exact terminal width, and re-redacting whatever a trim
    shears, is the caller's job (:meth:`clauster.pty_screen.PtyScreen.frame` and
    :meth:`~clauster.pty_screen.PtyScreen._fit_redacted_row`), not this text-only helper's.

    Best-effort defense-in-depth, like the rest of this module: a novel high-entropy value
    can still slip through (see the ``_SECRET_RES`` note), and this row-at-a-time helper does
    not see a secret that wraps onto the next row -- :func:`redact_wrapped_screen_rows` does,
    for the rows the caller groups. AUTH-gating the pty-screen endpoint is the *primary*
    control; this only narrows the obvious-identifier surface a live screen exposes.
    """
    return [_redact_screen_row(row) for row in rows]


#: The one core that can match across whitespace is ``bearer\s+<value>``, so it is the only
#: one a soft wrap at a SPACE can split between its keyword and its value. A seam whose left
#: side ends in this word keeps one space in :func:`_seam_view`'s ``spaced`` view.
#: ``test_bearer_is_the_only_whitespace_core`` fails if a second such core is added.
#:
#: No leading ``\b``: the text before the word may be a welded neighbour row, so a boundary
#: the screen shows (the row's own indent) can be missing here. A space inserted after a
#: ``bearer`` that was only the tail of a longer word costs nothing, because the plain view
#: still reads that seam with no space.
_SCREEN_BEARER_SEAM_RE = re.compile(r"bearer\Z", re.IGNORECASE)

#: The most scans one soft-wrap view gets in :func:`redact_wrapped_screen_rows` before it fails
#: closed. Ordinary output settles in two or three: one scan per token a freshly masked
#: neighbour exposes, plus one that finds nothing new. Only a crafted chain of tokens welded end
#: to end needs more, one scan each, and a full 40 x 120 screen of them took about 250 ms per
#: view (#1508).
_SEAM_MAX_SCANS = 16


def _screen_seam_spans(text: str, cuts: tuple[int, ...]) -> list[tuple[int, int, str]]:
    r"""Return :func:`_screen_spans` plus every mask anchored at a soft-wrap seam in ``cuts``.

    :func:`_seam_view` drops the layout whitespace at a seam, so the text either side is
    adjacent. That is right when the terminal broke a token mid-way, and wrong when it broke
    at a space: then the seam was a word boundary, and the join has welded two words. A seam
    is therefore treated as a POSSIBLE boundary, exactly as the log path treats the position
    of a removed escape (#1379): the masks are retried starting at each seam
    (:func:`_cut_spans`) and ending at each seam (:func:`_trailing_cut_spans`), and every
    span is unioned. A union can only mask more.

    An id or secret found at a seam is a greedy match too, so it is passed to
    :func:`_screen_welded_uuid_spans` with the anchored ones: a UUID welded onto it loses its
    leading hex group exactly as it does after an anchored match (#1496).
    """
    spans = _screen_spans(text)
    greedy_spans: list[tuple[int, int]] = []
    for anchored, opened, closed, _keeps_prefix, single_run in _MASKS:
        found = _cut_spans(text, cuts, opened, closed, False, single_run)
        found += _trailing_cut_spans(text, cuts, opened, False)
        spans += found
        if anchored is _ID_RE or anchored in _SECRET_RES:
            greedy_spans += [(s, e) for s, e, _ in found]
    spans += _screen_welded_uuid_spans(text, greedy_spans)
    return spans


def _seam_view(
    rows: list[str], soft_seams: list[bool], *, spaced: bool
) -> tuple[str, list[int], tuple[int, ...]]:
    r"""Rebuild the logical line across the soft-wrap seams of ``rows`` (#1508).

    Returns ``(text, cells, cuts)``. ``text`` is the rows joined with the layout whitespace
    removed at every soft seam: the trailing padding of the upper row and the hanging indent
    of the lower one. A hard seam (``soft_seams[k]`` False) joins verbatim, as the join scan in
    :func:`redact_wrapped_screen_rows` does. ``cells[i]`` is the offset of ``text[i]`` in the
    verbatim join of ``rows``, or ``-1`` for an inserted separator. ``cuts`` are the offsets in
    ``text`` where a soft seam joined.

    With ``spaced`` set, a soft seam whose upper side ends in ``bearer`` keeps one space, so a
    ``bearer`` header the terminal wrapped at its internal space still matches with a value
    that ALSO wraps mid-token further on. Every other seam joins with nothing in both views.
    """
    text = ""
    cells: list[int] = []
    cuts: list[int] = []
    offset = 0
    for k, row in enumerate(rows):
        soft_above = k > 0 and soft_seams[k - 1]
        soft_below = k < len(soft_seams) and soft_seams[k]
        start = len(row) - len(row.lstrip()) if soft_above else 0
        end = len(row.rstrip()) if soft_below else len(row)
        text += row[start:end]
        cells.extend(range(offset + start, offset + end))
        offset += len(row)
        if soft_below:
            if spaced and _SCREEN_BEARER_SEAM_RE.search(text[-6:]):
                text += " "
                cells.append(-1)
            cuts.append(len(text))
    return text, cells, tuple(cuts)


def redact_wrapped_screen_rows(
    rows: list[str], *, hard_seams: list[bool], soft_seams: list[bool]
) -> list[str]:
    r"""Redact a wrapped run of screen rows, returning one redacted row per input row.

    pyte fills a hard-wrapped row edge-to-edge and continues the text on the next row, so a
    token the wrap breaks becomes two fragments that neither row matches, and it reaches the
    browser unmasked (#1487, safety invariant 4). Per-row redaction, on the other hand, masks
    every WHOLE token a row holds -- including one welded at the row's own edge, because the
    edge supplies the boundary -- so the only gap it leaves is the SPLIT token.

    So this masks BOTH, but as TWO independent fixed points that meet only at render. A single
    shared map would be order-dependent: a greedy joined match could mark a row-local token's head
    before the round that would match it, and a covered cell never un-covers, so the tail would
    leak. Instead:

    * ``row_cov`` scans each row on its OWN edges to a fixed point, over a probe built from
      ``row_cov`` alone. This reproduces :func:`_redact_screen_row` per row exactly, so by
      construction it can never mask LESS than the per-row pass -- including a token welded at the
      row's edge, and one a neighbour's mask exposes.
    * ``join_cov`` scans each hard-wrapped run of rows, joined, to a fixed point, over a probe
      built from ``join_cov`` alone. This is the SPLIT-token catch the wrap needs.

    Each scan uses a LENGTH-PRESERVING probe (a masked cell reads as NUL: it matches no core and
    gives its neighbours the ``\b`` a freshly-masked run exposes). Because neither map feeds the
    other, neither can delete a boundary the other needs. Each row is then rendered from the UNION
    of the two maps -- every masked run becomes ``<redacted>`` inside that row -- so a mask that
    shortens or grows a row never shifts a NEIGHBOUR row, and the caller fits each returned row to
    the fixed width.

    A benign word the wrap splits so a fragment looks like a token (``resolve_`` on one row,
    ``session_transcript`` on the next) is masked by ``row_cov``, exactly as it was before the
    wrap-aware path existed. That is the safe direction: on this surface, not leaking beats
    keeping a look-alike readable (safety invariant 4).

    Each seam between ``rows[k]`` and ``rows[k + 1]`` carries two flags, and at least one is
    normally set. ``hard_seams[k]`` is True when pyte wrapped the row itself (the caller's
    edge-to-edge test); ``join_cov`` joins only the runs of rows these seams connect.
    ``soft_seams[k]`` is True when the seam can be a SOFT wrap: the program in the terminal
    (Claude's TUI) broke the line itself, so the upper row can stop short of the edge and the
    lower row can start after a hanging indent (#1508). A verbatim join puts that whitespace
    inside a token the wrap split, so it cannot match. When any seam is soft, a third map,
    ``seam_cov``, is built from the :func:`_seam_view` views of the logical line (the layout
    whitespace removed), each scanned to its own fixed point with every soft seam as a possible
    boundary (:func:`_screen_seam_spans`). It joins the union at render. With no soft seam the
    result is exactly what the hard-wrap path gave before.

    A fourth map, ``tail_cov``, holds :func:`_screen_open_tail_spans` over each row, each hard
    run and each soft-wrap view: a UUID, secret or real id welded to the word AFTER it, every
    UUID wherever it appears, and each secret of a welded chain (#1615). It is scanned once and
    never fed into a fixed point, and it joins the union at render.

    A row the soft-wrap and open-tail maps add no cell to renders byte for byte as before: a
    row no hard seam touches as :func:`_redact_screen_row` renders it alone, and a row in a hard
    run from the same two maps as before. A row they add cells to masks a superset of the cells
    it masked before, but the rendered string can differ, so the caller's width-refit trim
    (:meth:`clauster.pty_screen.PtyScreen._fit_redacted_row`) may no longer happen to cut it.
    No real ``01``-shape id, UUID or secret depends on that trim any more, because ``tail_cov``
    masks one welded to the word after it (``<UUID>zz``) whatever the row's rendered length.
    An id look-alike without the ``01`` shape still can (see :func:`_redact_screen_row`).

    Every fixed point here is BOUNDED, because it runs in the keeper's PTY drain loop and a
    crafted screen (a long chain of welded ids) needs one full scan per id. Each soft-wrap view
    gets at most :data:`_SEAM_MAX_SCANS` scans, and each row (``row_cov``) and each hard run
    (``join_cov``) gets at most :data:`_SCREEN_MAX_SCANS` (#1612). A view, row or run that has
    not settled by then FAILS CLOSED: every non-space character in it is masked
    (:func:`_capped_coverage`). Falling back to the other maps alone would let a crafted chain
    switch off the catch for a secret beside it. A row or run that settles is masked exactly as
    before the cap, and :func:`_redact_screen_row` fails closed on the same cap, so ``row_cov``
    still reproduces it.
    """
    seams = max(len(rows) - 1, 0)
    if len(hard_seams) != seams or len(soft_seams) != seams:
        raise ValueError(
            f"{len(rows)} rows need {seams} seams, got {len(hard_seams)} hard"
            f" and {len(soft_seams)} soft"
        )
    joined = "".join(rows)
    n = len(joined)
    bounds: list[tuple[int, int]] = []
    offset = 0
    for row in rows:
        bounds.append((offset, offset + len(row)))
        offset += len(row)

    # Each run of rows the hard seams join, as one line: catches a token pyte's wrap SPLIT. The
    # runs are exactly the groups a caller made before soft seams existed, so this map is the
    # one those groups got. A whole-group verbatim join would NOT be: a `bearer` on an earlier
    # row could then take a later row's `bearer` as its value and hide that header (#1508).
    hard_runs: list[tuple[int, int]] = []
    first = 0
    for k in range(len(rows)):
        if k == len(rows) - 1 or not hard_seams[k]:
            if k > first:  # a single row is already `row_cov`
                hard_runs.append((bounds[first][0], bounds[k][1]))
            first = k + 1

    # Each row on its own edges: reproduces the per-row pass exactly.
    row_cov = _capped_coverage(joined, bounds, _screen_spans, max_scans=_SCREEN_MAX_SCANS)
    join_cov = _capped_coverage(joined, hard_runs, _screen_spans, max_scans=_SCREEN_MAX_SCANS)

    # A token welded to the word after it, scanned once and never fed into a fixed point (see
    # `_screen_open_tail_spans`), over each row, each hard run and each soft-wrap view below.
    tail_cov = bytearray(n)
    for lo, hi in bounds + hard_runs:
        for s, e, _ in _screen_open_tail_spans(joined[lo:hi], cuts=()):
            tail_cov[lo + s : lo + e] = b"\x01" * (e - s)

    # The logical line across a soft wrap (#1508), projected back onto the same cells.
    seam_cov = bytearray(n)
    if any(soft_seams):
        views = [_seam_view(rows, soft_seams, spaced=False)]
        spaced_view = _seam_view(rows, soft_seams, spaced=True)
        if spaced_view[0] != views[0][0]:  # no seam ends in `bearer`: the same view twice
            views.append(spaced_view)
        for text, cells, cuts in views:
            scan = functools.partial(_screen_seam_spans, cuts=cuts)
            # Fails closed: a view that does not settle is masked whole, rather than stop masking.
            cov = _capped_coverage(text, [(0, len(text))], scan, max_scans=_SEAM_MAX_SCANS)
            for s, e, _ in _screen_open_tail_spans(text, cuts=cuts):
                cov[s:e] = b"\x01" * (e - s)
            for i, cell in enumerate(cells):
                if cov[i] and cell >= 0:
                    seam_cov[cell] = 1

    out: list[str] = []
    for k, (lo, hi) in enumerate(bounds):
        cov = bytearray(
            row_cov[i] or join_cov[i] or seam_cov[i] or tail_cov[i] for i in range(lo, hi)
        )
        extra = any(cov[i - lo] and not (row_cov[i] or join_cov[i]) for i in range(lo, hi))
        if not extra and not (k and hard_seams[k - 1]) and not (k < seams and hard_seams[k]):
            # A row no hard seam touches was rendered alone before soft seams existed. Unless the
            # soft-wrap or open-tail maps mask more of it, render it exactly that way, token for
            # token: the union render below can merge overlapping masks into fewer tokens.
            out.append(_redact_screen_row(rows[k]))
            continue
        out.append(_render_coverage(joined[lo:hi], cov))
    return out


# ---------------------------------------------------------------------------
# Exact-value redaction (#1621): the secrets Clauster itself knows.
#
# Everything above guesses from the SHAPE of the text, and a shape filter cannot be complete:
# each fix in the 1.3 run exposed the next edge case. The values that matter most, the
# environment and session ids that open a remote session, are not guesses. Clauster reads
# them from the bridge's debug log, its pointer file and its connect URL. So the guarantee
# rests on matching those exact values, and the shape masks stay as best-effort cover for
# third-party secrets Clauster never learns.
#
# The store holds the values in memory only, per OWNER (an instance id, the pty keeper, the
# background-job listing), and never writes them anywhere. Matching uses every owner's
# values on every text: a value of one instance is masked in another instance's output too.
#
# The matcher works on the SQUEEZED text: every character that cannot be part of a value
# (anything outside ``[A-Za-z0-9_-]``) removed. A wrap, a line break, padding, a box
# border, an escape or an invisible character then cannot split a value, because each one
# is removed before the search. Only the characters of the value itself are masked; the
# removed characters between its pieces stay as they were.
# ---------------------------------------------------------------------------

#: The shortest run of a known value's random part that is masked. A run this long is never
#: shown on any path, whole or reassembled across a wrap. A shorter run is not the value: it
#: shows only where the rest of the value is not on screen (scrolled off, overwritten, not yet
#: printed) or is already hidden by a shape mask.
KNOWN_FRAGMENT_MIN = 7

#: The length of the anchors: every run of this many characters of each value's random part is
#: an anchor. The search reads the squeezed text only at the offsets ``0, 4, 8, ...`` (a
#: GRID) and looks each 4-character piece up among the anchors. Any run of
#: :data:`KNOWN_FRAGMENT_MIN` (``2 * 4 - 1``) characters starts at most 3 characters before a
#: grid offset, so the piece at that offset lies inside the run and is an anchor: the search
#: finds every such run. Reading the grid is ``re.findall`` and ``isdisjoint``, both in C, so
#: the cost of a text that holds no value does not grow with the number of stored values. A
#: ``str.find`` per anchor was a Python loop of 200 calls per line, and one alternation of all
#: anchors in a regex was slower still.
_KNOWN_ANCHOR = 4
_KNOWN_GRID_RE = re.compile(".{4}", re.DOTALL)

#: What the squeeze keeps: the characters a value may hold. A value with any other character
#: is not stored, so the squeeze can never remove a character of a stored value.
_KNOWN_VALUE_RE = re.compile(r"[A-Za-z0-9_-]+")
_NOT_KNOWN_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]+")

#: The fixed prefix of an id. It is not random, so it is not part of the random part.
_KNOWN_PREFIX_RE = re.compile(r"(?:env|session|cse)_")

#: The shortest random part a stored value may have. A real id has 24 characters after its
#: prefix (``01`` and 22 more) and a UUID has 36. A shorter value is not a real credential,
#: and storing one would mask ordinary text, so it is not stored. The shape masks still apply
#: to it.
_KNOWN_RANDOM_MIN = 16

#: The squeeze runs block by block (a multiple of 4, so the grid is the same in every block),
#: and the way back from a squeezed offset to the text is built only for a block that holds a
#: match. So a 10 MB log costs no Python step per character, and no step per word of a block
#: with no match.
_KNOWN_BLOCK = 1024


class _KnownMatcher(NamedTuple):
    """The compiled form of every stored value; rebuilt when the store changes."""

    values: tuple[str, ...]
    random_starts: tuple[int, ...]  #: where each value's random part starts (after the prefix)
    anchors: dict[str, tuple[tuple[int, int], ...]]  #: piece -> (value index, offset in value)
    value_set: frozenset[str]  #: ``values`` as a set, so an add can skip what is stored


_known_lock = threading.Lock()
_known_owners: dict[str, frozenset[str]] = {}
#: For each stream owner (``<owner>#stream``), the forms each bridge run's stream stored, by
#: run. It only counts: every form here is also in ``_known_owners``, which masks it.
_stream_runs: dict[str, dict[str, frozenset[str]]] = {}
#: For each stream owner, the forms the rule from before the count per run admits: the first
#: values of each kind over the owner's whole life. Also only a count (TASK-475).
_stream_lifetime: dict[str, frozenset[str]] = {}
#: Read without the lock: a reader takes one reference to an immutable matcher.
_known_matcher: _KnownMatcher | None = None


def _known_forms(value: object) -> frozenset[str]:
    """Return the forms of ``value`` the store holds: none, the value, or a session id pair.

    A ``session_<id>`` and the ``cse_<id>`` code-session id of the same session share their
    random part, so each one stores both.

    A value whose random part repeats a run of :data:`KNOWN_FRAGMENT_MIN` characters is not
    stored. It is not random, so it is not a real id (for 22 random characters the chance of
    a repeat is about 1 in 10^10). Storing it would mask ordinary text such as ``AAAAAAA``,
    and a long run of such text could match it at every position, which would make the
    search cost more than linear.
    """
    if not isinstance(value, str) or _KNOWN_VALUE_RE.fullmatch(value) is None:
        return frozenset()
    prefix = _KNOWN_PREFIX_RE.match(value)
    body = value[prefix.end() :] if prefix else value
    if len(body) < _KNOWN_RANDOM_MIN:
        return frozenset()
    runs = len(body) - KNOWN_FRAGMENT_MIN + 1
    if len({body[i : i + KNOWN_FRAGMENT_MIN] for i in range(runs)}) < runs:
        return frozenset()
    if prefix is not None and prefix.group() in ("session_", "cse_"):
        return frozenset({f"session_{body}", f"cse_{body}"})
    return frozenset({value})


def _matcher_with(base: _KnownMatcher | None, added: Iterable[str]) -> _KnownMatcher:
    """Return a new matcher that holds ``base`` and the values of ``added`` it lacks.

    ``base`` is never changed: a reader that holds it keeps a whole matcher. Only the new
    values are compiled. The rest is copied in C, so storing one more value does not cost a
    Python step per value already stored.
    """
    base = base or _KnownMatcher((), (), {}, frozenset())
    new = sorted(frozenset(added) - base.value_set)
    if not new:
        return base
    values, starts, anchors = list(base.values), list(base.random_starts), dict(base.anchors)
    for value in new:
        index = len(values)
        values.append(value)
        prefix = _KNOWN_PREFIX_RE.match(value)
        start = prefix.end() if prefix else 0
        starts.append(start)
        for offset in range(start, len(value) - _KNOWN_ANCHOR + 1):
            piece = value[offset : offset + _KNOWN_ANCHOR]
            anchors[piece] = (*anchors.get(piece, ()), (index, offset))
    return _KnownMatcher(tuple(values), tuple(starts), anchors, base.value_set | frozenset(new))


def _rebuild_known_matcher() -> None:
    """Compile the union of every owner's values; the caller holds :data:`_known_lock`."""
    global _known_matcher
    values = frozenset().union(*_known_owners.values())
    if _known_matcher is not None and values == _known_matcher.value_set:
        return  # another owner still holds every value: nothing to recompile (a per-call owner)
    _known_matcher = _matcher_with(None, values) if values else None


def remember_known_values(owner: str, *values: str | None) -> None:
    """Add ``values`` to the exact-value store under ``owner``; ignore what is not a value.

    Call this the moment Clauster learns a secret value. From then on every redactor in this
    module masks it. A value that is ``None``, too short, or holds a character outside
    ``[A-Za-z0-9_-]`` is skipped, never raised on: a caller in the poll loop must not fail on
    an odd value, and the shape masks still apply to it.
    """
    global _known_matcher
    forms = frozenset().union(*(_known_forms(value) for value in values))
    if not forms or forms <= _known_owners.get(owner, frozenset()):
        return  # the common case: the poll loop re-assigns a value it already stored
    with _known_lock:
        _known_owners[owner] = _known_owners.get(owner, frozenset()) | forms
        _known_matcher = _matcher_with(_known_matcher, forms)  # an add compiles only the new


def replace_known_values(owner: str, values: Iterable[str | None]) -> None:
    """Make ``values`` the whole set ``owner`` holds, for an owner that re-reads its values."""
    forms = frozenset().union(*(_known_forms(value) for value in values))
    if forms == _known_owners.get(owner, frozenset()):
        return
    with _known_lock:
        if forms:
            _known_owners[owner] = forms
        else:
            _known_owners.pop(owner, None)
        _rebuild_known_matcher()


def forget_known_values(owner: str) -> None:
    """Drop every value ``owner`` holds, when the instance or session that owns them is gone.

    The values a log stream learned for ``owner`` (:func:`remember_stream_value`) go with them.
    """
    stream = _stream_owner(owner)
    if owner not in _known_owners and stream not in _known_owners:
        return
    with _known_lock:
        _known_owners.pop(owner, None)
        _known_owners.pop(stream, None)
        _stream_runs.pop(stream, None)
        _stream_lifetime.pop(stream, None)
        _rebuild_known_matcher()


def _stream_owner(owner: str) -> str:
    """Return the owner key for the values a log stream learned for ``owner``.

    Safe while no real owner holds a ``#``: instance ids are UUIDs, and the fixed owners are
    ``pty-keeper`` and ``background-jobs`` (plus ``background-jobs:<uuid>``).
    """
    return f"{owner}#stream"


def _form_kind(form: str) -> str:
    """Return a stored form's kind: ``"env"``, ``"session"`` (also ``cse_``), or ``"other"``."""
    prefix = _KNOWN_PREFIX_RE.match(form)
    if prefix is None:
        return "other"
    return "env" if prefix.group() == "env_" else "session"


def _count_kind(forms: frozenset[str], kind: str) -> int:
    """Count the values of ``kind`` in ``forms``; a session id and its ``cse_`` twin count once."""
    return sum(1 for form in forms if _form_kind(form) == kind and not form.startswith("cse_"))


def remember_stream_value(owner: str, value: str, *, run: str, cap: int, limit: int) -> None:
    """Store ``value`` that a log stream read for ``owner``, unless that kind is at its cap.

    Text a stream reads (tool output the bridge echoes) is not trusted the way the record is,
    so the stream's values sit under an owner of their own (``<owner>#stream``), and each kind
    (``env``, ``session``, other) takes at most ``cap`` of them for each bridge ``run`` (the
    log the stream reads) under the count per run, plus any that the lifetime rule below
    adds, across every connection to that run, not per connection: a
    reconnecting client cannot add ``cap`` more each time. A new run (a resume keeps the
    owner) has a fresh count, and the values earlier runs stored stay stored, so they stay
    masked. ``limit`` bounds the values of a kind that all runs together store. The values
    the record itself stores (:func:`remember_known_values` under ``owner``) do not count: a
    value the record holds is not stored again, and one the stream stored before the record
    learned it is not counted. The count and the add happen under the lock, so two sockets
    cannot both pass it.

    The rule from before the count per run (``cap`` of a kind over the owner's whole life,
    kept in :data:`_stream_lifetime`) still stores what it stored, so this stores every value
    that rule stores, for every order of calls, and so masks no less. That rule can add its
    ``cap`` past ``limit``, so a kind holds at most ``limit + cap`` values the record does not.
    """
    global _known_matcher
    forms = _known_forms(value)
    if not forms:
        return
    stream = _stream_owner(owner)
    with _known_lock:
        held = _known_owners.get(stream, frozenset())
        record = _known_owners.get(owner, frozenset())
        kind = _form_kind(next(iter(forms)))
        lifetime = _stream_lifetime.get(stream, frozenset())
        if not forms <= lifetime | record and _count_kind(lifetime - record, kind) < cap:
            _stream_lifetime[stream] = lifetime | forms
        elif forms <= held | record:
            return  # stored already, by the stream (in this run or an earlier one) or the record
        else:
            this_run = _stream_runs.get(stream, {}).get(run, frozenset())
            if _count_kind(this_run - record, kind) >= cap:
                return  # this run stored its share
            if _count_kind(held - record, kind) >= limit:
                return  # all runs together stored the most this owner may hold
        if forms <= held:
            return  # the stream stored it already: it takes no new slot of this run
        runs = _stream_runs.setdefault(stream, {})
        runs[run] = runs.get(run, frozenset()) | forms
        _known_owners[stream] = held | forms
        _known_matcher = _matcher_with(_known_matcher, forms)


def _known_grid_hits(
    squeezed: str, anchors: dict[str, tuple[tuple[int, int], ...]]
) -> Iterator[tuple[int, str]]:
    """Yield ``(offset, piece)`` for every grid piece of ``squeezed`` that is an anchor.

    The text is read in windows whose length is a multiple of 4, so the grid runs on unbroken
    from one window to the next. A window with no anchor at all, the common case, costs one
    ``findall`` and one ``isdisjoint``, both in C.
    """
    keys = anchors.keys()
    window = 4 * _KNOWN_BLOCK  # small, so a hit costs a Python walk of few pieces
    for start in range(0, len(squeezed), window):
        pieces = _KNOWN_GRID_RE.findall(squeezed, start, start + window)
        if keys.isdisjoint(pieces):
            continue
        for j, piece in enumerate(pieces):
            if piece in anchors:
                yield start + _KNOWN_ANCHOR * j, piece


def _known_runs(squeezed: str, matcher: _KnownMatcher) -> list[tuple[int, int]]:
    """Return every run of ``squeezed`` that is a piece of a stored value, long enough to mask.

    Each anchor on the grid is grown left and right for as long as the text keeps spelling
    the value it came from. The run is kept when it holds at least
    :data:`KNOWN_FRAGMENT_MIN` characters of the value's random part. An anchor inside a run
    already grown at the same alignment (``position - offset``) is skipped. An anchor past the
    end of that run is grown again: one character of the value replaced by another id
    character stops the first run, and the rest of the value after it must still be found.

    The cost is linear. Each grid offset holds one piece, a stored value repeats no run of
    :data:`KNOWN_FRAGMENT_MIN` characters (:func:`_known_forms`), so a piece has few places,
    and growing a run stops at the length of its value.
    """
    runs: list[tuple[int, int]] = []
    grown: dict[tuple[int, int], int] = {}  # (value index, alignment) -> end of the last run
    for at, piece in _known_grid_hits(squeezed, matcher.anchors):
        for index, offset in matcher.anchors[piece]:
            if at < grown.get((index, at - offset), -1):
                continue
            value = matcher.values[index]
            lo, first = at, offset
            while lo > 0 and first > 0 and squeezed[lo - 1] == value[first - 1]:
                lo -= 1
                first -= 1
            hi, last = at + _KNOWN_ANCHOR, offset + _KNOWN_ANCHOR
            while hi < len(squeezed) and last < len(value) and squeezed[hi] == value[last]:
                hi += 1
                last += 1
            grown[(index, at - offset)] = hi
            if last - max(first, matcher.random_starts[index]) >= KNOWN_FRAGMENT_MIN:
                runs.append((lo, hi))
    return runs


class _KnownBlocks:
    """The way back from an offset in the squeezed text to the text, built block by block."""

    def __init__(self, text: str, kept_before: list[int]) -> None:
        """Index ``text``; the squeeze kept ``kept_before[b]`` characters before block ``b``."""
        self._text = text
        self._kept_before = kept_before
        self._runs: dict[int, tuple[list[int], list[tuple[int, int]]]] = {}

    def _block_runs(self, block: int) -> tuple[list[int], list[tuple[int, int]]]:
        """Return the kept runs of one block and how many kept characters precede each."""
        cached = self._runs.get(block)
        if cached is None:
            lo = block * _KNOWN_BLOCK
            spans = [m.span() for m in _KNOWN_VALUE_RE.finditer(self._text, lo, lo + _KNOWN_BLOCK)]
            before = list(itertools.accumulate((e - s for s, e in spans), initial=0))[:-1]
            cached = self._runs[block] = (before, spans)
        return cached

    def pieces(self, lo: int, hi: int) -> list[tuple[int, int]]:
        """Return the spans of the text that hold the squeezed characters ``[lo, hi)``."""
        block = bisect.bisect_right(self._kept_before, lo) - 1
        pieces: list[tuple[int, int]] = []
        while lo < hi:
            before, spans = self._block_runs(block)
            base = self._kept_before[block]
            i = bisect.bisect_right(before, lo - base) - 1
            while 0 <= i < len(spans) and lo < hi:
                start = spans[i][0] + lo - base - before[i]
                take = min(spans[i][1] - start, hi - lo)
                pieces.append((start, start + take))
                lo += take
                i += 1
            block += 1
        return pieces


def _known_spans(text: str) -> list[tuple[int, int]]:
    """Return the spans of ``text`` that hold a stored value, or a long enough piece of one.

    The pieces of one value can lie in different spans with removed characters between them
    (a wrap, a line break, a removed escape); each span holds only characters of the value.
    Empty when nothing is stored, which is the cost of this pass for a Clauster that knows no
    value yet: one attribute read.
    """
    matcher = _known_matcher
    if matcher is None or not text:
        return []
    kept = [
        _NOT_KNOWN_CHARS_RE.sub("", text[i : i + _KNOWN_BLOCK])
        for i in range(0, len(text), _KNOWN_BLOCK)
    ]
    squeezed = "".join(kept)
    runs = _known_runs(squeezed, matcher)
    if not runs:
        return []
    # Most runs stand in the text as one unbroken piece. Such a run is found with `find` and
    # confirmed by counting the kept characters before it, both in C. Both read only the
    # blocks that hold the run, so a run that is split (or a far later copy of it) cannot make
    # one lookup read the rest of the text. Only a run that fails the check takes the index.
    kept_before = list(itertools.accumulate(map(len, kept), initial=0))
    blocks: _KnownBlocks | None = None
    spans: list[tuple[int, int]] = []
    cursor = kept_at = 0  # `text[:cursor]` holds `kept_at` kept characters
    for lo, hi in _merged(runs):
        first = bisect.bisect_right(kept_before, lo) - 1
        if cursor < first * _KNOWN_BLOCK:  # jump to the block that holds `lo`
            cursor, kept_at = first * _KNOWN_BLOCK, kept_before[first]
        last = bisect.bisect_right(kept_before, hi - 1) - 1
        piece = squeezed[lo:hi]
        at = text.find(piece, cursor, (last + 1) * _KNOWN_BLOCK)
        if at >= 0 and kept_at + len(_NOT_KNOWN_CHARS_RE.sub("", text[cursor:at])) == lo:
            spans.append((at, at + len(piece)))
            cursor = at + len(piece)
        else:
            if blocks is None:
                blocks = _KnownBlocks(text, kept_before)
            found = blocks.pieces(lo, hi)
            spans += found
            cursor = found[-1][1]
        kept_at = hi
    return spans


def _known_inside_anchored(text: str, known: list[tuple[int, int]]) -> bool:
    r"""Report whether every span in ``known`` lies inside an anchored id or UUID match.

    :func:`_sanitize` asks this only after :func:`_fast_path_misses` said its sequential path
    masks every anchored match as it stands in ``text``. Then a span inside one of the matches
    ``_ID_RE.finditer(text)`` or ``_UUID_RE.finditer(text)`` (exactly the matches
    :func:`redact_ids` replaces) is masked by that path already, so the line keeps it. That is
    what keeps an ordinary bridge line that prints a known id (``environment_id=env_<ULID>``)
    as cheap as before the store existed. A span the id and UUID masks do not cover (a known
    value welded, split, or inside a secret) sends the line to the union path: slower, never
    less masked.
    """
    covers = sorted(m.span() for rx in (_ID_RE, _UUID_RE) for m in rx.finditer(text))
    starts = [start for start, _ in covers]
    for start, end in known:
        i = bisect.bisect_right(starts, start) - 1
        if i < 0 or covers[i][1] < end:
            return False
    return True


def _render_known_row(row: str, cov: bytearray) -> str:
    """Mask the covered cells of one screen ``row`` and keep its length.

    A masked run of at least ten cells becomes ``<redacted>`` and the row is padded back to its
    length at the end. A shorter run becomes the same number of ``*``. So a row never grows,
    and no trim can cut a mask open or make a word boundary that a shape mask needs (#1359).
    """
    parts: list[str] = []
    i = 0
    while i < len(row):
        if not cov[i]:
            j = cov.find(1, i)
            j = len(row) if j < 0 else j
            parts.append(row[i:j])
        else:
            j = cov.find(0, i)
            j = len(row) if j < 0 else j
            parts.append(_REDACTED if j - i >= len(_REDACTED) else "*" * (j - i))
        i = j
    return "".join(parts).ljust(len(row))


def redact_known_screen_rows(rows: list[str]) -> list[str]:
    """Mask every stored value in a screen of already-redacted ``rows``; keep each row's length.

    The rows are read as one text in row order, so a value that a wrap, a hanging indent or a
    box border splits across rows is found whole. This runs AFTER the shape masks
    (:meth:`clauster.pty_screen.PtyScreen.frame`), on the rows that leave for the browser, so it
    can only mask more than they did. The pty keeper runs it with the values it knows, and the
    ``/ws/pty-screen`` reader runs it again with every value the Clauster process knows
    (:func:`clauster.pty_screen.read_new_screen_frame`).
    """
    spans = _known_spans("".join(rows))
    if not spans:
        return list(rows)
    cov = bytearray(sum(map(len, rows)))
    for start, end in spans:
        cov[start:end] = b"\x01" * (end - start)
    out: list[str] = []
    offset = 0
    for row in rows:
        part = cov[offset : offset + len(row)]
        out.append(_render_known_row(row, part) if part.find(1) >= 0 else row)
        offset += len(row)
    return out
