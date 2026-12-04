"""Generic settings.json editor surface (#772) over the #347 Foundation seam.

Sibling of the permission-rules (#689) and hooks (#690) surfaces: it covers the
``settings.json`` keys **not** owned by a dedicated config-write surface --
chiefly ``env`` and ``model``, plus any other "documented misc" top-level key
Claude Code defines (see the settings docs cited below) -- through the same
fail-closed Foundation pipeline (gate -> confirm -> validate -> contain ->
stale-hash -> atomic write). It owns no gate, no writer, and no redaction
primitive of its own -- it *consumes* :mod:`clauster.config_write`.

**The carve (#772 scope, locked 2026-06-29; narrowed for TASK-449.2).** :data:`OWNED_KEYS`
-- ``permissions``, ``autoMode`` (added for TASK-449.1), ``hooks``, ``enabledPlugins``,
``skillOverrides`` (TASK-499) -- are excluded from this surface: each has a dedicated
config-write surface that writes it, and writing them here would race/duplicate that
surface's own validation. A key that another tab only reads (the settings-file MCP
approval lists) or that nothing reads (``disabledPlugins``) is not carved, so this tab
can show and remove it. A write candidate naming a carved key is rejected **whole**
(422), never silently stripped; the error names the tab that owns each key. Every *other*
top-level key -- ``env``, ``model``, and the wide (and still-growing) vocabulary
of "documented misc" keys Claude Code ships (``apiKeyHelper``,
``cleanupPeriodDays``, ``includeCoAuthoredBy``, ``statusLine``, ``outputStyle``,
``attribution``, ... see https://code.claude.com/docs/en/settings-reference) -- is handled
generically here. Unlike the permissions/hooks validators (a narrow, enumerated
shape because they are literally code Claude executes), this surface
deliberately does **not** maintain an exhaustive allowlist of recognized misc
keys: Claude Code's settings vocabulary grows every release, and clauster never
resolves, spawns, or interprets any of these values itself (only the spawned
``claude`` process ever reads them) -- an unenumerated key is simply passed
through as opaque JSON. The one exception is ``env``, which gets its own shape
check (must be a flat ``str -> str`` map) because it is also this surface's one
true secret-bearing shape (see the redaction decision below).

**Keys Claude Code reads only at some scopes (TASK-449.2).** The settings reference
gives each key a scope; some are read only from user settings, only from user and local
settings, only from managed settings, or only from ``~/.claude.json``. A write that names
such a key (:data:`SCOPE_LIMITED_KEYS`) at a scope where Claude Code ignores it is
refused whole (422, :func:`reject_scope_ignored`), with a message naming the scope that
works, and the merged view leaves it out of that scope's layer. A key that Claude Code
reads at every scope but with one value it reads only at some
(:data:`SCOPE_LIMITED_VALUES`) is refused, and left out, only when it holds that value.
This is a scope rule, not a key allowlist: every other key still passes through as
opaque JSON. A few other values that Claude Code ignores in project and local settings
(a ``mask`` entry of ``sandbox.credentials``, a ``spinnerTipsOverride`` tip that is not text,
``forceLoginMethod: "gateway"``, a ``ccpool_`` ``remote.defaultEnvironmentId``) and an MCP
approval list that is not a list of names save with a warning instead (TASK-491).

**Row types (TASK-271).** :data:`ROW_KEY_TYPES` gives each documented top-level key the
editor that the tab's Rows mode suggests for it (a toggle, a number, text with suggested
values, or Raw JSON for an object or a list), and the read payload carries it
(:func:`row_key_catalog`) so the browser keeps no copy. It is a suggestions-only hint
from the docs page (TASK-511) and refuses nothing.

**Redaction decision (#772, applying the #822 lesson) -- flagged for maintainer
review.** :func:`~clauster.config_write.redact_secrets` only masks a value whose
*key* -- or an **ancestor** key, since a credential-shaped key marks its whole
subtree -- looks credential-shaped (``token``/``secret``/``password``/
``api[-_]key``/``auth``/``credential``/``bearer``), or whose value looks like a
``${...}`` interpolation or a credential-bearing URL -- it does **not** detect a real
secret stored under a benign-looking key such as ``DEPLOY_KEY`` (no ``token``/
``secret``/... substring, and the regex requires an ``api`` prefix before
``key`` -- a bare ``key`` never matches). ``env`` is *exactly* where operators
keep such secrets, and the #822 incident is the concrete example of this exact
gap. This surface resolves the tension between "the operator must be able to
edit a non-secret env var" and "never assemble a live secret into an HTTP
response" as follows:

* **Every** ``env`` value is masked on read, unconditionally -- not just the
  key/value-shaped subset :func:`~clauster.config_write.redact_secrets` would
  catch. The read view shows ``{"MY_VAR": "********"}`` for every entry,
  secret-looking or not (see :func:`_redact_misc`). A hand-edited ``env`` of
  another shape (a string, a list) is masked whole, and resending that mask is
  refused, because ``env`` must be an object.
* Every credential helper (:data:`SECRET_HELPER_KEYS`: ``apiKeyHelper``,
  ``awsAuthRefresh``, ``awsCredentialExport``, ``gcpAuthRefresh``,
  ``otelHeadersHelper``, ``proxyAuthHelper``) is masked whole, unconditionally:
  the command can embed the credential it prints.
* Every *other* top-level key runs through the normal
  :func:`~clauster.config_write.redact_secrets` key/value heuristic (``model``
  is not secret-shaped and passes through in the clear; something coincidentally
  matching the heuristic is masked -- over-masking, the same deliberately-conservative
  direction the rest of the Foundation takes).
* **Write is unaffected** -- the operator can still send a real (unmasked) value
  for any ``env`` var or other key; only a value that comes back as the literal
  sentinel is treated as keep-stored
  (:func:`~clauster.config_write.merge_redacted`). This means the editor
  supports "add/replace this var" for every var, but reading an existing var's
  value back requires resending it verbatim (the sentinel) to keep it -- the
  operator cannot use this surface to *reveal* what is currently stored. That is
  the deliberate trade-off: full editability, zero read-side disclosure, for the
  one subtree that is a real secret store. A mask that no longer lines up with a stored
  value (a renamed ``env`` variable, a helper sent as a mask to a file without one) is
  refused whole (422) rather than dropped (:func:`_reject_orphan_sentinels`). A masked
  credential that Claude Code sends to ``env.ANTHROPIC_BASE_URL`` is refused (422) when
  that url changes in the same save (:func:`_reject_masks_beside_moved_base_url`).

This is a **default, not a claimed-final answer** -- the design doc (#772
scoping, 2026-06-29 §8) explicitly flagged the env-secret tension as needing a
maintainer steer; a masked-with-explicit-reveal or a write-only-for-
suspected-secrets model are both reasonable alternatives if the blanket mask
above is too coarse in practice.

**Scope-merge provenance (the novel part of #772).**
:func:`_compute_effective_settings` (module-private on purpose) computes, for
the union of (non-owned) top-level keys across the three scopes, the *effective*
value and *which scopes supplied it* -- following Claude Code's own precedence order
(https://code.claude.com/docs/en/settings, "Settings precedence", re-checked 2026-11-04):
**Managed > command line (``--settings``) > Local > Project > User**. Managed settings
and CLI-arg overrides are out of clauster's scope (clauster manages only
User/Project/Local), so among the three scopes clauster manages, the order is
**local > project > user**. The merge itself follows Claude Code 2.1.318's merge
customizer and the same docs page ("Lists merge instead of overriding"): objects such
as ``env`` merge key by key, lists from several scopes combine, and a scalar from a
higher scope replaces a lower one (:func:`_merge_setting` lists the exceptions). Until
TASK-449.2 this view took each top-level key whole from one scope, which no longer
matched either source.

Three read/write surfaces, one entry shape (mirroring Claude Code's own
``settings.json``):

* **project** scope -> ``<project>/.claude/settings.json``
* **local** scope -> ``<project>/.claude/settings.local.json`` (gitignored on
  create, #766)
* **user** scope -> ``~/.claude/settings.json``, gated additionally on
  ``allow_user_scope``

Only the non-owned top-level keys are ever written; ``permissions``/``autoMode``/
``hooks``/``enabledPlugins`` keep their values through the locked atomic replace.
"""

from __future__ import annotations

import bisect
import json
from pathlib import Path
from typing import Any

from . import config_write as cw
from . import config_write_mcp as cwm
from . import config_write_plugins as cwp
from .claude_json import locked_replace_json_file

#: Top-level ``settings.json`` keys owned by a DEDICATED config-write surface.
#: This surface refuses to read or touch them: they are excluded from the read
#: view (a caller wanting them must use their own surface) and a write
#: candidate that names any of them is rejected **whole** (422) rather than
#: silently accepted or silently stripped -- fail closed, mirroring the hooks
#: surface's plugin-owned-hook guard (:mod:`clauster.config_write_hooks`).
#:
#: Each key maps to the dashboard tab that owns it, so a refused Raw JSON write can say
#: where to edit the key instead of a bare "owned by a dedicated surface" (TASK-449.1).
#: ``autoMode`` (the auto mode classifier rules) is a top-level key that the
#: Permissions tab manages beside ``permissions``
#: (:mod:`clauster.config_write_permissions`).
#:
#: Only a key that another tab's editor WRITES is carved (TASK-449.2). ``disabledPlugins`` is not:
#: the Plugins tab never writes it, and Claude Code 2.1.318 does not read it (the name is
#: absent from its bundle). ``enabledMcpjsonServers``/``disabledMcpjsonServers`` are not
#: either: the MCP tab writes approvals to ``~/.claude.json`` and shows a settings-file
#: approval read-only, so the Settings tab is where a settings-file list is edited.
#: ``skillOverrides`` is carved since the Skills tab's visibility panel writes it
#: (TASK-249). Its one write path is then the Skills route, which runs the key checks of
#: ``config_write_skills.validate_skill_overrides`` (TASK-499).
OWNED_KEY_TABS: dict[str, str] = {
    "permissions": "Permissions",
    "autoMode": "Permissions",
    "hooks": "Hooks",
    "enabledPlugins": "Plugins",
    "skillOverrides": "Skills",
}

OWNED_KEYS = frozenset(OWNED_KEY_TABS)

#: Top-level keys whose whole value is a credential helper: a command that prints an API
#: key, cloud credentials or OpenTelemetry headers (settings reference, "Authentication
#: and providers"; ``proxyAuthHelper`` is CLI-parsed in 2.1.318 but undocumented). The
#: command text can itself carry the credential, so each value is masked whole on read,
#: whatever its key name matches (``otelHeadersHelper`` matches no credential-shaped
#: pattern), and a resent mask keeps the stored value.
SECRET_HELPER_KEYS = frozenset(
    {
        "apiKeyHelper",
        "awsAuthRefresh",
        "awsCredentialExport",
        "gcpAuthRefresh",
        "otelHeadersHelper",
        "proxyAuthHelper",
    }
)

