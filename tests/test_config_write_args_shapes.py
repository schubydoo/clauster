"""TASK-568 and TASK-572: more secret shapes are masked in the config editor views.

TASK-568: the MCP ``args`` shapes that TASK-558 left in clear (a secret under a flag with
another name, a positional token, a separate value that starts with ``-``, the item after a
``--no-*`` flag, ``--token abc`` as one item) are masked in the MCP tab, the Skills editor and
the Subagents editor, while a token count such as ``--max-tokens`` is no longer masked. A
differential test against the TASK-558 rule shows that nothing else is masked less.

TASK-572: a credential URL in the middle of a subagent frontmatter value is masked in the
content view, the parsed frontmatter field and the list.

The fixture values are plain placeholders.
"""

from __future__ import annotations

import base64
import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

from clauster import config_write as cw
from clauster import config_write_mcp as mcp
from clauster import config_write_skills as sk
from clauster import config_write_subagents as sub

MASK = cw.REDACTION_SENTINEL
HELD = "qvHELDvalue"
#: A placeholder in a known token shape (`gh?_` and 16 or more letters and digits).
SHAPED = "ghp_" + "qvHELDvalue" * 3


# --- the rule ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "shown"),
    [
        # A secret under a flag with another name: a key in the value names it.
        (["--header", f"Authorization: Bearer {HELD}"], ["--header", f"Authorization: {MASK}"]),
        (["-e", f"API_KEY={HELD}"], ["-e", f"API_KEY={MASK}"]),
        ([f"--env=GH_TOKEN={HELD}"], [f"--env=GH_TOKEN={MASK}"]),
        ([f"--header Authorization: Bearer {HELD}"], [f"--header Authorization: {MASK}"]),
        # A positional item in a known token shape.
        (["serve", SHAPED], ["serve", MASK]),
        ([f"--repo-key={SHAPED}"], [MASK]),
        # A separate value that starts with `-`.
        (["--token", f"-{HELD}"], ["--token", MASK]),
        (["--token", "-ab"], ["--token", MASK]),
        # The item after a --no-* flag.
        (["--no-auth-token", HELD], ["--no-auth-token", MASK]),
        # A flag and its value in one item.
        ([f"--token {HELD}"], [f"--token {MASK}"]),
        ([f"--token\t{HELD}"], [f"--token\t{MASK}"]),
        # Nothing in the value ends the mask: brackets, parentheses, `=`, spaces.
        (["--token=ab(cd)ef"], [f"--token={MASK}"]),
        (["--token=[ab]cd{ef}"], [f"--token={MASK}"]),
        ([f"--token ab(cd) {HELD}"], [f"--token {MASK}"]),
        ([f"API_KEY=ab)cd {HELD}"], [f"API_KEY={MASK}"]),
        # A credential URL anywhere in an item keeps the rest of the item.
        ([f"--db=postgres://u:{HELD}@h.example.com/x"], [f"--db={MASK}@h.example.com/x"]),
        # A value of only spaces still shows as the mask, as before. After `=` the spaces
        # are part of the value; after `:` they show, unless they are all there is.
        (["--token=  "], [f"--token={MASK}"]),
        ([f"--token=  {HELD}"], [f"--token={MASK}"]),
        ([f"Authorization:  {HELD}"], [f"Authorization:  {MASK}"]),
        (["Authorization:  "], [f"Authorization:{MASK}"]),
    ],
)
def test_each_listed_shape_is_masked(args: list, shown: list) -> None:
    assert cw.mask_secret_args(args) == shown


