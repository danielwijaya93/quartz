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

__all__ = ["apply_settings_default_model", "cmd_settings", "cmd_theme"]

_SETTING_ALIASES: dict[str, str] = {
    "reserve": "reserve",
    "reserve_tokens": "reserve",
    "compact_reserve_tokens": "reserve",
    "keep": "keep",
    "keep_recent": "keep",
    "keep_recent_tokens": "keep",
    "progress": "progress",
    "progress_every": "progress",
    "notifications": "notifications",
    "notify": "notifications",
    "notification": "notifications",
    "no_reply": "no_reply",
    "no_reply_enabled": "no_reply",
    "theme": "theme",
    "agents": "agents",
    "agents_profile": "agents",
    "model": "model",
    "default": "model",
    "default_model": "model",
}

_SETTINGS_USAGE = (
    "Usage: /settings reserve|keep <tokens> | progress <n> | "
    "notifications <on|off> | no_reply <on|off> | theme <name> | agents <default|name|off> | "
    "model [<provider>/]<model> [effort] | reset | list"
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
        "progress_every",
        "progress_every",
        validate_progress_every,
        "an integer call count",
        "between 0 and 1,000 calls",
        "Usage: /settings progress <n> (0 disables updates)",
        lambda v: (
            f"Saved. progress_every = {v} ({'off' if v == 0 else f'every {v} ipython calls'}). Applies from your next message."
        ),
    ),
    "reserve": _IntSettingSpec(
        "compact_reserve_tokens",
        "compact_reserve_tokens",
        validate_tokens,
        "an integer token count",
        "between 256 and 10,000,000 tokens",
        "Usage: /settings reserve <tokens> | /settings keep <tokens>",
        lambda v: f"Saved. reserve_tokens = {v:,}. Applies from your next message.",
    ),
    "keep": _IntSettingSpec(
        "keep_recent_tokens",
        "keep_recent_tokens",
        validate_tokens,
        "an integer token count",
        "between 256 and 10,000,000 tokens",
        "Usage: /settings reserve <tokens> | /settings keep <tokens>",
        lambda v: f"Saved. keep_recent_tokens = {v:,}. Applies from your next message.",
    ),
}

_BOOL_SETTINGS: dict[str, tuple[str, str | None]] = {
    "notifications": ("notifications", "notifications"),
    "no_reply": ("no_reply_enabled", None),
}


def _rebuild_system_prompt(rt: AgentRuntime) -> None:
    rebuild_fn = getattr(rt, "rebuild_system_prompt", None)
    if callable(rebuild_fn):
        rebuild_fn()
        return
    cwd = getattr(rt, "cwd", None)
    if cwd is not None:
        rt.system_prompt = build_system_prompt(
            cwd,
            headless=bool(getattr(rt, "headless", False)),
            meter=bool(getattr(rt, "meter", True)),
            scratch_dir=getattr(rt, "scratch_dir", None),
            no_reply_enabled=load_settings().no_reply_enabled,
        )


def _default_model_display(cfg: dict[str, str]) -> str:
    """One-line rendering of the stored default triple, e.g. ``openai / gpt-4.1 \u00b7 medium``."""
    if cfg.get("provider") and cfg.get("model"):
        effort = cfg.get("effort")
        return f"{cfg['provider']} / {cfg['model']}" + (f" \u00b7 {effort}" if effort else "")
    return "(auto)"


def apply_settings_default_model(
    rt: AgentRuntime,
    provider: str,
    model: str | None = None,
    effort: str | None = None,
) -> CommandResult:
    """Write the whole default (provider, model, effort) for NEW sessions atomically.

    The triple is one setting because its parts depend on each other: the model
    must belong to the provider and the effort must be supported by the model.
    Missing pieces resolve from the provider catalog / the stored default for
    the same provider; an unsupported effort falls back to the model's own
    default with a note. The active session is never modified.
    """
    from quartz.providers.registry import (
        PROVIDERS,
        load_model_config,
        policy_efforts,
        resolve_effort,
        save_model_config,
    )

    name = (provider or "").strip().lower()
    spec = PROVIDERS.get(name)
    if spec is None:
        return CommandResult.error(
            f"Unknown provider {provider!r}. Available: {', '.join(PROVIDERS)}.",
            body="Usage: /settings model [<provider>/]<model> [effort]",
        )
    model_name = (model or "").strip() or spec.default_model
    cfg = load_model_config()
    levels = policy_efforts(name, model_name)
    requested = (effort or "").strip().lower()
    note = ""
    if requested and levels and requested not in levels:
        resolved = resolve_effort(name, model_name)
        note = f" Effort '{requested}' is not supported by {name}/{model_name}; using '{resolved}'."
        requested = resolved
    if not requested:
        stored_effort = cfg.get("effort") if cfg.get("provider") == name else None
        requested = (
            stored_effort
            if stored_effort and (not levels or stored_effort in levels)
            else resolve_effort(name, model_name)
        )
    save_model_config(name, model_name, requested)
    return CommandResult.text(
        f"Saved. Default model = {name} / {model_name} \u00b7 {requested}.{note} "
        f"Applies to new sessions; current session stays on "
        f"{getattr(rt, 'provider_name', '?')} / {getattr(rt, 'model', '?')} (effort {getattr(rt, 'effort', '?')})."
    )