#: Where Claude Code reads a scope-limited key: kind -> (the scopes clauster writes that
#: Claude Code reads the key from, the phrase for those sources, how to fix the write).
_READ_FROM: dict[str, tuple[frozenset[str], str, str]] = {
    "user": (
        frozenset({"user"}),
        "user settings",
        "switch to User scope, or edit ~/.claude/settings.json on the host",
    ),
    "user+local": (
        frozenset({"user", "local"}),
        "user and local settings",
        "switch to User or Local scope",
    ),
    "managed": (
        frozenset(),
        "managed settings",
        "your organization deploys managed settings, which clauster does not write; remove it",
    ),
    "global": (
        frozenset(),
        "~/.claude.json (global config)",
        "Claude Code's /config writes it there; remove it from this file",
    ),
}

#: Keys (dotted for a nested key) that Claude Code reads only from some settings files,
#: from the Scope column of https://code.claude.com/docs/en/settings-reference, plus three
#: undocumented keys whose own schema text in the 2.1.318 bundle names their scope. Each
#: entry was checked against the 2.1.318 bundle code on 2026-11-05 (TASK-490). A write that
#: names one at a scope where it is ignored is refused whole (422) with a message naming the
#: scope that works, as the Permissions tab does for ``autoMode`` (PR 1801). ``autoMode``
#: itself is carved above. A key that is read at every scope but has a value that is not
#: is listed in :data:`SCOPE_LIMITED_VALUES` instead. The values that Claude Code ignores
#: in project and local settings under a key it reads at every scope (a ``mask`` entry in
#: ``sandbox.credentials.envVars``, for example) are not refused: the save warns
#: (:func:`warn_values_not_read`, TASK-491).
SCOPE_LIMITED_KEYS: dict[str, str] = {
    **dict.fromkeys(
        (
            "appendPlugins",
            "askUserQuestionTimeout",
            "autoContinueAtUsageLimit",
            "axScreenReader",
            "desktopSessionCleanupPeriodDays",
            "dialogExpiry",
            "feedbackDrafts",
            "footerLinksRegexes",
            "forceLoginGatewayUrl",
            "modelPicker",
            "pluginConfigs",
            "prependPlugins",
            "processWrapper",
            # CLI-parsed, undocumented: its 2.1.318 schema text says a project, local or
            # --settings value is ignored.
            "remoteTools.allowUnattendedServing",
            "sandbox.allowAppleEvents",
            "sandbox.credentials.allowPlaintextInject",
            "sandbox.credentials.awsPairs",
            "sandbox.credentials.sigv4",
            "sandbox.filesystem.disabled",
            "sandbox.network.strictAllowlist",
            "sandbox.network.tlsTerminate",
            "sandbox.ripgrep",
            "skipAutoPermissionPrompt",
            "spellcheck",
            "sshConfigs",
            "sshHostCommands",
            "vimInsertModeRemaps",
            "worktree.location",
        ),
        "user",
    ),
    **dict.fromkeys(
        (
            "skipDangerousModePermissionPrompt",
            "syncClaudeAiPlugins",
            "syncClaudeAiSkills",
            "useAutoModeDuringPlan",
        ),
        "user+local",
    ),
    **dict.fromkeys(
        (
            "allowAllClaudeAiMcps",
            "allowClaudeInChromeWithManagedMcp",
            "allowManagedHooksOnly",
            "allowManagedMcpServersOnly",
            "allowManagedPermissionRulesOnly",
            "allowedChannelPlugins",
            # CLI-parsed, undocumented: the 2.1.318 schema text says "Alias for
            # strictKnownMarketplaces (managed settings only)".
            "allowedMarketplaces",
            "allowedProviders",
            # CLI-parsed, undocumented: "Only honored from managed settings".
            "attributionProjectPolicy",
            "availableModelsMatch",
            "blockedMarketplaces",
            "browserExternalPageTools",
            "channelsEnabled",
            "claudeMd",
            "deniedModels",
            "disableBrowserExternalNavigation",
            "disableCommandPluginSources",
            "disableDesktopLocalSessions",
            "disableMobileSimulatorTools",
            "disableSideloadFlags",
            "forceRemoteSettingsRefresh",
            "gatewayInternalNetworks",
            "managedMcpServers",
            "managedSourcesBehavior",
            "modelPricing",
            "parentSettingsBehavior",
            "pluginSuggestionMarketplaces",
            "pluginTrustMessage",
            "policyHelper",
            "requiredMaximumVersion",
            "requiredMinimumVersion",
            "sandbox.bwrapPath",
            "sandbox.filesystem.allowManagedReadPathsOnly",
            "sandbox.network.allowManagedDomainsOnly",
            "sandbox.socatPath",
            "sshHostAllowlist",
            "strictKnownMarketplaces",
            "strictPluginOnlyCustomization",
            "wslInheritsWindowsSettings",
        ),
        "managed",
    ),
    **dict.fromkeys(
        (
            "autoConnectIde",
            "autoInstallIdeExtension",
            "claudeInChromeDefaultEnabled",
            "copyFullResponse",
            "copyOnSelect",
            "defaultToAgentsView",
            "diffTool",
            "externalEditorContext",
            "leftArrowOpensAgents",
            "permissionExplainerEnabled",
            "prStatusFooterEnabled",
            "teammateDefaultModel",
        ),
        "global",
    ),
}

#: Keys (dotted for a nested key) that Claude Code reads at every scope, but whose given
#: value it reads only from some settings files: path -> (that value, kind as above). The
#: docs give both keys user scope, but Claude Code 2.1.318 also honors ``false`` from project
#: and local settings: its Bash edit-diff gate returns off when the merged settings hold
#: ``bashEditDiffEnabled: false``, and its sandbox config takes a merged
#: ``allowNestedUserNamespaces: false``. It reads ``true`` from user, ``--settings`` and
#: managed settings only (TASK-490). So only that value is refused at the other scopes,
#: and left out of their layer in the merged view.
SCOPE_LIMITED_VALUES: dict[str, tuple[Any, str]] = {
    "bashEditDiffEnabled": (True, "user"),
    "sandbox.allowNestedUserNamespaces": (True, "user"),
}

#: Top-level keys that only Claude Desktop reads, mapped to where it reads them (the docs'
#: Scope column). The 2.1.318 CLI has no read site for any of them (TASK-490). Each keeps the
#: docs' scope in :data:`SCOPE_LIMITED_KEYS`, so ``sshConfigs`` saves at User scope only and
#: the others are refused at every scope clauster writes. A refusal says that only Desktop
#: reads the key, the read view names the ones a file holds (:func:`desktop_only_keys`), and
#: the merged view, which shows what the CLI applies, leaves them out at every scope.
DESKTOP_ONLY_KEYS: dict[str, str] = {
    "browserExternalPageTools": "managed settings",
    "disableBrowserExternalNavigation": "managed settings",
    "disableDesktopLocalSessions": "managed settings",
    "disableMobileSimulatorTools": "managed settings",
    "sshConfigs": "user or managed settings",
    "sshHostAllowlist": "managed settings",
}