@pytest.mark.parametrize(
    "args",
    [
        ["--max-tokens", "4096"],
        ["--max-tokens=4096"],
        ["--MAX_TOKENS=4096"],
        ["--max-output-tokens", "100"],
        ["--max_new_tokens=100"],
        ["--num-tokens", "5"],
        ["--min-tokens 5"],
        ["--tokenizer", "gpt2"],
        ["MAX_TOKENS=4096"],
        ["--max-tokens", 4096],
        ["see the auth docs"],  # free text is not a chain of keys
        ["auth mode"],  # a word with no dash before a space is not a flag
        ["--token=", "x"],  # an empty `--token=` takes no separate value
        ["--header", "X-Mode: fast"],
        ["https://mcp.example.com/v1"],
    ],
)
def test_non_secret_flags_are_not_masked(args: list) -> None:
    assert cw.mask_secret_args(args) == args


def test_a_token_count_with_a_token_shaped_value_is_still_masked() -> None:
    assert cw.mask_secret_args(["--max-tokens", SHAPED]) == ["--max-tokens", MASK]


# --- the differential test ----------------------------------------------------------------------

_OLD_FLAG_RE = re.compile(r"-{1,2}(?P<name>[A-Za-z0-9][\w.\-]*)(?P<eq>=?)")


def _old_mask_secret_args(args: list[Any]) -> list[Any]:
    """The TASK-558 rule as main had it before TASK-568, kept here as the oracle."""
    out = list(args)
    for index, item in enumerate(args):
        flag = _OLD_FLAG_RE.match(item) if isinstance(item, str) else None
        if flag is None or not cw._SECRET_KEY_RE.search(flag["name"]):
            continue
        if flag["eq"]:
            if flag.end() < len(item):
                out[index] = item[: flag.end()] + MASK
        elif flag.end() == len(item) and not flag["name"].lower().startswith("no-"):
            value = args[index + 1] if index + 1 < len(args) else None
            if isinstance(value, str) and value and not value.startswith("-"):
                out[index + 1] = MASK
    return out


#: The token-count flags that TASK-568 deliberately shows in clear (AC 1). Nothing else may be
#: masked less than before.
_COUNT_FLAGS = ("--max-tokens", "--MAX_TOKENS", "--num-tokens")

#: Items that exercise every branch of both rules, alone and next to each other.
_CORPUS: list[Any] = [
    "--token",
    "--api-key",
    "--Auth",
    "--no-auth",
    "--author",
    "-password",
    "--max-tokens",
    "--MAX_TOKENS",
    "--num-tokens",
    "--port",
    "-e",
    "--token=",
    "--token=x",
    "--token=ab(cd)ef",
    "--token=  ",
    "--token  ",
    "--token x",
    "--max-tokens=4096",
    "--MAX_TOKENS=1",
    "--client-secret=a=b",
    "token=x",
    "API_KEY=x",
    "Authorization: Bearer x",
    "x",
    "",
    "-abc",
    "-v",
    "--verbose",
    "--",
    "-",
    "4096",
    SHAPED,
    "https://u:p@h",
    "--db=postgres://u:p@h",
    1,
    None,
]


def _old_masks_for_count_flag(args: list[Any], index: int) -> bool:
    """Whether the old rule masked ``args[index]`` only because of a token-count flag."""
    item = args[index]
    if isinstance(item, str) and item.split("=", 1)[0] in _COUNT_FLAGS:
        return True
    return index > 0 and args[index - 1] in _COUNT_FLAGS


def test_nothing_is_masked_less_than_before() -> None:
    checked = 0
    for size in (1, 2, 3):
        for combo in itertools.product(_CORPUS, repeat=size):
            args = list(combo)
            old = _old_mask_secret_args(args)
            new = cw.mask_secret_args(args)
            assert len(new) == len(args)
            for index, (item, before, after) in enumerate(zip(args, old, new, strict=True)):
                if before == item or _old_masks_for_count_flag(args, index):
                    continue
                checked += 1
                # What the old rule hid stays hidden: the same view, or the whole mask.
                assert after in (before, MASK), (args, old, new)
    assert checked > 1000  # the oracle really compared masked items


def test_the_oracle_sees_a_count_flag_masked_less() -> None:
    # Positive control: without the exemption, the oracle would report the count flags.
    args = ["--max-tokens", "4096"]
    assert _old_mask_secret_args(args) == ["--max-tokens", MASK]
    assert cw.mask_secret_args(args) == args


