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

__all__ = ["cmd_settings", "cmd_theme"]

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
    "efficient <on|off> | provider <name> | model <name> | effort <level> | reset | list"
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


def _seeded_default_triple(rt: AgentRuntime) -> tuple[str, str, str]:
    """The stored default triple, seeding unset pieces from the runtime.

    Only used when the user explicitly edits one default: with nothing stored,
    changing e.g. the default effort also adopts the current provider/model as
    the rest of the default, instead of writing an incoherent partial triple.
    Unrelated settings saves never call this, so a session's triple cannot leak
    into the default.
    """
    from quartz.providers.registry import PROVIDERS, load_model_config

    cfg = load_model_config()
    rt_provider = getattr(rt, "provider_name", "")
    provider = cfg.get("provider") or rt_provider or next(iter(PROVIDERS))
    spec = PROVIDERS.get(provider)
    model = (
        cfg.get("model")
        or (getattr(rt, "model", "") if provider == rt_provider else "")
        or (spec.default_model if spec else getattr(rt, "model", ""))
    )
    effort = (
        cfg.get("effort")
        or (getattr(rt, "effort", "") if provider == rt_provider else "")
        or (spec.default_effort if spec else getattr(rt, "effort", ""))
    )
    return provider, model, effort


def _cmd_settings_model_triple(rt: AgentRuntime, field: str, value: str) -> CommandResult:
    """Handle `/settings provider|model|effort`: the default for NEW sessions.

    Stored via `save_model_config` (the same config keys startup already
    reads); the active session is never modified.
    """
    from quartz.providers.registry import PROVIDERS, policy_efforts, resolve_effort, save_model_config

    def _saved(provider: str, model: str, effort: str, note: str = "") -> CommandResult:
        save_model_config(provider, model, effort)
        return CommandResult.text(
            f"Saved. Default {field} = {value if field != 'provider' else provider} "
            f"(provider {provider}, model {model}, effort {effort}).{note} "
            f"Applies to new sessions; current session stays on "
            f"{getattr(rt, 'provider_name', '?')} / {getattr(rt, 'model', '?')} (effort {getattr(rt, 'effort', '?')})."
        )

    if field == "provider":
        name = value.strip().lower()
        spec = PROVIDERS.get(name)
        if spec is None:
            return CommandResult.error(
                f"Unknown provider {value!r}. Available: {', '.join(PROVIDERS)}.",
                body="Usage: /settings provider <name>",
            )
        from quartz.providers.registry import load_model_config

        cfg = load_model_config()
        if cfg.get("provider") == name and cfg.get("model") and cfg.get("effort"):
            return _saved(name, cfg["model"], cfg["effort"])
        return _saved(name, spec.default_model, spec.default_effort)

    if field == "model":
        if not value:
            return CommandResult.error("Model name cannot be empty.", body="Usage: /settings model <name>")
        provider, _old_model, effort = _seeded_default_triple(rt)
        note = ""
        levels = policy_efforts(provider, value)
        if levels and effort not in levels:
            effort = resolve_effort(provider, value)
            note = f" Effort reset to {effort} (previous level is not supported by this model)."
        return _saved(provider, value, effort, note)

    # effort
    level = value.strip().lower()
    if not level:
        return CommandResult.error("Effort level cannot be empty.", body="Usage: /settings effort <level>")
    provider, model, _old_effort = _seeded_default_triple(rt)
    levels = policy_efforts(provider, model)
    if not levels:
        return CommandResult.error(
            f"No known effort levels for {provider}/{model}.",
            body="Usage: /settings effort <level>",
        )
    if level not in levels:
        return CommandResult.error(
            f"Effort {level!r} is not supported by {provider}/{model}. Supported: {', '.join(levels)}.",
            body="Usage: /settings effort <level>",
        )
    return _saved(provider, model, level)


def _format_settings_overview(current: Settings, cfg_path: str) -> str:
    from quartz.providers.registry import load_model_config

    _cfg = load_model_config()
    return (
        "Session & UI:\n"
        f"  reserve_tokens: {current.compact_reserve_tokens:,} (default {DEFAULT_COMPACT_RESERVE_TOKENS:,})\n"
        f"  keep_recent_tokens: {current.keep_recent_tokens:,} (default {DEFAULT_KEEP_RECENT_TOKENS:,})\n"
        f"  progress_every: {current.progress_every} (default {DEFAULT_PROGRESS_EVERY}, 0 disables; off in -p)\n"
        f"  notifications: {'on' if current.notifications else 'off'} (default on)\n"
        f"  agents_profile: {current.agents_profile} (default {DEFAULT_AGENTS_PROFILE}; available: {', '.join(list_global_agents_profiles())})\n"
        f"  efficient_mode: {'on' if current.efficient_mode else 'off'} (default off; surgical-edit prompt, see /settings efficient)\n"
        f"\nDefaults for new sessions (see /settings provider|model|effort):\n"
        f"  provider: {_cfg.get('provider') or '(auto)'}\n"
        f"  model: {_cfg.get('model') or '(auto)'}\n"
        f"  effort: {_cfg.get('effort') or '(auto)'}\n\n"
        f"Stored in {cfg_path}\n\n{_SETTINGS_USAGE}"
    )


@COMMAND_REGISTRY.register(
    "/settings",
    "Show or update user preferences (stored in ~/.quartz/config.json)",
    usage="[reserve|keep|progress|notifications|provider|model|effort|reset|list]",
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

    if parts[0] in ("provider", "model", "effort"):
        if len(parts) != 2 or not parts[1].strip():
            return CommandResult.error(
                f"Usage: /settings {parts[0]} <{'name' if parts[0] != 'effort' else 'level'}>",
                body=_SETTINGS_USAGE,
            )
        return _cmd_settings_model_triple(rt, parts[0], parts[1].strip())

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