#: The value type of each documented top-level key that a User, Project or Local settings
#: file can set, from the Type line of each key in
#: https://code.claude.com/docs/en/settings-reference (read 2026-11-05, TASK-271). A tuple
#: is a string key and lists the values that page names for it.
#:
#: SUGGESTIONS ONLY (TASK-511). The table is copied by hand from the docs page, nobody
#: checks it against the CLI, and it lags whenever Claude Code adds a key or a value.
#: Nothing here refuses a write: a key missing here is a text row and passes through as
#: opaque JSON, a loaded value is shown by its own JSON type, and a string outside a tuple
#: saves as typed (the tab shows a warning on its row). The Settings tab's Rows mode uses
#: the table to preselect the editor type when the operator adds a key (the operator can
#: change it), to send an ``object`` or ``list`` key to Raw JSON, and to offer a tuple's
#: values as suggestions. Do not add a CLI audit for these values. The refusals that the
#: CLI was checked against live in :data:`SCOPE_LIMITED_KEYS`,
#: :data:`SCOPE_LIMITED_VALUES` and :data:`DESKTOP_ONLY_KEYS`. A key that only managed
#: settings or ``~/.claude.json`` hold, a Desktop-only key and a carved key
#: (:data:`OWNED_KEY_TABS`) are left out, as is ``env``, which has its own table.
#: ``tests/settings_row_key_types_snapshot.json`` pins every entry (TASK-501): change the
#: snapshot with the table.
ROW_KEY_TYPES: dict[str, str | tuple[str, ...]] = {
    # Model and output
    "advisorModel": "string",
    "alwaysThinkingEnabled": "boolean",
    "effortLevel": ("low", "medium", "high", "xhigh"),
    "enforceAvailableModels": "boolean",
    "fastMode": "boolean",
    "fastModePerSessionOptIn": "boolean",
    "language": "string",
    "maxEffortLevel": ("low", "medium", "high", "xhigh", "max"),
    "model": "string",
    "outputStyle": "string",
    "promptCacheTtl": ("5m", "1h"),
    "showThinkingSummaries": "boolean",
    "subagentPromptCacheTtl": ("5m", "1h"),
    "switchModelsOnFlag": "boolean",
    "ultracode": "boolean",
    # Permissions and auto mode
    "disableAutoMode": ("disable",),
    "skipAutoPermissionPrompt": "boolean",
    "skipDangerousModePermissionPrompt": "boolean",
    "useAutoModeDuringPlan": "boolean",
    # Context, memory and files
    "autoCompactEnabled": "boolean",
    "autoCompactWindow": "number",
    "autoMemoryDirectory": "string",
    "autoMemoryEnabled": "boolean",
    "bashOutputMaxChars": "number",
    "fileCheckpointingEnabled": "boolean",
    "idleCompaction": "boolean",
    "plansDirectory": "string",
    "skillListingBudgetFraction": "number",
    "skillListingMaxDescChars": "number",
    # Interface and terminal
    "askUserQuestionTimeout": ("60s", "5m", "10m", "never"),
    "autoContinueAtUsageLimit": "boolean",
    "autoScrollEnabled": "boolean",
    "axScreenReader": "boolean",
    "bashEditDiffEnabled": "boolean",
    "defaultShell": ("bash", "powershell"),
    "dialogExpiry": ("60s", "5m", "10m", "never"),
    "editorMode": ("normal", "vim"),
    "emojiCompletionEnabled": "boolean",
    "keybindingFlavor": ("classic", "readline"),
    "maxProseWidth": "number",
    "prefersReducedMotion": "boolean",
    "promptSuggestionEnabled": "boolean",
    "respectGitignore": "boolean",
    "respondToBashCommands": "boolean",
    "showClearContextOnPlanAccept": "boolean",
    "showTurnDuration": "boolean",
    "spinnerTipsEnabled": "boolean",
    "syntaxHighlightingDisabled": "boolean",
    "terminalProgressBarEnabled": "boolean",
    "terminalTitleFromRename": "boolean",
    "theme": (
        "auto",
        "dark",
        "light",
        "dark-daltonized",
        "light-daltonized",
        "dark-ansi",
        "light-ansi",
    ),
    "timeFormat": ("auto", "12-hour", "24-hour", "24-hour-utc"),
    "timeZone": "string",
    "tui": ("default", "fullscreen"),
    "verbose": "boolean",
    "viewMode": ("default", "verbose", "focus"),
    "voiceEnabled": "boolean",
    "wheelScrollAccelerationEnabled": "boolean",
    # Git
    "includeCoAuthoredBy": "boolean",
    "includeGitInstructions": "boolean",
    "prUrlTemplate": "string",
    # Hooks, workflows and skills
    "disableAllHooks": "boolean",
    "disableBundledSkills": "boolean",
    "disableSkillShellExecution": "boolean",
    "disableWorkflows": "boolean",
    "enableWorkflows": "boolean",
    "syncClaudeAiPlugins": "boolean",
    "syncClaudeAiSkills": "boolean",
    "workflowKeywordTriggerEnabled": "boolean",
    "workflowSizeGuideline": ("unrestricted", "small", "medium", "large"),
    # MCP
    "disableClaudeAiConnectors": "boolean",
    "enableAllProjectMcpServers": "boolean",
    # Agents and teams
    "agent": "string",
    "crossSessionInbound": ("accept", "hold", "refuse"),
    "disableAgentView": "boolean",
    "isolatePeerMachines": "boolean",
    "processWrapper": "string",
    "teammateMode": ("in-process", "auto", "tmux", "iterm2"),
    # Remote control and notifications
    "agentPushNotifEnabled": "boolean",
    "awaySummaryEnabled": "boolean",
    "disableArtifact": "boolean",
    "disableDeepLinkRegistration": ("disable",),
    "disableRemoteControl": "boolean",
    "enableArtifact": "boolean",
    "inputNeededNotifEnabled": "boolean",
    "preferredNotifChannel": (
        "auto",
        "terminal_bell",
        "iterm2",
        "iterm2_with_bell",
        "kitty",
        "ghostty",
        "notifications_disabled",
    ),
    "remoteControlAtStartup": "boolean",
    # Authentication and providers (each helper is masked on read, see SECRET_HELPER_KEYS)
    "apiKeyHelper": "string",
    "awsAuthRefresh": "string",
    "awsCredentialExport": "string",
    "forceLoginGatewayUrl": "string",
    "forceLoginMethod": ("claudeai", "console", "gateway"),
    "forceLoginOrgUUID": "string",
    "gcpAuthRefresh": "string",
    "otelHeadersHelper": "string",
    # Updates, cleanup and network
    "autoUpdatesChannel": ("latest", "stable"),
    "cleanupPeriodDays": "number",
    "desktopSessionCleanupPeriodDays": "number",
    "feedbackDrafts": ("notify", "quiet", "off"),
    "feedbackSurveyRate": "number",
    "minimumVersion": "string",
    "skipWebFetchPreflight": "boolean",
    # Objects and lists: a read-only row, edited in Raw JSON
    "allowedHttpHookUrls": "list",
    "allowedMcpServers": "list",
    "appendPlugins": "list",
    "attribution": "object",
    "availableModels": "list",
    "claudeMdExcludes": "list",
    "companyAnnouncements": "list",
    "deniedMcpServers": "list",
    "disabledMcpjsonServers": "list",
    "enabledMcpjsonServers": "list",
    "extraKnownMarketplaces": "object",
    "fallbackModel": "list",
    "fileSuggestion": "object",
    "footerLinksRegexes": "list",
    "httpHookAllowedEnvVars": "list",
    "modelOverrides": "object",
    "modelPicker": "object",
    "modelSettings": "object",
    "pluginConfigs": "object",
    "prependPlugins": "list",
    "sandbox": "object",
    "spellcheck": "object",
    "spinnerTipsOverride": "object",
    "spinnerVerbs": "object",
    "sshHostCommands": "list",
    "statusLine": "object",
    "subagentStatusLine": "object",
    "vimInsertModeRemaps": "object",
    "voice": "object",
    "worktree": "object",
}

#: The documented open forms of a string key whose other values :data:`ROW_KEY_TYPES`
#: lists, as a JavaScript-compatible regular expression, from the same docs page and read
#: date: ``theme`` also takes ``custom:<slug>`` (the pattern accepts any text after
#: ``custom:``, since the docs do not define a slug), and ``timeFormat`` takes any pattern
#: that holds a ``%``. A value that matches is a known value, so the tab shows no warning
#: for it. Keep each pattern to the syntax that Python and the browser read alike (the
#: tests check it): no backslash and no ``(?`` group. Like the table, it is a suggestion
#: hint and refuses nothing.
ROW_VALUE_PATTERNS: dict[str, str] = {
    "theme": "^custom:.",
    "timeFormat": "%",
}


def row_key_catalog(scope: cw.Scope) -> dict[str, dict[str, Any]]:
    """Return the Rows-mode type of each :data:`ROW_KEY_TYPES` key, for the read payload.

    Each entry is ``{"type": "boolean" | "number" | "string" | "object" | "list"}``, plus
    ``"here"``: whether Claude Code reads the key at ``scope`` (:data:`SCOPE_LIMITED_KEYS`).
    A string key with documented values also carries ``"values"`` (the suggestions) and,
    for an open form, ``"pattern"`` (:data:`ROW_VALUE_PATTERNS`). The tab offers only the
    ``here`` keys of one value (not an object or a list) when the operator adds a row. It
    never refuses a key or a value itself: a save that names a key Claude Code ignores at
    ``scope`` gets the refusal of :func:`reject_scope_ignored`, and a value outside the
    suggestions saves as typed.
    """
    catalog: dict[str, dict[str, Any]] = {}
    for key, kind in ROW_KEY_TYPES.items():
        entry: dict[str, Any] = (
            {"type": "string", "values": list(kind)} if isinstance(kind, tuple) else {"type": kind}
        )
        if key in ROW_VALUE_PATTERNS:
            entry["pattern"] = ROW_VALUE_PATTERNS[key]
        limited = SCOPE_LIMITED_KEYS.get(key)
        entry["here"] = limited is None or scope in _READ_FROM[limited][0]
        catalog[key] = entry
    return catalog


#: The file each scope writes, for a refusal message.
_SCOPE_LABEL: dict[str, str] = {
    "user": "user settings (~/.claude/settings.json)",
    "project": "project settings (.claude/settings.json)",
    "local": "local settings (.claude/settings.local.json)",
}

#: The one key this surface treats as an unconditional secret container: every
#: value under it is masked on read regardless of the key/value heuristic (see
#: the module docstring's redaction decision).
ENV_KEY = "env"

#: Scope precedence among the three scopes clauster manages, highest first
#: (local overrides project overrides user) -- see module docstring.
_SCOPE_PRECEDENCE: tuple[cw.Scope, ...] = ("local", "project", "user")


class SettingsCarveError(cw.InvalidCandidateError):
    """A candidate named a key owned by a dedicated config-write surface."""


def _validate_env(value: Any) -> None:
    """Reject ``value`` unless it is a flat ``str -> str`` mapping.

    The only shape check this surface performs beyond "not an owned key" --
    ``env`` is the one key this surface treats specially (see module
    docstring), so its shape is worth enforcing even though nothing here ever
    resolves or executes a variable's value.
    """
    if not isinstance(value, dict):
        raise cw.InvalidCandidateError(f"{ENV_KEY!r} must be an object")
    for key, val in value.items():
        if not isinstance(key, str) or not key:
            raise cw.InvalidCandidateError(f"{ENV_KEY!r} keys must be non-empty strings")
        if not isinstance(val, str):
            raise cw.InvalidCandidateError(f"{ENV_KEY!r} value for {key!r} must be a string")


def validate_misc_settings(candidate: Any) -> None:
    """Structural validator for the generic settings surface (the Foundation hook).

    ``candidate`` is a dict of top-level ``settings.json`` keys, excluding
    every :data:`OWNED_KEYS` member -- a candidate naming one is rejected whole
    (those keys are managed by their own dedicated surface, never here).
    ``env``, when present, must be a flat ``str -> str`` map. Every other key
    is accepted as opaque, never-interpreted JSON -- see the module docstring
    for why this surface does not maintain an exhaustive misc-key allowlist. A candidate
    that nests past :data:`~clauster.config_write.MAX_NESTING_DEPTH` is refused before any
    walk over it (TASK-502).
    """
    if not isinstance(candidate, dict):
        raise cw.InvalidCandidateError("settings must be an object")
    if cw.exceeds_nesting_depth(candidate):
        raise cw.InvalidCandidateError(
            f"settings is nested too deeply: its objects and lists go more than "
            f"{cw.MAX_NESTING_DEPTH} levels deep. Flatten them"
        )
    owned = OWNED_KEYS & set(candidate)
    if owned:
        where = "; ".join(f"{key} on the {OWNED_KEY_TABS[key]} tab" for key in sorted(owned))
        raise SettingsCarveError(
            f"settings has keys owned by a dedicated surface: {sorted(owned)}. "
            f"Remove them here and edit {where}"
        )
    if ENV_KEY in candidate:
        _validate_env(candidate[ENV_KEY])


def _has_path(data: Any, dotted: str) -> bool:
    """Whether ``data`` holds the dotted key path ``dotted`` (each step a dict key)."""
    for part in dotted.split("."):
        if not isinstance(data, dict) or part not in data:
            return False
        data = data[part]
    return True


def _holds_value(data: Any, dotted: str, value: Any) -> bool:
    """Whether ``data`` holds exactly ``value`` (same JSON type) at the dotted path."""
    for part in dotted.split("."):
        if not isinstance(data, dict) or part not in data:
            return False
        data = data[part]
    return type(data) is type(value) and data == value


