"""The config-write marketplaces routes (#1156).

List the merged marketplace pool, read which marketplaces a given scope declares, and
add/remove/update a marketplace (#771). ``add``/``remove`` always state their scope
explicitly (omitting ``--scope`` on ``remove`` would let the CLI reach into every
scope); ``update`` takes no ``--scope`` but is still routed through the same
scope/project/confirm plumbing for a stable cwd. Every route runs behind the same
fail-closed gate order as the rest of the tier: capability first (404, invisible
surface), then scope-enum, then confirm, then path containment before any I/O.

The read routes inject ``RunnerOrNoneDep`` and touch the runner only in the user
branch (via the fail-closed ``_base.plugin_cli_cwd`` / ``_base.user_settings_json``
helpers), so a project/local read still works with no runner wired. The action route
injects ``RunnerDep`` (fail-closed): it needs a non-None runner for the #958 P6 audit
watch list at every scope, mirroring the always-non-None closure ``runner`` it used
inside ``create_app`` (#1156).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ... import claude_cli, config_write, config_write_plugins
from ...config_write_hooks import mask_url
from ...dependencies import ConfigDep, RunnerDep, RunnerOrNoneDep
from . import _base

router = APIRouter()


@router.get("/api/config-write/marketplaces")
async def api_config_write_marketplaces_list(
    config: ConfigDep, runner: RunnerOrNoneDep, scope: str = "project", project: str = ""
) -> dict:
    """List the merged marketplace pool via the CLI."""
    # `claude plugin marketplace list --json` (#771) -- a single merged pool,
    # confirmed cwd-independent live, but still gated/routed through the
    # ordinary scope plumbing like every other route here.
    config_write.require_capability(config, scope)  # type: ignore[arg-type]
    if scope not in ("project", "user", "local"):
        raise HTTPException(status_code=422, detail="scope must be 'project', 'user', or 'local'")
    cwd = _base.plugin_cli_cwd(config, runner, scope, project)
    try:
        marketplaces = await asyncio.to_thread(
            config_write_plugins.cli_list_marketplaces, config.claude.binary, cwd
        )
    except config_write.ConfigWriteError as exc:
        raise _base.map_config_write_error(exc) from exc
    # Omit `project` for user scope (a meaningless "") to match the sibling routes.
    # `removeCommand` is built here so the browser holds no second copy of the name rule.
    result: dict[str, Any] = {
        "scope": scope,
        "marketplaces": config_write_plugins.with_remove_commands(marketplaces),
    }
    if scope != "user":
        result["project"] = project
    return result


@router.get("/api/config-write/marketplaces/offered")
async def api_config_write_marketplaces_offered(
    config: ConfigDep,
    runner: RunnerOrNoneDep,
    marketplace: str = "",
    scope: str = "project",
    project: str = "",
) -> dict:
    """List the plugins one marketplace offers, installed ones marked (TASK-516)."""
    # `claude plugin list --available --json`, read from the scope's cwd: the CLI leaves
    # out what is installed for that cwd. One marketplace per request, because the CLI's
    # answer also holds a built-in directory of thousands of plugins.
    config_write.require_capability(config, scope)  # type: ignore[arg-type]
    if scope not in ("project", "user", "local"):
        raise HTTPException(status_code=422, detail="scope must be 'project', 'user', or 'local'")
    try:
        config_write.validate_candidate(
            marketplace, config_write_plugins.validate_marketplace_name
        )
    except config_write.InvalidCandidateError as exc:
        raise _base.map_config_write_error(exc) from exc
    cwd = _base.plugin_cli_cwd(config, runner, scope, project)
    try:
        plugins = await asyncio.to_thread(
            config_write_plugins.cli_list_offered_plugins, config.claude.binary, cwd, marketplace
        )
    except config_write.ConfigWriteError as exc:
        raise _base.map_config_write_error(exc) from exc
    result: dict[str, Any] = {"scope": scope, "marketplace": marketplace, "plugins": plugins}
    if scope != "user":
        result["project"] = project
    return result


@router.get("/api/config-write/marketplaces/declared")
async def api_config_write_marketplaces_declared(
    config: ConfigDep, runner: RunnerOrNoneDep, scope: str = "project", project: str = ""
) -> dict:
    """Read which marketplaces this scope declares — what the merged list cannot tell you."""
    # Direct (non-spawning) read of the PER-SCOPE `extraKnownMarketplaces`
    # declaration -- needed to know where a remove/add would land. A corrupt/
    # non-object/non-UTF-8 settings file raises InvalidCandidateError; map it to a
    # clean 422 like every sibling read, never an unhandled 500.
    config_write.require_capability(config, scope)  # type: ignore[arg-type]
    if scope not in ("project", "user", "local"):
        raise HTTPException(status_code=422, detail="scope must be 'project', 'user', or 'local'")
    if scope == "user":
        try:
            declared = await asyncio.to_thread(
                config_write_plugins.read_user_marketplaces, _base.user_settings_json(runner)
            )
        except config_write.ConfigWriteError as exc:
            raise _base.map_config_write_error(exc) from exc
        return {"scope": "user", "marketplaces": declared}
    project_dir = _base.resolve_cw_project(config, project)
    read_fn = (
        config_write_plugins.read_project_local_marketplaces
        if scope == "local"
        else config_write_plugins.read_project_marketplaces
    )
    try:
        declared = await asyncio.to_thread(read_fn, project_dir)
    except config_write.ConfigWriteError as exc:
        raise _base.map_config_write_error(exc) from exc
    return {"scope": scope, "project": project, "marketplaces": declared}


@router.post("/api/config-write/marketplaces/action")
async def api_config_write_marketplaces_action(
    config: ConfigDep, runner: RunnerDep, body: dict
) -> dict:
    """Add, remove, or update a marketplace behind the scope/confirm plumbing.

    ``add``/``remove`` always state their scope explicitly; ``update`` takes none.
    """
    # Marketplace add/remove/update (#771). `add`/`remove` are scoped
    # (--scope always explicit, never omitted -- omitting it on `remove`
    # would let the CLI reach into every scope, see config_write_plugins'
    # module docstring); `update` takes no --scope but is still routed
    # through the same scope/project/confirm plumbing for a stable cwd.
    scope = body.get("scope", "project")
    config_write.require_capability(config, scope)
    if scope not in ("project", "user", "local"):
        raise HTTPException(status_code=422, detail="scope must be 'project', 'user', or 'local'")
    project = body.get("project") if scope != "user" else None
    config_write.require_confirm(scope, project, body.get("confirm"))  # type: ignore[arg-type]

    op = body.get("op")
    if op not in ("add", "remove", "update"):
        raise HTTPException(status_code=422, detail="op must be 'add', 'remove', or 'update'")

    name_raw = body.get("name")
    source_raw = body.get("source")
    name: str | None = None
    source: str | None = None
    if op == "add":
        if not isinstance(source_raw, str) or not source_raw:
            raise HTTPException(
                status_code=422, detail="body must include a non-empty 'source' string"
            )
        source = source_raw
        try:
            config_write.validate_candidate(
                source, config_write_plugins.validate_marketplace_source
            )
        except config_write.InvalidCandidateError as exc:
            raise _base.map_config_write_error(exc) from exc
    elif op == "remove":
        if not isinstance(name_raw, str) or not name_raw:
            raise HTTPException(
                status_code=422, detail="body must include a non-empty 'name' string"
            )
        name = name_raw
        try:
            config_write.validate_candidate(name, config_write_plugins.validate_marketplace_name)
        except config_write.InvalidCandidateError as exc:
            raise _base.map_config_write_error(exc) from exc
    elif name_raw is not None:
        if not isinstance(name_raw, str) or not name_raw:
            raise HTTPException(
                status_code=422, detail="'name' must be a non-empty string when present"
            )
        name = name_raw
        try:
            config_write.validate_candidate(name, config_write_plugins.validate_marketplace_name)
        except config_write.InvalidCandidateError as exc:
            raise _base.map_config_write_error(exc) from exc

    cwd = _base.plugin_cli_cwd(config, runner, scope, project or "")
    binary = config.claude.binary
    # TASK-605: every verb saves ~/.claude.json again when a CLI start-up migration is
    # pending, and writes a number Clauster refuses (1e400) as null. Checked before the
    # first spawn, the update's `marketplace list` read included.
    try:
        await asyncio.to_thread(config_write.require_claude_json_parseable, runner.claude_json)
    except config_write.ConfigWriteError as exc:
        raise _base.map_config_write_error(exc) from exc
    # TASK-517: an update reports whether each marketplace's plugin list changed, from a
    # read of its checkout before and after. A failed read BEFORE fails closed, nothing run.
    # TASK-532: only a github, git or url source keeps a copy that the update rewrites (a
    # directory or file source is read in place). `live` names every other source, and
    # their message compares nothing.
    before: dict[str, list[str] | None] = {}
    live: frozenset[str] = frozenset()
    if op == "update":
        try:
            before, live = await asyncio.to_thread(
                config_write_plugins.marketplace_plugin_names, binary, cwd, name
            )
        except config_write.ConfigWriteError as exc:
            raise _base.map_config_write_error(exc) from exc

    uninstalled: str | None = None

    def _work() -> None:
        """Run the requested marketplace verb through the CLI."""
        nonlocal uninstalled
        if op == "add":
            config_write_plugins.cli_marketplace_add(binary, cwd, source, scope)  # type: ignore[arg-type]
        elif op == "remove":
            uninstalled = config_write_plugins.cli_marketplace_remove(binary, cwd, name, scope)  # type: ignore[arg-type]
        else:
            config_write_plugins.cli_marketplace_update(binary, cwd, name)

    # Audit right after the mutation commits, BEFORE the gitignore housekeeping — a
    # failure of that step must not drop the committed change from the trail (#958 P6).
    # Records the changed files + the redacted `claude plugin marketplace` argv it ran.
    try:
        await _base.audit_config_write(
            config,
            work=_work,
            watch=_base.config_write_watch(runner, cwd),
            surface="marketplaces",
            scope=scope,  # type: ignore[arg-type]
            # A source url can carry a token in its query string (TASK-474).
            target=(name or mask_url(source or "")),
            action=op,  # type: ignore[arg-type]
            actor=_base.SESSION_USER,
        )
    except config_write.ConfigWriteError as exc:
        raise _base.map_config_write_error(exc) from exc
    if scope == "local" and op in ("add", "remove"):
        # Only add/remove actually touch the scope's settings file (`update`
        # merely refreshes a git checkout, writing no settings key) -- see the
        # plugins/action route's identical comment for why this is needed at
        # all: the CLI writes settings.local.json directly, bypassing
        # clauster's own gitignore-on-create writer path.
        await asyncio.to_thread(
            config_write.ensure_gitignored,
            cwd,
            ".claude/settings.local.json",
            ignore_backup_sibling=True,
        )
    result: dict[str, Any] = {"scope": scope, "op": op, "ok": True}
    if op == "update":
        # The refresh committed: a failed read AFTER it is reported, never a 400.
        after: dict[str, list[str] | None] | None
        try:
            after, live_after = await asyncio.to_thread(
                config_write_plugins.marketplace_plugin_names, binary, cwd, name
            )
            live |= live_after
        except (config_write.ConfigWriteError, claude_cli.ClaudeNotFound):
            after = None
        result["message"] = config_write_plugins.describe_marketplace_update(
            name, before, after, live=live
        )
    if op == "remove" and name is not None:
        # TASK-514: the CLI can exit 0 and keep the name in its merged list, or drop it and
        # uninstall plugins. The removal committed, so a failed read is reported in the
        # warning and is never an error response.
        listed: bool | None
        try:
            listed = await asyncio.to_thread(
                config_write_plugins.marketplace_is_listed, binary, cwd, name
            )
        except (config_write.ConfigWriteError, claude_cli.ClaudeNotFound):
            listed = None
        still_listed = config_write_plugins.describe_marketplace_remove(name, listed=listed)
        warnings = [w for w in (uninstalled, still_listed) if w is not None]
        if warnings:
            result["warnings"] = warnings
    if name is not None:
        result["name"] = name
    if source is not None:
        result["source"] = source
    if scope != "user":
        result["project"] = project
    return result