def test_the_key_scan_is_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each key match starts where the last one ended, so a long chain of keys costs one match
    # per key, and one long key with no separator costs one match.
    calls = 0
    real = cw._ARG_KEY_RE

    class Counting:
        def match(self, text: str, pos: int = 0) -> re.Match[str] | None:
            nonlocal calls
            calls += 1
            return real.match(text, pos)

    monkeypatch.setattr(cw, "_ARG_KEY_RE", Counting())
    chain = "a:" * 20_000
    cw.mask_secret_args([chain])
    assert calls == 20_001
    calls = 0
    cw.mask_secret_args(["a" * 200_000, "--x " * 20_000])
    assert calls <= 3


# --- the three editors ------------------------------------------------------------------------

#: Each listed TASK-568 shape as an args list, with the secret text it must hide.
_SHAPES = {
    "other-flag-header": (["--header", f"Authorization: Bearer {HELD}"], HELD),
    "other-flag-env": (["-e", f"API_KEY={HELD}"], HELD),
    "positional": (["serve", SHAPED], SHAPED),
    "dash-value": (["--token", f"-{HELD}"], HELD),
    "after-no-flag": (["--no-auth", HELD], HELD),
    "one-item": ([f"--token {HELD}"], HELD),
}


def _yaml_list(args: list) -> str:
    return "[" + ", ".join(json.dumps(a) for a in args) + "]"


def _place_mcp(tmp_path: Path, args: list) -> Path:
    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"srv": {"command": "/bin/foo", "args": args}}}))
    return path


def _skill_text(args: list, description: str = "d") -> str:
    return (
        f"---\ndescription: {description}\nmcpServers:\n  gh:\n    command: npx\n"
        f"    args: {_yaml_list(args)}\n---\nRun it.\n"
    )