def _ignored_paths(data: dict[str, Any], scope: cw.Scope) -> list[str]:
    """Return the scope-limited paths in ``data`` that Claude Code ignores at ``scope``.

    A path from :data:`SCOPE_LIMITED_KEYS` counts whatever its value; a path from
    :data:`SCOPE_LIMITED_VALUES` counts only when it holds that value.
    """
    keys = [
        path
        for path, kind in SCOPE_LIMITED_KEYS.items()
        if scope not in _READ_FROM[kind][0] and _has_path(data, path)
    ]
    values = [
        path
        for path, (value, kind) in SCOPE_LIMITED_VALUES.items()
        if scope not in _READ_FROM[kind][0] and _holds_value(data, path, value)
    ]
    return sorted(keys + values)


def desktop_only_keys(view: dict[str, Any]) -> list[str]:
    """Return the :data:`DESKTOP_ONLY_KEYS` that the settings ``view`` holds, sorted."""
    return sorted(DESKTOP_ONLY_KEYS.keys() & view.keys())


def _scope_refusal(path: str, scope: cw.Scope) -> str:
    """Return the refusal sentence for a ``path`` that is ignored at ``scope``."""
    where_label = _SCOPE_LABEL[scope]
    if path in DESKTOP_ONLY_KEYS:
        fix = _READ_FROM[SCOPE_LIMITED_KEYS[path]][2]
        return (
            f"Only Claude Desktop reads {path}, from {DESKTOP_ONLY_KEYS[path]}, and the "
            f"Claude Code CLI ignores it. It has no effect in {where_label}; {fix}."
        )
    if path in SCOPE_LIMITED_KEYS:
        _, where, fix = _READ_FROM[SCOPE_LIMITED_KEYS[path]]
        label = path
    else:
        value, kind = SCOPE_LIMITED_VALUES[path]
        _, where, fix = _READ_FROM[kind]
        label = f"{path}: {json.dumps(value)}"
        # Every value-level entry is a true whose false Claude Code reads at every scope.
        fix = f"set it to false or remove it, or {fix}"
    return f"Claude Code reads {label} only from {where} and ignores it in {where_label}; {fix}."


def reject_scope_ignored(candidate: dict[str, Any], scope: cw.Scope) -> None:
    """Refuse (422) a write naming a key (or value) Claude Code does not read at ``scope``.

    Saving such a key would show a setting that never takes effect, so the write fails
    closed, whole, with a message that names where Claude Code does read the key. A file
    that already holds one must have it removed, moved, or (for a value-level entry) set
    to false before this tab saves it again.
    """
    paths = _ignored_paths(candidate, scope)
    if paths:
        raise cw.InvalidCandidateError(" ".join(_scope_refusal(path, scope) for path in paths))


_SPINNER_TIPS_KEY = "spinnerTipsOverride"

#: The ``spinnerTipsOverride`` fields that Claude Code reads only from user or managed
#: settings: from a project or local file it reads plain string tips only.
_SPINNER_USER_ONLY_FIELDS = ("excludeDefault", "label", "tipsFile")

#: The most list entries one save warning names; the rest are counted. A file from a
#: cloned repository can hold any number of entries, and the warnings go back in the
#: save response, so each kind of entry gets one message of bounded length.
_WARNING_PATHS_MAX = 5


def _entries_named(one: str, many: str, path: str, indexes: list[int]) -> str:
    """Return the phrase that names the entries of the list at ``path`` with ``indexes``."""
    if len(indexes) == 1:
        return f"{one} {path}.{indexes[0]}"
    named = ", ".join(f"{path}.{i}" for i in indexes[:_WARNING_PATHS_MAX])
    rest = len(indexes) - _WARNING_PATHS_MAX
    return f"{many} {named}" + (f" and {rest} more" if rest > 0 else "")


def _values_ignored_here(misc: dict[str, Any], scope: cw.Scope) -> list[str]:
    """Return what in ``misc`` Claude Code ignores at ``scope`` because of its VALUE (TASK-491).

    The settings reference gives each of these keys "Any file" scope, but its Scope line
    says that Claude Code ignores some values in project and local settings and reads
    them only from user or managed settings (read 2026-12-03): a ``mask`` entry of
    ``sandbox.credentials.envVars`` or ``sandbox.credentials.files``, a tip that is not
    text (a tip object) and the ``tipsFile``, ``label`` and ``excludeDefault`` fields of
    ``spinnerTipsOverride``, ``forceLoginMethod: "gateway"``, and a self-hosted
    ``remote.defaultEnvironmentId`` (``ccpool_...``). Unlike :data:`SCOPE_LIMITED_VALUES`
    these are not refused: the save warns (TASK-511), and the merged view still shows
    them. Each item names paths, at most :data:`_WARNING_PATHS_MAX` entries of one list,
    and never quotes a stored value. An empty list at User scope.
    """
    if scope == "user":
        return []
    found: list[str] = []
    sandbox = misc.get("sandbox")
    credentials = sandbox.get("credentials") if isinstance(sandbox, dict) else None
    if isinstance(credentials, dict):
        for kind in ("envVars", "files"):
            entries = credentials.get(kind)
            masks = [
                i
                for i, entry in enumerate(entries if isinstance(entries, list) else [])
                if isinstance(entry, dict) and entry.get("mode") == "mask"
            ]
            if masks:
                found.append(
                    _entries_named(
                        'the "mask" entry at',
                        'the "mask" entries at',
                        f"sandbox.credentials.{kind}",
                        masks,
                    )
                )
    tips = misc.get(_SPINNER_TIPS_KEY)
    if isinstance(tips, dict):
        listed = tips.get("tips")
        not_text = [
            i
            for i, tip in enumerate(listed if isinstance(listed, list) else [])
            if not isinstance(tip, str)
        ]
        if not_text:
            found.append(
                _entries_named(
                    "the tip that is not text at",
                    "the tips that are not text at",
                    f"{_SPINNER_TIPS_KEY}.tips",
                    not_text,
                )
            )
        found.extend(
            f"{_SPINNER_TIPS_KEY}.{field}" for field in _SPINNER_USER_ONLY_FIELDS if field in tips
        )
    if _holds_value(misc, "forceLoginMethod", "gateway"):
        found.append('forceLoginMethod: "gateway"')
    remote = misc.get("remote")
    env_id = remote.get("defaultEnvironmentId") if isinstance(remote, dict) else None
    if isinstance(env_id, str) and env_id.startswith("ccpool_"):
        found.append("the self-hosted (ccpool_) remote.defaultEnvironmentId")
    return found


def _mcp_approval_shape_problems(misc: dict[str, Any]) -> list[str]:
    """Return each settings-file MCP approval list in ``misc`` that is not a list of names.

    Claude Code reads ``enabledMcpjsonServers`` and ``disabledMcpjsonServers`` as lists
    of the server names in ``.mcp.json``, and the MCP tab reads only the text entries of
    such a list. A list with another shape is not refused (TASK-511): the save warns.
    """
    return [
        key
        for key in (cwm.ENABLED_KEY, cwm.DISABLED_KEY)
        if key in misc
        and not (isinstance(misc[key], list) and all(isinstance(n, str) and n for n in misc[key]))
    ]


def warn_values_not_read(misc: dict[str, Any], scope: cw.Scope) -> None:
    """Record a save warning for each value Claude Code does not read at ``scope`` (TASK-491).

    Covers :func:`_values_ignored_here` and :func:`_mcp_approval_shape_problems`. Nothing
    is refused: the save keeps the value, and the save response carries the warning
    (:func:`~clauster.config_write.record_value_warnings`). ``misc`` is the merged
    partition the save writes, so a masked value that the save keeps is checked as stored.
    A message names a path only, never a stored value.
    """
    where = _SCOPE_LABEL[scope]
    cw.record_value_warnings(
        [
            f"Claude Code ignores {what} in {where}, and reads such values only from "
            "user or managed settings. The save went through."
            for what in _values_ignored_here(misc, scope)
        ]
        + [
            f"{key} is not a list of server names. Claude Code expects the names of "
            ".mcp.json servers, each one as non-empty text. The save went through."
            for key in _mcp_approval_shape_problems(misc)
        ]
    )