def _format_settings_overview(current: Settings, cfg_path: str) -> str:
    from quartz.providers.registry import load_model_config

    _cfg = load_model_config()
    return (
        "Session & UI:\n"
        f"  reserve_tokens: {current.compact_reserve_tokens:,} (default {DEFAULT_COMPACT_RESERVE_TOKENS:,})\n"
        f"  keep_recent_tokens: {current.keep_recent_tokens:,} (default {DEFAULT_KEEP_RECENT_TOKENS:,})\n"
        f"  progress_every: {current.progress_every} (default {DEFAULT_PROGRESS_EVERY}, 0 disables; off in -p)\n"
        f"  notifications: {'on' if current.notifications else 'off'} (default on)\n"
        f"  no_reply: {'on' if current.no_reply_enabled else 'off'} (default off; suppresses background-wake emails)\n"
        f"  agents_profile: {current.agents_profile} (default {DEFAULT_AGENTS_PROFILE}; available: {', '.join(list_global_agents_profiles())})\n"
        f"\nDefaults for new sessions:\n"
        f"  default_model: {_default_model_display(_cfg)} (see /settings model)\n\n"
        f"Stored in {cfg_path}\n\n{_SETTINGS_USAGE}"
    )


@COMMAND_REGISTRY.register(
    "/settings",
    "Show or update user preferences (stored in ~/.quartz/config.json)",
    usage="[reserve|keep|progress|notifications|no_reply|model|reset|list]",
    immediate=True,
    arg_completions=(
        ("list", "Show current settings"),
        ("reserve", "Compact reserve tokens"),
        ("keep", "Recent tokens to keep"),
        ("progress", "Progress update interval"),
        ("notifications", "Toggle desktop notifications"),
        ("no_reply", "Toggle NO_REPLY wake suppression (default off)"),
        ("model", "Set default provider/model"),
        ("reset", "Reset settings to defaults"),
    ),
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
        for attr in ("compact_reserve_tokens", "keep_recent_tokens", "progress_every", "notifications"):
            setattr(rt, attr, getattr(defaults, attr))
        _rebuild_system_prompt(rt)
        return CommandResult.text(
            f"Reset all settings to defaults (reserve_tokens={defaults.compact_reserve_tokens:,})."
        )

    if parts[0] == "model":
        from quartz.providers.registry import load_model_config

        cfg = load_model_config()
        value = parts[1].strip() if len(parts) == 2 else ""
        if not value:
            return CommandResult.text(
                f"Default model for new sessions: {_default_model_display(cfg)}\n"
                f"Usage: /settings model [<provider>/]<model> [effort]",
                title="Settings",
            )
        from quartz.core.commands.model_cmds import resolve_model_arg

        guess = cfg.get("provider") or getattr(rt, "provider_name", "")
        provider, model_name, effort = resolve_model_arg(value, guess)
        return apply_settings_default_model(rt, provider, model_name, effort)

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
        save_settings(dataclasses.replace(stored_settings, **{spec.field: value}))
        if spec.rt_attr is not None:
            setattr(rt, spec.rt_attr, value)
        return CommandResult.text(spec.format_saved(value))

    if len(parts) == 2 and parts[0] == "theme":
        # The terminal validates names for live preview; here any label is stored
        # and an unknown one simply falls back to the default at next startup.
        name = parts[1].strip()
        if not name:
            return CommandResult.error("Theme name cannot be empty.", body="Usage: /theme [name]")
        save_settings(dataclasses.replace(stored_settings, theme=name))
        return CommandResult.text(f"Saved. theme = {name}.")

    if len(parts) == 2 and parts[0] == "agents":
        name = parts[1].strip()
        available = list_global_agents_profiles()
        if not name or name not in available:
            return CommandResult.error(
                f"Unknown agents profile {name!r}. Available: {', '.join(available)}.",
                body="Usage: /settings agents <default|name|off>",
            )
        save_settings(dataclasses.replace(stored_settings, agents_profile=name))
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
        save_settings(dataclasses.replace(stored_settings, **{field_name: enabled}))
        if rt_attr is not None:
            setattr(rt, rt_attr, enabled)
        if field_name == "no_reply_enabled":
            _rebuild_system_prompt(rt)
            return CommandResult.text(
                f"Saved. no_reply = {'on' if enabled else 'off'}. Applies from your next message."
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