def _place_skill(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "skills" / "s" / sk.SKILL_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _agent_text(args: list, description: str = "d") -> str:
    return (
        f"---\nname: my-agent\ndescription: {description}\nmcpServers:\n  - gh:\n"
        f"      command: npx\n      args: {_yaml_list(args)}\n---\nbody\n"
    )


def _place_agent(tmp_path: Path, text: str) -> tuple[Path, Path]:
    root = tmp_path / "agents"
    root.mkdir(exist_ok=True)
    path = root / "my-agent.md"
    path.write_bytes(text.encode("utf-8"))
    return root, path


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_mcp_tab_masks_each_shape_and_keeps_it_on_save(tmp_path: Path, shape: str) -> None:
    args, held = _SHAPES[shape]
    path = _place_mcp(tmp_path, args)
    view, _hash = mcp.read_project_servers(tmp_path)
    assert held not in json.dumps(view)
    assert view["srv"]["args"] == cw.mask_secret_args(args)
    mcp.write_project_server_entry(tmp_path, "srv", {**view["srv"], "timeout": 5}, op="edit")
    saved = json.loads(path.read_text())["mcpServers"]["srv"]
    assert saved["args"] == args and saved["timeout"] == 5


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_skills_editor_masks_each_shape_and_keeps_it_on_save(
    tmp_path: Path, shape: str
) -> None:
    args, held = _SHAPES[shape]
    path = _place_skill(tmp_path, _skill_text(args))
    content, file_hash, _exists, _note = sk.read_skill_file_for_edit(tmp_path, "s")
    assert held not in content and MASK in content
    edited = content.replace("description: d", "description: new")
    sk.write_skill(tmp_path, "s", {sk.SKILL_FILENAME: edited}, expected_hash=file_hash)
    assert path.read_bytes() == _skill_text(args, "new").encode()


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_subagents_editor_masks_each_shape_and_keeps_it_on_save(
    tmp_path: Path, shape: str
) -> None:
    args, held = _SHAPES[shape]
    root, path = _place_agent(tmp_path, _agent_text(args))
    doc = sub._read_agent(root, "my-agent", "project")
    assert held not in doc["content"] and held not in json.dumps(doc["frontmatter"])
    assert doc["frontmatter"]["mcpServers"][0]["gh"]["args"] == cw.mask_secret_args(args)
    edited = doc["content"].replace("description: d", "description: new")
    sub._write_agent(root, "my-agent", edited, doc["hash"])
    assert path.read_bytes() == _agent_text(args, "new").encode()


def test_a_token_count_shows_in_all_three_editors(tmp_path: Path) -> None:
    args = ["--max-tokens", "4096"]
    _place_mcp(tmp_path, args)
    assert mcp.read_project_servers(tmp_path)[0]["srv"]["args"] == args
    _place_skill(tmp_path, _skill_text(args))
    content = sk.read_skill_file_for_edit(tmp_path, "s")[0]
    assert f"args: {_yaml_list(args)}" in content
    root, _path = _place_agent(tmp_path, _agent_text(args))
    doc = sub._read_agent(root, "my-agent", "project")
    assert doc["frontmatter"]["mcpServers"][0]["gh"]["args"] == args
    assert f"args: {_yaml_list(args)}" in doc["content"]


def test_a_number_after_a_secret_flag_is_masked_in_skills_and_subagents(tmp_path: Path) -> None:
    # A frontmatter list loads `123456` as a number. The Skills editor reads its text, and the
    # Subagents editor reads the loaded value: both now mask it.
    # A save that leaves the mask in place writes the stored number back.
    held_number = "918273"
    stored = _skill_text(["--token", 1]).replace("1]", f"{held_number}]")
    skill_path = _place_skill(tmp_path, stored)
    content, file_hash, _exists, _note = sk.read_skill_file_for_edit(tmp_path, "s")
    assert held_number not in content
    edited = content.replace("description: d", "description: new")
    sk.write_skill(tmp_path, "s", {sk.SKILL_FILENAME: edited}, expected_hash=file_hash)
    assert skill_path.read_bytes() == stored.replace("description: d", "description: new").encode()
    root, path = _place_agent(tmp_path, _agent_text(["--token", int(held_number)]))
    doc = sub._read_agent(root, "my-agent", "project")
    assert held_number not in doc["content"] and held_number not in json.dumps(doc["frontmatter"])
    assert doc["frontmatter"]["mcpServers"][0]["gh"]["args"] == ["--token", MASK]
    # The Subagents save refuses any `args` item that is not a string, masked or not (as on
    # main before TASK-568), so the stored number stays and is never replaced by the mask.
    # The refusal names no stored text.
    edited = doc["content"].replace("description: d", "description: new")
    with pytest.raises(cw.InvalidCandidateError, match="once its masked values are kept"):
        sub._write_agent(root, "my-agent", edited, doc["hash"])
    assert path.read_bytes() == _agent_text(["--token", int(held_number)]).encode()


# --- TASK-572: a credential URL inside a subagent frontmatter value ---------------------------

_URL_VALUE = f"see https://u:{HELD}@h.example.com/x"


def _agent_with(field_lines: str, description: str = "d") -> str:
    return f"---\nname: my-agent\ndescription: {description}\n{field_lines}---\nbody\n"


@pytest.mark.parametrize(
    ("lines", "field", "shown"),
    [
        (f"model: {_URL_VALUE}\n", "model", MASK),
        (f"tools: [Read, '{_URL_VALUE}']\n", "tools", ["Read", MASK]),
        (f"metadata:\n  note: {_URL_VALUE}\n", "metadata", {"note": MASK}),
    ],
)
def test_a_subagent_masks_a_credential_url_inside_a_value(
    tmp_path: Path, lines: str, field: str, shown: Any
) -> None:
    stored = _agent_with(lines)
    root, path = _place_agent(tmp_path, stored)
    doc = sub._read_agent(root, "my-agent", "project")
    assert HELD not in doc["content"] and HELD not in json.dumps(doc["frontmatter"])
    assert doc["frontmatter"][field] == shown
    assert "description: d\n" in doc["content"]  # only the value that holds the URL is masked
    # A save that sends the mask back keeps the stored value.
    edited = doc["content"].replace("description: d", "description: new")
    sub._write_agent(root, "my-agent", edited, doc["hash"])
    assert path.read_bytes() == _agent_with(lines, "new").encode()


def test_a_subagent_masks_a_credential_url_in_a_binary_value(tmp_path: Path) -> None:
    # `!!binary` loads as bytes: its decoded text is read, as `redact_secrets` reads it.
    encoded = base64.b64encode(_URL_VALUE.encode()).decode()
    root, path = _place_agent(tmp_path, _agent_with(f"x-note: !!binary {encoded}\n"))
    doc = sub._read_agent(root, "my-agent", "project")
    assert doc["frontmatter"]["x-note"] == MASK
    assert encoded not in doc["content"] and HELD not in doc["content"]
    # A save that sends the mask back keeps the stored binary value as it is spelled.
    edited = doc["content"].replace("description: d", "description: new")
    sub._write_agent(root, "my-agent", edited, doc["hash"])
    assert path.read_bytes() == _agent_with(f"x-note: !!binary {encoded}\n", "new").encode()


@pytest.mark.parametrize(
    ("field", "value", "shown"),
    [
        ("hooks", _URL_VALUE, MASK),
        ("mcpServers", _URL_VALUE, MASK),
        # The Hooks tab masks only a mapping, so a `hooks` list is walked as well.
        ("hooks", f"[{json.dumps(_URL_VALUE)}]", [MASK]),
    ],
)
def test_a_tab_owned_field_of_another_shape_is_masked(
    tmp_path: Path, field: str, value: str, shown: Any
) -> None:
    # Only an `mcpServers` mapping or list and a `hooks` mapping keep their own tab's rules.
    root, _path = _place_agent(tmp_path, _agent_with(f"{field}: {value}\n"))
    doc = sub._read_agent(root, "my-agent", "project")
    assert doc["frontmatter"][field] == shown
    assert HELD not in doc["content"]


def test_the_subagent_list_masks_a_credential_url_inside_the_description(tmp_path: Path) -> None:
    root, _path = _place_agent(tmp_path, f"---\nname: my-agent\ndescription: {_URL_VALUE}\n---\n")
    (entry,) = sub._list_agents(root, "project")
    assert entry["description"] == MASK


def test_a_mask_moved_to_another_key_is_refused(tmp_path: Path) -> None:
    stored = _agent_with(f"model: {_URL_VALUE}\n")
    root, path = _place_agent(tmp_path, stored)
    doc = sub._read_agent(root, "my-agent", "project")
    moved = doc["content"].replace("model:", "effort:")
    with pytest.raises(cw.InvalidCandidateError) as caught:
        sub._write_agent(root, "my-agent", moved, doc["hash"])
    assert path.read_bytes() == stored.encode()
    assert HELD not in str(caught.value)


def test_a_url_with_no_credential_stays_visible(tmp_path: Path) -> None:
    root, _path = _place_agent(tmp_path, _agent_with("model: see https://h.example.com/x\n"))
    doc = sub._read_agent(root, "my-agent", "project")
    assert doc["frontmatter"]["model"] == "see https://h.example.com/x"


def test_an_aliased_value_is_masked_at_every_place(tmp_path: Path) -> None:
    # One shared node, reached under two keys: the view masks it at both.
    lines = f"x-note: &n [{json.dumps(_URL_VALUE)}]\nother: *n\n"
    root, _path = _place_agent(tmp_path, _agent_with(lines))
    doc = sub._read_agent(root, "my-agent", "project")
    assert HELD not in json.dumps(doc["frontmatter"]) and HELD not in doc["content"]
    assert doc["frontmatter"]["x-note"] == [MASK] and doc["frontmatter"]["other"] == [MASK]