def _without_paths(data: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """Return a copy of ``data`` without each dotted path (copying only the dicts on a path).

    Each parent object left empty by the removal is dropped too, so the merged view never
    names a scope for a key whose every part that scope sets is ignored there.
    """
    out = dict(data)
    for dotted in paths:
        *parents, leaf = dotted.split(".")
        chain = [out]
        for part in parents:
            chain[-1][part] = dict(chain[-1][part])
            chain.append(chain[-1][part])
        del chain[-1][leaf]
        for depth in range(len(parents), 0, -1):
            if chain[depth]:
                break
            del chain[depth - 1][parents[depth - 1]]
    return out


def _misc_view(data: dict[str, Any]) -> dict[str, Any]:
    """Return the subset of ``data`` this surface manages (non-owned keys)."""
    return {k: v for k, v in data.items() if k not in OWNED_KEYS}


def _redact_misc(misc: dict[str, Any]) -> dict[str, Any]:
    """Return a redacted display copy of ``misc`` (the read-side masking rule).

    Runs the normal structural :func:`~clauster.config_write.redact_secrets`
    heuristic over every key, then unconditionally masks every ``env`` value on
    top (an ``env`` that is not an object is masked whole) -- the #822-lesson
    override described in the module docstring -- masks each
    :data:`SECRET_HELPER_KEYS` value whole, and
    redacts ``extraKnownMarketplaces`` (and its ``additionalMarketplaces`` alias)
    with :func:`clauster.config_write_plugins.redact_named_map`.
    """
    redacted = cw.redact_secrets(misc)
    env = misc.get(ENV_KEY)
    if isinstance(env, dict):
        redacted[ENV_KEY] = dict.fromkeys(env, cw.REDACTION_SENTINEL)
    elif env is not None:
        # A hand-edited env of another shape (a string, a list) can still hold a secret,
        # so it is masked whole. A save cannot resend it: the mask fails _validate_env.
        redacted[ENV_KEY] = cw.REDACTION_SENTINEL
    # A credential helper's command can hold the credential itself, so it is masked whole,
    # whatever its value's shape. A resent sentinel keeps the stored value.
    for key in SECRET_HELPER_KEYS & misc.keys():
        redacted[key] = cw.REDACTION_SENTINEL
    # A marketplace declaration's `headers`/`headersHelper` hold credentials under plain
    # names (`Cookie`), so it gets the Plugins surface's masking, not only the key-name
    # heuristic. A resent sentinel keeps the stored value through `merge_redacted`.
    for key in (cwp.EXTRA_MARKETPLACES_KEY, cwp.EXTRA_MARKETPLACES_ALIAS_KEY):
        declared = misc.get(key)
        if isinstance(declared, dict):
            redacted[key] = cwp.redact_named_map(declared)
        elif declared is not None:
            # Malformed (not the documented map), but it can still carry credentials.
            redacted[key] = cwp.redact_plugin_display(declared)
    return redacted


_MISSING = object()


def _has_sentinel(value: Any) -> bool:
    """Whether ``value`` holds a :data:`~clauster.config_write.REDACTION_SENTINEL` at any depth."""
    if isinstance(value, dict):
        return any(_has_sentinel(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_sentinel(v) for v in value)
    return value == cw.REDACTION_SENTINEL


def _unchanged_but_masks(incoming: Any, stored: Any) -> bool:
    """Whether ``incoming`` equals ``stored`` everywhere except where it holds a sentinel."""
    if incoming == cw.REDACTION_SENTINEL:
        return True
    if isinstance(incoming, dict):
        return (
            isinstance(stored, dict)
            and incoming.keys() == stored.keys()
            and all(_unchanged_but_masks(v, stored[k]) for k, v in incoming.items())
        )
    if isinstance(incoming, list):
        return (
            isinstance(stored, list)
            and len(incoming) == len(stored)
            and all(_unchanged_but_masks(v, s) for v, s in zip(incoming, stored, strict=True))
        )
    return bool(incoming == stored)


def _orphan_sentinel_path(incoming: Any, stored: Any, path: str) -> str | None:
    """Return the path of the first sentinel in ``incoming`` that cannot be matched safely.

    :func:`~clauster.config_write.merge_redacted` silently DROPS a sentinel with no
    stored value behind it, and restores a list by POSITION. So renaming a masked
    marketplace entry or header on the Settings tab would save it with its credential
    gone, and deleting or reordering an element of a list (a ``settings`` source's
    ``plugins``) would move one entry's credential into another and report success.
    A dict is matched by key. A list that holds a sentinel must keep its length, and
    each element that holds one must come back unchanged apart from its sentinels.
    ``stored`` is the view that :func:`_align_masked_lists` built, so a list whose masked
    elements each bound to one stored element already has ``incoming``'s order and length
    here (TASK-473); this position rule then refuses only what that binding could not do.

    The walk stops at the first list on each path: below it, an element with no sentinel
    has nothing to match, and one that came back unchanged has every sentinel where the
    stored value has a value. So each node is walked a fixed number of times, never once
    per list above it (TASK-502).
    """
    if isinstance(incoming, list):
        if not _has_sentinel(incoming):
            return None
        if not isinstance(stored, list) or len(stored) != len(incoming):
            return path
        for i, v in enumerate(incoming):
            if _has_sentinel(v) and not _unchanged_but_masks(v, stored[i]):
                return f"{path}.{i}"
        return None
    if not isinstance(incoming, dict):
        return None
    for k, v in incoming.items():
        here = stored.get(k, _MISSING) if isinstance(stored, dict) else _MISSING
        where = f"{path}.{k}"
        if v == cw.REDACTION_SENTINEL and here is _MISSING:
            return where
        found = _orphan_sentinel_path(v, None if here is _MISSING else here, where)
        if found:
            return found
    return None


def _sentinel_holders(*values: Any) -> set[int]:
    """Return the ids of the dicts and lists under ``values`` that hold a sentinel.

    One iterative pass, each container read twice (down, then up), so a check that asks
    of every list on a path whether it holds a sentinel does not walk it again each time.
    """
    holders: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False) for value in values]
    while stack:
        node, done = stack.pop()
        if isinstance(node, dict):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if not done:
            stack.append((node, True))
            stack.extend((child, False) for child in children)
        elif any(c == cw.REDACTION_SENTINEL or id(c) in holders for c in children):
            holders.add(id(node))
    return holders


def _holds_mask(value: Any) -> bool:
    """Whether a string under ``value``, at any depth, holds the sentinel, whole or in part.

    "In part" is a url that the read view masked in place (``?token=********``).
    """
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str) and cw.REDACTION_SENTINEL in node:
            return True
    return False


