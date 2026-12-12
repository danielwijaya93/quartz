"""User preferences (`/settings`) slash command."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import TYPE_CHECKING

from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult
from quartz.core.prompt import build_system_prompt, list_global_agents_profiles
from quartz.settings import (
    DEFAULT_AGENTS_PROFILE,
    DEFAULT_COMPACT_RESERVE_TOKENS,
    DEFAULT_KEEP_RECENT_TOKENS,
    DEFAULT_PROGRESS_EVERY,
    Settings,
    config_file_path,
    load_settings,
    save_settings,
    settings_as_dict,
    validate_progress_every,
    validate_tokens,
)

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

__all__ = ["cmd_efficient", "cmd_settings", "cmd_theme"]

_SETTING_ALIASES: dict[str, str] = {
    "reserve": "reserve", "reserve_tokens": "reserve", "compact_reserve_tokens": "reserve",
    "keep": "keep", "keep_recent": "keep", "keep_recent_tokens": "keep",
    "progress": "progress", "progress_every": "progress",
    "notifications": "notifications", "notify": "notifications", "notification": "notifications",
    "theme": "theme",
    "agents": "agents", "agents_profile": "agents",
    "efficient": "efficient", "efficient_mode": "efficient",
}

_SETTINGS_USAGE = (
    "Usage: /settings reserve|keep <tokens> | progress <n> | "
    "notifications <on|off> | theme <name> | agents <default|name|off> | "
    "efficient <on|off> | reset | list"
)


@dataclasses.dataclass(frozen=True)
class _IntSettingSpec:
    field: str
    rt_attr: str | None
    validator: Callable[[int], bool]
    type_hint: str
    range_msg: str
    usage: str
    format_saved: Callable[[int], str]


_INT_SETTINGS: dict[str, _IntSettingSpec] = {
    "progress": _IntSettingSpec(
        "progress_every", "progress_every", validate_progress_every,
        "an integer call count", "between 0 and 1,000 calls",
        "Usage: /settings progress <n> (0 disables updates)",
        lambda v: f"Saved. progress_every = {v} ({'off' if v == 0 else f'every {v} ipython calls'}). Applies from your next message.",
    ),
    "reserve": _IntSettingSpec(
        "compact_reserve_tokens", "compact_reserve_tokens", validate_tokens,
        "an integer token count", "between 256 and 10,000,000 tokens",
        "Usage: /settings reserve <tokens> | /settings keep <tokens>",
        lambda v: f"Saved. reserve_tokens = {v:,}. Applies from your next message.",
    ),
    "keep": _IntSettingSpec(
        "keep_recent_tokens", "keep_recent_tokens", validate_tokens,
        "an integer token count", "between 256 and 10,000,000 tokens",
        "Usage: /settings reserve <tokens> | /settings keep <tokens>",
        lambda v: f"Saved. keep_recent_tokens = {v:,}. Applies from your next message.",
    ),
}

_BOOL_SETTINGS: dict[str, tuple[str, str | None]] = {
    "notifications": ("notifications", "notifications"),
    "efficient": ("efficient_mode", "efficient_mode"),
}


def _rebuild_system_prompt(rt: AgentRuntime) -> None:
    cwd = getattr(rt, "cwd", None)
    if cwd is not None:
        rt.system_prompt = build_system_prompt(
            cwd,
            headless=bool(getattr(rt, "headless", False)),
            efficient_mode=bool(getattr(rt, "efficient_mode", load_settings().efficient_mode)),
        )


def _format_settings_overview(current: Settings, cfg_path: str) -> str:
    return (
        "Session & UI:\n"
        f"  reserve_tokens: {current.compact_reserve_tokens:,} (default {DEFAULT_COMPACT_RESERVE_TOKENS:,})\n"
        f"  keep_recent_tokens: {current.keep_recent_tokens:,} (default {DEFAULT_KEEP_RECENT_TOKENS:,})\n"
        f"  progress_every: {current.progress_every} (default {DEFAULT_PROGRESS_EVERY}, 0 disables; off in -p)\n"
        f"  notifications: {'on' if current.notifications else 'off'} (default on)\n"
        f"  agents_profile: {current.agents_profile} (default {DEFAULT_AGENTS_PROFILE}; available: {', '.join(list_global_agents_profiles())})\n"
        f"  efficient_mode: {'on' if current.efficient_mode else 'off'} (default off; surgical-edit prompt, see /efficient)\n\n"
        f"Stored in {cfg_path}\n\n{_SETTINGS_USAGE}"
    )


@COMMAND_REGISTRY.register(
    "/settings",
    "Show or update user preferences (stored in ~/.quartz/config.json)",
    usage="[reserve|keep|progress|notifications|reset|list]",
    immediate=True,
)
def cmd_settings(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """Show or update persisted user preferences."""

    stored_settings = load_settings()
    current = dataclasses.replace(
        stored_settings,
        compact_reserve_tokens=rt.compact_reserve_tokens,
        keep_recent_tokens=rt.keep_recent_tokens,
        progress_every=rt.progress_every,
        notifications=getattr(rt, "notifications", stored_settings.notifications),
        efficient_mode=getattr(rt, "efficient_mode", stored_settings.efficient_mode),
    )
    parts = (arg or "").split(None, 1)
    if parts:
        parts = [_SETTING_ALIASES.get(parts[0], parts[0]), *parts[1:]]

    if not parts:
        return CommandResult.text(
            _format_settings_overview(current, str(config_file_path())),
            title="Settings",
        )

    if parts[0] == "list":
        try:
            stored = json.dumps(settings_as_dict(load_settings()), indent=2)
        except Exception:
            stored = json.dumps(settings_as_dict(current), indent=2)
        return CommandResult.text(stored, title="Settings (stored)")

    if parts[0] == "reset":
        defaults = Settings()
        save_settings(defaults)
        for attr in ("compact_reserve_tokens", "keep_recent_tokens", "progress_every", "notifications", "efficient_mode"):
            setattr(rt, attr, getattr(defaults, attr))
        _rebuild_system_prompt(rt)
        return CommandResult.text(
            f"Reset all settings to defaults (reserve_tokens={defaults.compact_reserve_tokens:,})."
        )

    if len(parts) == 2 and parts[0] in _INT_SETTINGS:
        spec = _INT_SETTINGS[parts[0]]
        raw_val = parts[1].strip()
        try:
            value = int(raw_val)
        except ValueError:
            return CommandResult.error(f"Invalid value {raw_val!r}: expected {spec.type_hint}.", body=spec.usage)
        if not spec.validator(value):
            formatted = f"{value:,}" if parts[0] in ("reserve", "keep") else str(value)
            return CommandResult.error(f"Invalid value {formatted}: must be {spec.range_msg}.", body=spec.usage)
        save_settings(dataclasses.replace(current, **{spec.field: value}))
        if spec.rt_attr is not None:
            setattr(rt, spec.rt_attr, value)
        return CommandResult.text(spec.format_saved(value))

    if len(parts) == 2 and parts[0] == "theme":
        # The terminal validates names for live preview; here any label is stored
        # and an unknown one simply falls back to the default at next startup.
        name = parts[1].strip()
        if not name:
            return CommandResult.error("Theme name cannot be empty.", body="Usage: /theme [name]")
        save_settings(dataclasses.replace(current, theme=name))
        return CommandResult.text(f"Saved. theme = {name}.")

    if len(parts) == 2 and parts[0] == "agents":
        name = parts[1].strip()
        available = list_global_agents_profiles()
        if not name or name not in available:
            return CommandResult.error(
                f"Unknown agents profile {name!r}. Available: {', '.join(available)}.",
                body="Usage: /settings agents <default|name|off>",
            )
        save_settings(dataclasses.replace(current, agents_profile=name))
        _rebuild_system_prompt(rt)
        return CommandResult.text(f"Saved. agents_profile = {name}. Applies from your next message.")

    if len(parts) == 2 and parts[0] in _BOOL_SETTINGS:
        field_name, rt_attr = _BOOL_SETTINGS[parts[0]]
        raw_val = parts[1].strip().lower()
        if raw_val in ("on", "true", "yes", "1"):
            enabled = True
        elif raw_val in ("off", "false", "no", "0"):
            enabled = False
        else:
            return CommandResult.error(
                f"Invalid value {parts[1]!r}: expected on or off.",
                body=f"Usage: /settings {parts[0]} <on|off>",
            )
        save_settings(dataclasses.replace(current, **{field_name: enabled}))
        if rt_attr is not None:
            setattr(rt, rt_attr, enabled)
        if field_name == "efficient_mode":
            _rebuild_system_prompt(rt)
            return CommandResult.text(
                f"Saved. efficient_mode = {'on' if enabled else 'off'}. Applies from your next message."
            )
        return CommandResult.text(f"Saved. {parts[0]} = {'on' if enabled else 'off'}.")

    return CommandResult.error(f"Unknown settings argument {arg!r}.", body=_SETTINGS_USAGE)


@COMMAND_REGISTRY.register(
    "/theme",
    "Switch the colour theme (persisted; live preview in the terminal)",
    usage="[name]",
    immediate=True,
)
def cmd_theme(rt: AgentRuntime, arg: str) -> CommandResult:
    """Headless half of ``/theme``: an explicit name persists, no argument needs the picker."""
    name = arg.strip()
    if name:
        result = cmd_settings(rt, f"theme {name}")
        return result if isinstance(result, CommandResult) else CommandResult.error("Theme was not saved.")
    return CommandResult.text(
        "Run /theme in the terminal to pick a theme with live preview. "
        "Headless runs read `theme` from ~/.quartz/config.json."
    )


@COMMAND_REGISTRY.register(
    "/efficient",
    "Toggle efficient mode (surgical-edit prompt; persisted, applies next turn)",
    usage="[on|off]",
    immediate=True,
)
def cmd_efficient(rt: AgentRuntime, arg: str) -> CommandResult:
    """Toggle efficient mode for the session; persist it and rebuild the prompt.

    The running turn keeps the prompt it started with: ``agent_loop`` receives
    ``system_prompt`` by value, so the new variant applies from the next turn.
    """
    raw = (arg or "").strip().lower()
    stored = load_settings()
    current = bool(getattr(rt, "efficient_mode", stored.efficient_mode))
    if raw in ("", "toggle"):
        enabled = not current
    elif raw in ("on", "true", "yes", "1"):
        enabled = True
    elif raw in ("off", "false", "no", "0"):
        enabled = False
    else:
        return CommandResult.error(
            f"Invalid value {arg!r}: expected on, off, or no argument to toggle.",
            body="Usage: /efficient [on|off]",
        )
    save_settings(dataclasses.replace(stored, efficient_mode=enabled))
    rt.efficient_mode = enabled
    _rebuild_system_prompt(rt)
    state = "on" if enabled else "off"
    variant = "surgical-edit prompt" if enabled else "aggressive-batching prompt"
    return CommandResult.text(f"Efficient mode {state} ({variant}). Applies from your next message.")