def _canonical(value: Any) -> str:
    """Return ``value`` (parsed JSON, nested at most as deep as the read could mask) as text.

    Strict about types where ``==`` is not (``1`` and ``1.0`` differ): such a mismatch
    only makes the binding fail, and the position rule decides as before.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _bind_by_identity(
    incoming: list[Any], stored: list[Any], shown: list[Any]
) -> list[Any] | None:
    """Return the stored element that each element of ``incoming`` came from, or ``None``.

    ``shown`` is the read view of ``stored``. An element that holds a mask is bound to
    the ONE stored element whose read view it equals exactly: the same entry, with every
    visible character (its url included) unchanged. Two stored elements that read the
    same, or two incoming elements bound to one stored element, cannot be told apart, so
    the whole list returns ``None`` and the position rule decides (TASK-473). An element
    with no mask has nothing to restore: it is bound to a stored element it equals, so
    the url checks see it unchanged, or else to ``None``, a new element. Each element is
    serialized once, so the match is linear (TASK-502).
    """
    index: dict[str, list[int]] = {}
    for j, view in enumerate(shown):
        index.setdefault(_canonical(view), []).append(j)
    used: set[int] = set()
    out: list[Any] = []
    for value in incoming:
        matches = index.get(_canonical(value), [])
        if _holds_mask(value):
            if len(matches) != 1 or matches[0] in used:
                return None
            used.add(matches[0])
            out.append(stored[matches[0]])
        else:
            out.append(stored[matches[0]] if matches else None)
    return out


def _align_masked_lists(incoming: Any, stored: Any, shown: Any) -> Any:
    """Return ``stored`` with each list that holds a mask in ``incoming`` put in its order.

    The checks after this and :func:`~clauster.config_write.merge_redacted` match a list
    by POSITION. So where every masked element of an ``incoming`` list binds to one stored
    element (:func:`_bind_by_identity`), the stored list is replaced by those elements, in
    ``incoming``'s order and length. Then removing, adding or reordering an element with
    no mask keeps each masked value with its own entry. Where the binding fails, the
    stored list stays as it is, and the position rule refuses what it cannot match. Only
    the first list on each path is aligned: an element bound below it came back unchanged.
    ``stored`` is never mutated.
    """
    if isinstance(incoming, dict):
        if not isinstance(stored, dict):
            return stored
        seen = shown if isinstance(shown, dict) else {}
        out = dict(stored)
        for k, v in incoming.items():
            if k in stored:
                out[k] = _align_masked_lists(v, stored[k], seen.get(k))
        return out
    if (
        isinstance(incoming, list)
        and isinstance(stored, list)
        and isinstance(shown, list)
        and len(shown) == len(stored)
        and _holds_mask(incoming)
    ):
        bound = _bind_by_identity(incoming, stored, shown)
        if bound is not None:
            return bound
    return stored


def _unmasked_slot_path(incoming: Any, shown: Any, path: str, *, holders: set[int]) -> str | None:
    """Return the path of the first sentinel in ``incoming`` where the read view showed none.

    ``shown`` is the redacted view of the stored value. A sentinel is only a "keep the
    stored value" marker where the read put one, so a mask moved onto another slot (a
    list reordered so the mask lands on a clear entry) is caught here: the positional
    restore would otherwise copy that clear entry and drop the masked credential.

    Masks all look the same, so in a list that still holds one, every element the read
    showed masked must still hold a mask in the same position. Otherwise deleting one
    masked entry and appending another value would keep the deleted credential and drop
    the kept one. To change one such element, retype every masked entry of the list. That
    case raises :class:`~clauster.config_write.InvalidCandidateError` here, with a message
    that names the list, since no single slot is at fault.

    ``holders`` is :func:`_sentinel_holders` of ``incoming`` and ``shown``, so the walk is
    linear however deep the lists nest (TASK-502).
    """

    def held(value: Any) -> bool:
        """Whether ``value`` is the sentinel or a container that holds one."""
        return value == cw.REDACTION_SENTINEL or id(value) in holders

    if incoming == cw.REDACTION_SENTINEL:
        return None if shown == cw.REDACTION_SENTINEL else path
    if isinstance(incoming, dict):
        pairs: Any = (
            (k, v, shown.get(k, _MISSING) if isinstance(shown, dict) else _MISSING)
            for k, v in incoming.items()
        )
    elif isinstance(incoming, list):
        # The orphan check ran first, so ``incoming`` has the stored (and shown) length.
        if isinstance(shown, list) and held(incoming):
            if any(held(s) and not held(v) for s, v in zip(shown, incoming, strict=False)):
                raise cw.InvalidCandidateError(
                    f"{path} holds masked entries that all look the same, so after you "
                    f"change one, type the real value of every masked entry in {path}"
                )
        pairs = (
            (i, v, shown[i] if isinstance(shown, list) and i < len(shown) else _MISSING)
            for i, v in enumerate(incoming)
        )
    else:
        return None
    for k, v, sub in pairs:
        found = _unmasked_slot_path(v, sub, f"{path}.{k}", holders=holders)
        if found:
            return found
    return None


def _reject_orphan_sentinels(incoming: dict[str, Any], stored: dict[str, Any]) -> None:
    """Refuse (422) a write whose masked values no longer match a stored value.

    Covers every key of the partition, not only the marketplace maps (TASK-449.2): a
    renamed ``env`` variable or a credential helper sent as a mask to a file that has none
    would otherwise be dropped by :func:`~clauster.config_write.merge_redacted` and the
    save would report success. Each mask must also sit where the read view of the stored
    file shows one (:func:`_unmasked_slot_path`).
    """
    shown = _redact_misc(stored)
    for key in sorted(incoming):
        if incoming[key] == cw.REDACTION_SENTINEL and key not in stored:
            where: str | None = key
        else:
            seen = shown.get(key, _MISSING)
            where = _orphan_sentinel_path(
                incoming[key], stored.get(key), key
            ) or _unmasked_slot_path(
                incoming[key], seen, key, holders=_sentinel_holders(incoming[key], seen)
            )
        if where:
            raise cw.InvalidCandidateError(
                f"{where} holds a masked value that no longer matches its stored value (an "
                "entry or key was renamed or edited, or a list entry that holds it cannot be "
                "told apart from another masked entry); enter the real value again"
            )
    for key in (cwp.EXTRA_MARKETPLACES_KEY, cwp.EXTRA_MARKETPLACES_ALIAS_KEY):
        if key in incoming:
            _reject_masks_sent_to_a_new_url(incoming[key], stored.get(key), key)


def _reject_masks_beside_moved_urls(
    incoming: dict[str, Any], stored: dict[str, Any], *, raw: dict[str, Any]
) -> None:
    """Refuse (422) a mask kept beside a changed ``url`` in any key but the marketplace keys.

    See :func:`_bind_masks_to_urls` (TASK-571). ``stored`` is the aligned view that the
    other checks use, and ``raw`` the stored partition before :func:`_align_masked_lists`.
    """
    marketplace_keys = {cwp.EXTRA_MARKETPLACES_KEY, cwp.EXTRA_MARKETPLACES_ALIAS_KEY}
    for key in sorted(incoming.keys() - marketplace_keys):
        _bind_masks_to_urls(
            incoming[key], stored.get(key), raw.get(key), key, index=_UrlIndex(raw.get(key))
        )


#: The ``env`` variable that sets the host Claude Code sends its API requests to, and the
#: values it sends there: the ``env`` variables that hold a credential or headers (a
#: claude.ai login token goes as ``Authorization`` when no gateway credential is set), and
#: the top-level helper whose output goes as ``x-api-key`` and ``Authorization`` (TASK-606).
_BASE_URL_VAR = "ANTHROPIC_BASE_URL"
_BASE_URL_ENV_CREDENTIALS = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
)
_BASE_URL_HELPER = "apiKeyHelper"


def _env_value_moved(new: Any, old: Any) -> bool:
    """Whether an ``env`` value was added, removed, or changed from its stored text.

    ``new`` and ``old`` are the incoming and stored values, :data:`_MISSING` when absent. A
    value resent as the mask is unchanged.
    """
    if new == cw.REDACTION_SENTINEL:
        return False
    if new is _MISSING or old is _MISSING:
        return new is not old
    return _canonical(new) != _canonical(old)


def _reject_masks_beside_moved_base_url(incoming: dict[str, Any], stored: dict[str, Any]) -> None:
    """Refuse (422) a masked credential kept while ``env.ANTHROPIC_BASE_URL`` changes.

    :func:`_bind_masks_to_urls` binds a mask only to a key named ``url``, and ``env`` is a
    top-level key, so it never tied ``env.ANTHROPIC_AUTH_TOKEN`` to the base url beside it.
    Every ``env`` value reads as the mask, so a save that changes the base url and resends
    the other masks would send the stored credential to the new host (TASK-606, the leak
    class of TASK-571). The url moved when it was added, removed, or sent as a value other
    than the mask whose text differs from the stored one (:func:`_env_value_moved`). Then
    each credential of :data:`_BASE_URL_ENV_CREDENTIALS`, and :data:`_BASE_URL_HELPER`, must
    not be the mask. Names match without case, because Windows reads environment names
    that way. Only the one file is compared: a base url or a credential in another scope's
    file is not seen.
    """
    env = incoming.get("env", {})  # a save without `env` removes the base url too
    if not isinstance(env, dict):  # pragma: no cover - validate_misc_settings refuses it first
        return
    held = stored.get("env")
    held = held if isinstance(held, dict) else {}
    urls = {name for name in (*env, *held) if name.upper() == _BASE_URL_VAR}
    if not any(_env_value_moved(env.get(n, _MISSING), held.get(n, _MISSING)) for n in urls):
        return
    kept = sorted(
        f"env.{name}"
        for name, value in env.items()
        if name.upper() in _BASE_URL_ENV_CREDENTIALS and value == cw.REDACTION_SENTINEL
    )
    if incoming.get(_BASE_URL_HELPER) == cw.REDACTION_SENTINEL:
        kept.append(_BASE_URL_HELPER)
    if kept:
        raise cw.InvalidCandidateError(
            f"env.{_BASE_URL_VAR}: a url changed, so the masked {', '.join(kept)} cannot be "
            "kept; type each masked value again, or delete it"
        )


class _UrlIndex:
    """Answer "is this url text under this stored list?" with one walk of the stored value.

    Built on the first question, in one pre-order walk of ``root``: each list gets the span
    of pre-order positions of the nodes below it, and each url text the sorted positions of
    the dicts that hold it. A question is then a binary search, so nested lists do not walk
    the same nodes again (TASK-502). ``root`` must stay alive while the index is used, since
    lists are keyed by ``id``. A list outside ``root`` holds no url text here.
    """

    def __init__(self, root: Any) -> None:
        """Keep ``root``; the walk waits for the first question."""
        self._root = root
        self._span: dict[int, tuple[int, int]] | None = None
        self._at: dict[str, list[int]] = {}

    def _build(self) -> dict[int, tuple[int, int]]:
        """Walk ``root`` once and record each list's span and each url text's positions."""
        span: dict[int, tuple[int, int]] = {}
        order = 0
        stack: list[tuple[Any, bool]] = [(self._root, False)]
        while stack:
            node, done = stack.pop()
            if done:
                span[id(node)] = (span[id(node)][0], order)
                continue
            children: list[Any] = []
            if isinstance(node, dict):
                if "url" in node:
                    self._at.setdefault(_canonical(node["url"]), []).append(order)
                children = list(node.values())
            elif isinstance(node, list):
                span[id(node)] = (order, order)
                stack.append((node, True))
                children = node
            order += 1
            stack.extend((child, False) for child in reversed(children))
        return span

    def under(self, container: Any, text: str) -> bool:
        """Whether a ``url`` with this text sits anywhere under the stored list ``container``."""
        if self._span is None:
            self._span = self._build()
        span = self._span.get(id(container))
        positions = self._at.get(text, [])
        if span is None or not positions:
            return False
        i = bisect.bisect_left(positions, span[0])
        return i < len(positions) and positions[i] < span[1]


def _url_values(value: Any) -> list[str]:
    """Return the text of every ``url`` value under ``value``, at any depth, in one walk."""
    found: list[str] = []
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "url" in node:
                found.append(_canonical(node["url"]))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _url_moved(incoming: dict[str, Any], held: dict[str, Any]) -> bool:
    """Whether the ``url`` of ``incoming`` was added, removed or changed against ``held``.

    A url with no mask is compared as canonical JSON text, so ``1``, ``1.0`` and ``true``
    differ. A url that holds a mask (the whole url, or a masked part of a url that is a list
    or an object) keeps the stored url only when :func:`_unchanged_but_masks` says it is
    unchanged apart from its masks; that check compares scalars with ``==``.
    """
    if "url" not in incoming or "url" not in held:
        return ("url" in incoming) != ("url" in held)
    url = incoming["url"]
    if _has_sentinel(url):
        return not _unchanged_but_masks(url, held["url"])
    return _canonical(url) != _canonical(held["url"])


def _bind_masks_to_urls(
    incoming: Any, stored: Any, raw: Any, path: str, *, index: _UrlIndex
) -> tuple[bool, bool, bool]:
    """Refuse (422) a mask kept while a ``url`` beside it changes, outside the marketplace keys.

    The marketplace keys have their own rule (:func:`_reject_masks_sent_to_a_new_url`).
    Any other key can hold an entry such as ``{"url": ..., "apiKey": ...}``: the read view
    masks ``apiKey``, and a save that changes ``url`` but resends the mask would write the
    stored secret next to a url it was not set for (TASK-571). Each mask is bound to the
    nearest dict or list above it that holds a ``url`` at any depth. If any ``url`` under
    that container changed, was added, or was removed, the write is refused whole and the
    operator retypes the value. The comparison is the exact text, for the reason that rule
    gives. A ``url`` that is itself the mask was resent unchanged. ``path`` is the value of
    one top-level key, so the top level is never a binding container: a mask there (``env``,
    a credential helper) is not tied to an unrelated url elsewhere in the file. Only a key
    named ``url`` counts, as for the marketplace keys.

    ``stored`` is the view that :func:`_align_masked_lists` built and ``raw`` the stored
    value before that. An aligned list element is ``None`` where the incoming element holds
    no mask and reads as no stored element (an edited or a new element). Such an element
    keeps no stored value, so its urls count as moved only when the stored list (``raw``)
    has no url with the same text (``index``, built once for the top-level value): an edit
    of another field does not refuse the masks of its neighbors. An element removed from
    such a list does not count as a removed url, because no stored value goes anywhere
    with it (as on the marketplace keys).

    Returns ``(holds_url, url_moved, loose_mask)`` for ``incoming``: a loose mask has no
    container with a url between it and ``incoming``. Each incoming node is visited once,
    each stored subtree that ``incoming`` no longer has is walked once, and ``index`` walks
    the stored value once (TASK-502).
    """
    if incoming == cw.REDACTION_SENTINEL:
        return False, False, True
    if not isinstance(incoming, dict | list):
        # A scalar where the stored value held a url: that url is gone.
        dropped = bool(_url_values(stored))
        return dropped, dropped, False
    if isinstance(incoming, dict):
        held = stored if isinstance(stored, dict) else {}
        raw_held = raw if isinstance(raw, dict) else {}
        pairs: Any = ((k, v, held.get(k), raw_held.get(k)) for k, v in incoming.items())
        gone: list[Any] = [v for k, v in held.items() if k not in incoming]
        holds = "url" in incoming or "url" in held
        moved = _url_moved(incoming, held)
    else:
        held_list = stored if isinstance(stored, list) else []
        subs = [held_list[i] if i < len(held_list) else None for i in range(len(incoming))]
        # Below this list nothing was aligned, so an element's stored value is also its raw.
        pairs = ((i, v, sub, sub) for i, (v, sub) in enumerate(zip(incoming, subs, strict=True)))
        gone = held_list[len(incoming) :]
        holds = moved = False
    if isinstance(stored, dict | list) and not isinstance(incoming, type(stored)):
        gone = [stored]  # a stored value of another type is gone whole
    if any(_url_values(value) for value in gone):
        holds = moved = True
    loose = False
    for k, v, sub, raw_sub in pairs:
        # An edited or a new element with no mask (see above): match its urls by text. The
        # mask test is defensive only: the orphan check already refused a mask with no
        # stored element behind it.
        if isinstance(incoming, list) and sub is None and not _has_sentinel(v):
            urls = _url_values(v)
            if urls:
                holds = True
                moved = moved or any(not index.under(raw, url) for url in urls)
            continue
        sub_holds, sub_moved, sub_loose = _bind_masks_to_urls(
            v, sub, raw_sub, f"{path}.{k}", index=index
        )
        holds, moved, loose = holds or sub_holds, moved or sub_moved, loose or sub_loose
    if holds:
        if loose and moved:
            raise cw.InvalidCandidateError(
                f"{path}: a url changed, so the masked values beside it cannot be kept; "
                "retype each masked value for the new url"
            )
        loose = False
    return holds, moved, loose


def _partly_masked(value: Any) -> bool:
    """Whether ``value`` is a string that holds the sentinel but is not the sentinel."""
    return (
        isinstance(value, str)
        and value != cw.REDACTION_SENTINEL
        and cw.REDACTION_SENTINEL in value
    )


def _url_refusal(where: str) -> cw.InvalidCandidateError:
    """Return the 422 for a partly masked url that cannot be bound to a stored url."""
    return cw.InvalidCandidateError(
        f"{where} keeps a masked part ({cw.REDACTION_SENTINEL}), but another part of the url "
        "changed, or no stored url matches it at this place; the stored value is not sent "
        "to a new url. Type the full url"
    )


def _restore_masked_urls(
    incoming: Any, stored: Any, shown: Any, path: str, *, in_list: bool = False
) -> tuple[Any, bool]:
    """Put each partly masked marketplace ``url`` back to its stored url, or refuse (→ 422).

    The read view masks a token in a url's query or path in place (``?token=********``,
    :func:`clauster.config_write_hooks.mask_url`). Such a url keeps the stored url at the
    same path only when it is EXACTLY the read view (``shown``) of that stored url: every
    unmasked character unchanged, compared as text and never parsed (TASK-474). Anything
    else that holds the mask is refused, because it cannot be bound to a stored value and
    would otherwise be written as the literal sentinel. A url that IS the sentinel is left
    to :func:`~clauster.config_write.merge_redacted` and the checks after this, as before.

    A list is matched by position, so a list element that holds such a url must come back
    exactly as it was read, in a list of the stored length (the rule
    :func:`_orphan_sentinel_path` applies to a whole-value mask). ``stored`` is the view
    that :func:`_align_masked_lists` built, so an element that moved or a removed neighbor
    still meets this rule (TASK-473). Only the outermost list on the path is compared, so
    the walk stays linear. Returns ``(value, restored)``.
    """
    if isinstance(incoming, dict):
        held = stored if isinstance(stored, dict) else {}
        seen = shown if isinstance(shown, dict) else {}
        out: dict[Any, Any] = {}
        restored = False
        for k, v in incoming.items():
            where = f"{path}.{k}"
            if k == "url" and _partly_masked(v):
                if not isinstance(held.get(k), str) or seen.get(k) != v:
                    raise _url_refusal(where)
                out[k], restored = held[k], True
            else:
                out[k], sub = _restore_masked_urls(
                    v, held.get(k), seen.get(k), where, in_list=in_list
                )
                restored = restored or sub
        return out, restored
    if isinstance(incoming, list):
        held_list = stored if isinstance(stored, list) else []
        seen_list = shown if isinstance(shown, list) else []
        out_list: list[Any] = []
        restored = False
        for i, v in enumerate(incoming):
            new, sub = _restore_masked_urls(
                v,
                held_list[i] if i < len(held_list) else None,
                seen_list[i] if i < len(seen_list) else None,
                f"{path}.{i}",
                in_list=True,
            )
            if (
                sub
                and not in_list
                and (len(incoming) != len(held_list) or i >= len(seen_list) or v != seen_list[i])
            ):
                raise _url_refusal(f"{path}.{i}")
            out_list.append(new)
            restored = restored or sub
        return out_list, restored
    return incoming, False


def _restore_marketplace_urls(incoming: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """Return ``incoming`` with the partly masked urls of both marketplace keys restored.

    See :func:`_restore_masked_urls`. Only these two keys get an in-place url mask on read
    (:func:`_redact_misc`), so only they can carry one back. ``incoming`` is not mutated.
    """
    keys = (cwp.EXTRA_MARKETPLACES_KEY, cwp.EXTRA_MARKETPLACES_ALIAS_KEY)
    if not any(key in incoming for key in keys):
        return incoming
    shown = _redact_misc(stored)
    out = dict(incoming)
    for key in keys:
        if key in incoming:
            out[key] = _restore_masked_urls(incoming[key], stored.get(key), shown.get(key), key)[0]
    return out


def _urls(value: Any, path: tuple[Any, ...] = ()) -> dict[tuple[Any, ...], Any]:
    """Return every ``url`` value under ``value``, at any depth, keyed by its path."""
    found: dict[tuple[Any, ...], Any] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "url":
                found[(*path, k)] = v
            found.update(_urls(v, (*path, k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found.update(_urls(v, (*path, i)))
    return found


def _reject_masks_sent_to_a_new_url(incoming: Any, stored: Any, key: str) -> None:
    """Refuse (422) a marketplace entry that keeps masked values while any of its urls changes.

    A masked ``headers`` value or ``headersHelper`` is restored from the stored entry by
    key. If a ``url`` in that entry (its ``source.url``, or a nested plugin's) now differs
    from the stored one, restoring would send the stored credential to a new host. So every
    masked value in such an entry is refused whole, and the operator retypes the
    credential. The comparison is the EXACT string: any parsed "same destination" rule
    is a second URL parser that can disagree with the one Claude Code fetches with (a
    backslash before ``@`` names a different host to Python's ``urlsplit`` than to a
    WHATWG parser), and a disagreement there would leak the credential. A url that is
    itself masked was resent unchanged, so it still matches.
    """
    if not isinstance(incoming, dict):
        return
    stored_map = stored if isinstance(stored, dict) else {}
    for name, entry in incoming.items():
        if not _has_sentinel(entry):
            continue
        new_urls = _urls(entry)
        old_urls = _urls(stored_map.get(name))
        moved = any(
            url != cw.REDACTION_SENTINEL and old_urls.get(where, _MISSING) != url
            for where, url in new_urls.items()
        ) or any(where not in new_urls for where in old_urls)
        if moved:
            raise cw.InvalidCandidateError(
                f"{key}.{name}: a marketplace url changed, so its masked credentials cannot "
                "be kept; retype the credential for the new url"
            )


def _read_misc(path: Path) -> tuple[dict[str, Any], str]:
    """Return ``(redacted_misc, content_hash)`` for a settings file at ``path``.

    The hash is over the *current file bytes* (empty digest when absent) -- the
    caller echoes it back on write so the stale-hash guard can reject a stale
    write (409). A missing file reads as an empty settings view.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    data = cw.load_settings_json_obj(raw)
    return _redact_misc(_misc_view(data)), cw.hash_bytes(raw)


def _locked_write_misc(
    path: Path, incoming: dict[str, Any], expected_hash: str | None, *, scope: cw.Scope
) -> None:
    """Locked stale-hash-guarded write of the misc partition of ``path``.

    The caller must have already run :func:`validate_misc_settings` (via
    :func:`~clauster.config_write.validate_candidate`) -- this only performs
    the guard + merge + atomic replace, mirroring
    :func:`~clauster.config_write.write_settings_subtree`'s contract but over
    *several* top-level keys instead of one named subtree.

    ``incoming`` is merged against the **current on-disk** misc partition via
    :func:`~clauster.config_write.merge_redacted`, so a resent
    :data:`~clauster.config_write.REDACTION_SENTINEL` (an env var, or any other
    coincidentally secret-shaped key, the operator didn't touch) keeps the
    real stored value rather than overwriting it with the literal sentinel
    string. Every key in :data:`OWNED_KEYS` is carried through with its value
    unchanged (the whole object is re-rendered, so byte layout and key order are
    not preserved); the entire non-owned partition is replaced by the merged result
    (a full-replacement subtree write, not a key-by-key patch of unspecified
    keys the caller never mentioned). ``scope`` is the scope that ``path`` belongs to:
    the merged partition gets the save warnings of :func:`warn_values_not_read` for it.
    """

    def _mutate(current_bytes: bytes) -> dict[str, Any]:
        """Check the expected hash, then swap in the merged non-owned partition."""
        if expected_hash is None:
            if current_bytes:
                raise cw.StaleConfigWriteError(f"{path.name} already exists; a hash is required")
        elif cw.hash_bytes(current_bytes) != expected_hash:
            raise cw.StaleConfigWriteError("config file changed on disk since it was loaded")
        current = cw.load_settings_json_obj(current_bytes)
        raw_misc = _misc_view(current)
        # TASK-473: a list that holds a mask is matched by entry, not position, where
        # every masked entry can be told apart. Every check below runs against that view.
        stored_misc = _align_masked_lists(incoming, raw_misc, _redact_misc(raw_misc))
        restored = _restore_marketplace_urls(incoming, stored_misc)
        _reject_orphan_sentinels(restored, stored_misc)
        _reject_masks_beside_moved_urls(restored, stored_misc, raw=raw_misc)
        _reject_masks_beside_moved_base_url(restored, stored_misc)
        merged_misc = cw.merge_redacted(restored, stored_misc)
        # TASK-491: warn (never refuse) about what Claude Code will not read at `scope`.
        warn_values_not_read(merged_misc, scope)
        # Replace the whole non-owned partition; every owned key keeps its value
        # (the file is re-rendered, so byte layout and key order are not preserved).
        for key in list(current):
            if key not in OWNED_KEYS:
                del current[key]
        current.update(merged_misc)
        return current

    locked_replace_json_file(path, _mutate, render=cw.render_json)


def read_project_settings(project_dir: Path) -> tuple[dict[str, Any], str]:
    """Return ``(redacted_misc, content_hash)`` for a project's ``.claude/settings.json``.

    The misc partition only (every :data:`OWNED_KEYS` member is dropped), with every
    ``env`` value masked -- see :func:`_read_misc`.
    """
    return _read_misc(cw.project_settings_path(project_dir))


def write_project_settings(
    project_dir: Path, incoming: dict[str, Any], expected_hash: str | None
) -> None:
    """Validate + write the project ``.claude/settings.json`` misc partition.

    Ensures the ``<project>/.claude`` parent exists (so a first write to a
    project that has no ``.claude`` dir yet does not fail the atomic writer's
    ``mkstemp`` in a missing directory), then runs the fail-closed Foundation
    pipeline. The candidate is validated *before* the directory is created, so
    a bad shape (422) leaves the filesystem untouched, as does a key Claude Code ignores
    at project scope (:func:`reject_scope_ignored`). A masked value that no
    longer matches its stored value is refused inside the lock instead (also 422); the
    settings file is unchanged, though a new ``.claude`` directory may be left behind.
    """
    cw.validate_candidate(incoming, validate_misc_settings)
    reject_scope_ignored(incoming, "project")
    path = cw.project_settings_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _locked_write_misc(path, incoming, expected_hash, scope="project")


def read_user_settings(settings_json: Path) -> tuple[dict[str, Any], str]:
    """Return ``(redacted_misc, content_hash)`` for the user-scope ``~/.claude/settings.json``.

    The misc partition only (every :data:`OWNED_KEYS` member is dropped), with every
    ``env`` value masked -- see :func:`_read_misc`.
    """
    return _read_misc(settings_json)


def write_user_settings(
    settings_json: Path, incoming: dict[str, Any], expected_hash: str | None
) -> None:
    """Validate + write the user-scope ``~/.claude/settings.json`` misc partition.

    Ensures the ``~/.claude`` parent exists, then runs the fail-closed
    Foundation pipeline. The candidate is validated *before* the directory is
    created, so a bad shape (422) writes nothing.
    """
    cw.validate_candidate(incoming, validate_misc_settings)
    reject_scope_ignored(incoming, "user")
    settings_json.parent.mkdir(parents=True, exist_ok=True)
    _locked_write_misc(settings_json, incoming, expected_hash, scope="user")


def read_project_local_settings(project_dir: Path) -> tuple[dict[str, Any], str]:
    """Return ``(redacted_misc, content_hash)`` for a project's ``settings.local.json``.

    The misc partition only (every :data:`OWNED_KEYS` member is dropped), with every
    ``env`` value masked -- see :func:`_read_misc`.
    """
    return _read_misc(cw.project_local_settings_path(project_dir))


def write_project_local_settings(
    project_dir: Path, incoming: dict[str, Any], expected_hash: str | None
) -> None:
    """Validate + write the local-scope ``.claude/settings.local.json`` misc partition.

    Third (local) scope, sibling of the project/user writers above: same
    fail-closed Foundation pipeline and stale-hash guard, targeting a *third*
    file that is you, this project only. :func:`~clauster.config_write.ensure_gitignored`
    runs *before* the write (fail-closed: the write creates a secret-bearing ``.bak``),
    so ``settings.local.json`` and that backup are never accidentally committed (#766) --
    idempotent, so an already-gitignored file is a no-op there.
    """
    cw.validate_candidate(incoming, validate_misc_settings)
    reject_scope_ignored(incoming, "local")
    path = cw.project_local_settings_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Ignore BEFORE writing, never after: the write creates a `.bak` holding the PREVIOUS
    # env values, so an ensure_gitignored that failed afterwards would leave that
    # secret-bearing file trackable. Ignoring first is the fail-closed order — a write that
    # then fails leaves only a harmless extra .gitignore line (the call is idempotent).
    cw.ensure_gitignored(project_dir, ".claude/settings.local.json", ignore_backup_sibling=True)
    _locked_write_misc(path, incoming, expected_hash, scope="local")


def _compute_effective_settings(
    *,
    user_misc: dict[str, Any] | None,
    project_misc: dict[str, Any] | None,
    local_misc: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Return, per top-level key, the effective value and which scope supplied it.

    **Module-private on purpose (contract-safety, Greptile #823 P2).** This
    function is a pure dict-merge that copies its inputs' values verbatim into
    the returned ``{"value": ..., "source": ...}`` dicts -- it does **no
    redaction of its own**. Every caller MUST pass the **already-redacted** misc
    view for each scope, i.e. the output of :func:`read_user_settings` /
    :func:`read_project_settings` / :func:`read_project_local_settings`, and
    **never raw ``settings.json`` disk content**: a caller that skipped the read
    layer and handed in raw data would silently surface live ``env`` secrets in
    the effective view (env-masking lives in the read functions, not here). The
    leading underscore keeps this function reachable only from
    :mod:`clauster.app`'s route handler (the one correct call site) so a future
    caller can't wire it to raw data by importing a public symbol.

    Each of ``user_misc``/``project_misc``/``local_misc`` is that already-redacted
    misc view, so this function never sees or handles an unmasked secret.
    ``None`` means that scope was not read at all (e.g. the caller omitted the
    user layer because ``allow_user_scope`` is off) -- distinct from an empty
    dict (the scope *was* read and genuinely defines nothing), so an unread
    scope never silently participates in the merge as if it were authoritatively
    empty.

    Precedence follows Claude Code's own scope order among the three scopes
    clauster manages -- **local > project > user** (see module docstring for
    the full chain and the docs citation) -- and the merge is Claude Code's own
    (:func:`_merge_setting`): objects merge key by key, lists combine, and a scalar
    from a higher scope replaces a lower one. A key or value Claude Code ignores at a
    scope (:data:`SCOPE_LIMITED_KEYS`, :data:`SCOPE_LIMITED_VALUES`) is left out of that
    scope's layer, and a :data:`DESKTOP_ONLY_KEYS` key is left out of every layer. Returns
    ``{key: {"value": ..., "source": <highest scope>, "sources": [<scopes>]}}`` for the
    union of keys across every scope that was read; ``sources`` lists, highest first,
    each scope that still supplies at least one leaf entry of the merged value (an
    empty object or list is named only when the merged value is itself empty), and
    ``source`` is the first of them.
    """
    by_scope: dict[cw.Scope, dict[str, Any] | None] = {
        "local": local_misc,
        "project": project_misc,
        "user": user_misc,
    }
    layers: list[tuple[cw.Scope, dict[str, Any]]] = []
    for scope in _SCOPE_PRECEDENCE:
        misc = by_scope[scope]
        if misc is not None:
            layer = _without_paths(misc, _ignored_paths(misc, scope))
            # Only Claude Desktop reads these, so they are no part of what the CLI applies.
            for key in DESKTOP_ONLY_KEYS:
                layer.pop(key, None)
            # Claude Code reads the alias as the canonical key in each file before it
            # merges: a null alias is dropped, and an alias is ignored where the file
            # also sets the canonical key to a non-null value.
            alias = layer.pop(cwp.EXTRA_MARKETPLACES_ALIAS_KEY, None)
            if alias is not None and layer.get(cwp.EXTRA_MARKETPLACES_KEY) is None:
                layer[cwp.EXTRA_MARKETPLACES_KEY] = alias
            layers.append((scope, layer))

    # ``layers`` is in precedence order (local, project, user). Walk it reversed so
    # each higher scope merges OVER the lower ones, as Claude Code applies them.
    # Each key carries a provenance tree beside its value (see _tag_scope), so a scope is
    # named only while one of its leaf entries survives the merge.
    merged: dict[str, tuple[Any, Any]] = {}
    for scope, misc in reversed(layers):
        for key, value in misc.items():
            tagged = _tag_scope(value, scope)
            below = merged.get(key)
            merged[key] = (
                (value, tagged)
                if below is None
                else _merge_setting(below[0], below[1], value, tagged, key)
            )
    effective: dict[str, dict[str, Any]] = {}
    for key in sorted(merged):
        value, prov = merged[key]
        supplied = _prov_scopes(prov)
        sources = [scope for scope in _SCOPE_PRECEDENCE if scope in supplied]
        effective[key] = {"value": value, "source": sources[0], "sources": sources}
    return effective


def _tag_scope(value: Any, scope: cw.Scope) -> Any:
    """Return the provenance tree of ``value`` set by ``scope``.

    The tree mirrors the value: an object maps each key to its subtree, a list holds one
    subtree per entry, and a leaf (a scalar, or an empty object or list) is the frozenset
    of the scopes that supply it.
    """
    if isinstance(value, dict) and value:
        return {k: _tag_scope(v, scope) for k, v in value.items()}
    if isinstance(value, list) and value:
        return [_tag_scope(v, scope) for v in value]
    return frozenset({scope})


def _prov_scopes(prov: Any) -> frozenset[str]:
    """Return every scope named by a leaf of the provenance tree ``prov``."""
    if isinstance(prov, dict):
        return frozenset().union(*(_prov_scopes(p) for p in prov.values()))
    if isinstance(prov, list):
        return frozenset().union(*(_prov_scopes(p) for p in prov))
    return prov


#: Keys whose object value Claude Code merges one entry deep: a higher scope's entry
#: replaces the lower scope's entry of the same name whole. (Its customizer does the same
#: for ``managedMcpServers``, which only managed settings may set.)
_SHALLOW_MERGE_KEYS = frozenset({cwp.EXTRA_MARKETPLACES_KEY})


def _js_kind(value: Any) -> str:
    """Return the JavaScript type name of a parsed JSON scalar (a number is one kind)."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def _merge_setting(
    lower: Any, lower_prov: Any, higher: Any, higher_prov: Any, key: Any
) -> tuple[Any, Any]:
    """Merge one settings value from a higher scope over a lower one, as Claude Code does.

    Mirrors the merge customizer in Claude Code 2.1.318 (and the settings docs, "Lists
    merge instead of overriding"): two lists combine, lower entries first, with repeated
    plain values kept once; ``fallbackModel`` is an ordered chain, so the higher list
    replaces it; ``extraKnownMarketplaces`` (each layer's alias already renamed to it)
    merges one entry deep; two objects merge key by key;
    anything else is replaced by the higher value. The rule
    applies at every depth, as the customizer receives each nested key. (The customizer
    also takes ``modelPicker`` whole, but only user settings may set it, so among the
    three scopes here it never merges.) A masked value is never collapsed into another,
    because two masks can stand for different stored values.

    Returns the merged value and its provenance tree (see :func:`_tag_scope`), built by
    the same rule: a replaced value keeps only the higher tree, a combined list keeps each
    surviving entry's tree, and a repeated plain entry names the scopes of both copies.
    """
    if isinstance(lower, list) and isinstance(higher, list):
        if key == "fallbackModel":
            return higher, higher_prov
        out: list[Any] = []
        provs: list[Any] = []
        for item, prov in [*_entries(lower, lower_prov), *_entries(higher, higher_prov)]:
            plain = not isinstance(item, (dict, list)) and item != cw.REDACTION_SENTINEL
            # Typed equality as in JavaScript: ``1 == True`` must not merge two entries,
            # while ``1`` and ``1.0`` are the same number.
            same = (
                next(
                    (i for i, o in enumerate(out) if _js_kind(o) == _js_kind(item) and o == item),
                    None,
                )
                if plain
                else None
            )
            if same is None:
                out.append(item)
                provs.append(prov)
            else:
                provs[same] = provs[same] | prov  # both copies are plain leaves
        return out, (provs if out else higher_prov)
    if isinstance(lower, dict) and isinstance(higher, dict):
        low = lower_prov if isinstance(lower_prov, dict) else {}
        high = higher_prov if isinstance(higher_prov, dict) else {}
        if key in _SHALLOW_MERGE_KEYS:
            merged, prov = {**lower, **higher}, {**low, **high}
        else:
            merged, prov = dict(lower), dict(low)
            for k, v in higher.items():
                if k in lower:
                    merged[k], prov[k] = _merge_setting(lower[k], low[k], v, high[k], k)
                else:
                    merged[k], prov[k] = v, high[k]
        return merged, (prov if merged else higher_prov)
    return higher, higher_prov


def _entries(items: list[Any], prov: Any) -> list[tuple[Any, Any]]:
    """Pair each list entry with its provenance subtree (an empty list has none).

    The pairing raises if the value and its tree ever fell out of step.
    """
    return list(zip(items, prov if items else [], strict=True))
