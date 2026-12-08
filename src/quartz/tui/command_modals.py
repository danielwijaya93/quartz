"""Interactive terminal workflows for slash commands (/model, /continue, /settings, /jobs, /mcp).

Every handler here is async and runs inside a Textual worker, so a screen is one
``await dock.ask(screen)`` -- no threads, no blocking bridge. Handlers that only
print take the same shape; the sync front end (line REPL, tests) wraps the whole
dispatch in `asyncio.run` once, at the boundary.
"""

from __future__ import annotations

import contextlib
import inspect
from typing import Any

from rich.markup import escape
from rich.text import Text

from quartz.core.commands import (
    COMMAND_REGISTRY,
    CommandHandler,
    CommandResult,
    cmd_jobs,
    cmd_mcp,
    cmd_settings,
)
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.errors import CredentialError, EndpointConfigError
from quartz.providers.registry import PROVIDERS
from quartz.tui.command_render import _render_jobs, _render_settings
from quartz.tui.modals import _pick_option, _pick_searchable_option, _pick_theme
from quartz.tui.render import _format_turn_footer, _short_path, get_active_dock
from quartz.tui.replay import _replay_session


def _cmds() -> Any:
    import quartz.tui.commands as cmds

    return cmds


async def _run_core_handler(
    name: str,
    fallback: CommandHandler,
    rt: AgentRuntime,
    arg: str,
) -> CommandResult | None:
    cmd = COMMAND_REGISTRY.get(name)
    handler = cmd.handler if cmd is not None else fallback
    result = handler(rt, arg)
    if inspect.isawaitable(result):
        result = await result
    return result if isinstance(result, CommandResult) else None


async def _pick_model_for_provider(rt: AgentRuntime, picked_provider: str) -> str | None:
    c = _cmds()
    pspec = PROVIDERS[picked_provider]
    if pspec.backend == "openai":
        with c.dock_status(f"[dim]Discovering models from {picked_provider}...[/dim]"):
            models, err = c.discover_models(picked_provider)
        if err:
            c.console_print(
                f"[yellow]Model discovery warning ({escape(err)}); showing fallback/custom options.[/yellow]"
            )
    else:
        models, _ = c.discover_models(picked_provider)

    if pspec.backend == "openai" or len(models) > 10:
        return await _pick_searchable_option(
            "Model",
            [(m, m) for m in models],
            current=rt.model if picked_provider == rt.provider_name else None,
            allow_custom=(pspec.backend == "openai"),
        )
    if len(models) > 1:
        return await _pick_option("Model", [(m, m) for m in models], current=rt.model)
    return models[0]


def _apply_picked_model(
    rt: AgentRuntime, picked_provider: str, picked_model: str, picked_effort: str
) -> None:
    c = _cmds()
    old_client = rt.client
    try:
        rt.client, rt.provider_name, rt.model, rt.effort = c.build_provider(
            provider=picked_provider,
            model_override=picked_model,
            effort_override=picked_effort,
        )
    except (CredentialError, EndpointConfigError) as exc:
        c.console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return
    if old_client is not None and old_client is not rt.client:
        close_fn = getattr(old_client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
    c.save_model_config(rt.provider_name, rt.model, rt.effort)
    rt.max_context_tokens = c.resolve_context_tokens(rt.provider_name, rt.model, rt.client)
    c.console_print(
        f"[green]Switched to [bold]{rt.provider_name}[/bold] / [bold]{rt.model}[/bold] "
        f"(effort: [bold]{rt.effort}[/bold])[/green]"
    )


async def _terminal_model(rt: AgentRuntime, arg: str) -> None:
    c = _cmds()
    trimmed = arg.strip()
    if trimmed:
        from quartz.core.commands import apply_model_switch, resolve_model_arg

        provider, model, effort = resolve_model_arg(trimmed, rt.provider_name)
        ok, msg = apply_model_switch(rt, provider, model, effort)
        c.console_print(f"[green]{escape(msg)}[/green]" if ok else f"[red]Error: {escape(msg)}[/red]")
        return

    provider_opts = [
        (pname, f"{pspec.label} ({c._provider_status_label(pname)})")
        for pname, pspec in PROVIDERS.items()
    ]
    picked_provider = await _pick_option("Provider", provider_opts, current=rt.provider_name)
    if not picked_provider:
        c.console_print("[dim]Cancelled.[/dim]")
        return
    if not c._provider_ready(picked_provider):
        c.console_print(
            f"[yellow]Provider '{escape(picked_provider)}' is not configured yet. "
            f"Run /login {escape(picked_provider)} first.[/yellow]"
        )
        return

    picked_model = await _pick_model_for_provider(rt, picked_provider)
    if not picked_model:
        c.console_print("[dim]Cancelled.[/dim]")
        return

    from quartz.providers.registry import policy_efforts, resolve_effort

    pspec = PROVIDERS[picked_provider]
    effort_choices = policy_efforts(picked_provider, picked_model) or list(pspec.efforts)
    default_effort = (
        rt.effort if picked_provider == rt.provider_name else resolve_effort(picked_provider, picked_model)
    )
    picked_effort = await _pick_option(
        f"Reasoning Effort ({picked_model})", [(e, e) for e in effort_choices], current=default_effort
    )
    if not picked_effort:
        c.console_print("[dim]Cancelled.[/dim]")
        return
    _apply_picked_model(rt, picked_provider, picked_model, picked_effort)


async def _terminal_theme(rt: AgentRuntime, arg: str) -> None:
    c = _cmds()
    from quartz.tui.palette import THEME_NAMES, theme_names, uses_terminal_palette
    from quartz.tui.textual_support import theme_name

    dock = get_active_dock()
    requested = arg.strip()
    if requested == "list":
        c.console_print(f"[bold]Themes[/bold] {', '.join(theme_names())}")
        return
    if requested:
        if requested not in THEME_NAMES:
            c.console_print(
                f"[red]Unknown theme '{escape(requested)}'.[/red] "
                f"Available: {escape(', '.join(theme_names()))}"
            )
            return
        if dock is not None and hasattr(dock, "apply_theme"):
            dock.apply_theme(requested)
        chosen = requested
    else:
        # No argument means "show me": the picker previews as it moves.
        chosen = await _pick_theme(getattr(dock, "theme", None) or theme_name())
        if not chosen:
            c.console_print("[dim]Cancelled.[/dim]")
            return
        if dock is not None and hasattr(dock, "apply_theme"):
            dock.apply_theme(chosen)

    result = await _run_core_handler("/settings", cmd_settings, rt, f"theme {chosen}")
    if result is not None:
        _render_settings(rt, result)
    note = (
        "uses your terminal's palette"
        if uses_terminal_palette(chosen)
        else "brings its own accents; the background stays your terminal's"
    )
    c.console_print(f"[dim]Theme {escape(chosen)} {note}.[/dim]")


async def _terminal_continue(rt: AgentRuntime, arg: str) -> None:
    c = _cmds()
    if arg:
        resolved = Session.resolve_resume_target(arg, rt.cwd)
        if not resolved:
            c.console.print(
                f"[red]No session found matching '{escape(arg)}' in {escape(_short_path(rt.cwd))}.[/red]"
            )
            return
        chosen_id = resolved
    else:
        sessions_list = Session.list_for_cwd(rt.cwd)
        if not sessions_list:
            c.console.print(f"[dim]No saved sessions found for {escape(_short_path(rt.cwd))}.[/dim]")
            return
        session_opts = [
            (
                item["id"],
                f"{item['name'] + ' (' + item['id'] + ')' if item.get('name') else item['id']}"
                f" | {item['updated_at']} | {item['message_count']} msgs"
                f"{' (current)' if item['id'] == rt.active_session.id else ''}"
                f"{' — ' + item['preview'] if item['preview'] else ''}",
            )
            for item in sessions_list
        ]
        chosen_id = await _pick_searchable_option(
            "Select a session", session_opts, current=rt.active_session.id, allow_custom=False
        )
        if not chosen_id:
            c.console.print("[dim]Cancelled.[/dim]")
            return

    if chosen_id == rt.active_session.id:
        c.console.print(f"[dim]Already on session {rt.active_session.id}.[/dim]")
        return
    try:
        new_session, new_messages = Session.load(chosen_id)
    except FileNotFoundError as exc:
        c.console.print(f"[red]Error: {escape(str(exc))}[/red]")
        return

    rt.active_session = new_session
    rt.messages = new_messages
    rt.cell_history.clear()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    rt.kernel.restart()
    rt.usage_stats = TurnUsage.from_dict(rt.active_session.last_usage)
    c.console_print(f"\n[bold cyan]Switched to session {rt.active_session.id}[/bold cyan]")
    _replay_session(
        rt.messages,
        rt.cell_history,
        verbose=rt.verbose,
        cell_meta=getattr(rt.active_session, "cell_meta", None),
        steering_indices=getattr(rt.active_session, "steering_indices", None),
    )
    if rt.usage_stats.prompt_tokens > 0:
        c._active_printer().block(
            Text(_format_turn_footer(rt.usage_stats, rt.max_context_tokens), style="dim")
        )


async def _terminal_settings(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    dock = get_active_dock()
    if not trimmed and not getattr(rt, "headless", True) and dock is not None and getattr(dock, "is_running", False):
        from quartz.tui.settings_screen import SettingsScreen

        await dock.ask(SettingsScreen(rt))
        return
    result = await _run_core_handler("/settings", cmd_settings, rt, trimmed)
    if result is not None:
        _render_settings(rt, result)


async def _terminal_jobs(rt: AgentRuntime, arg: str) -> None:
    """Open the live activity dashboard, or print the snapshot when there is no dock."""
    dock = get_active_dock()
    if dock is None or getattr(rt, "headless", True) or not getattr(dock, "is_running", False):
        result = await _run_core_handler("/jobs", cmd_jobs, rt, arg)
        if result is not None:
            _render_jobs(rt, result)
        return
    from quartz.tui.activity_screen import ActivityScreen

    await dock.ask(ActivityScreen(rt))
    dock._refresh_bg_count()


async def _terminal_mcp(rt: AgentRuntime, arg: str) -> None:
    """Open the MCP server screen, or print the list when there is no dock."""
    dock = get_active_dock()
    if not arg.strip() and not getattr(rt, "headless", True) and dock is not None and getattr(dock, "is_running", False):
        from quartz.tui.mcp_screen import McpScreen

        await dock.ask(McpScreen(rt))
        return
    result = await _run_core_handler("/mcp", cmd_mcp, rt, arg.strip())
    if result is not None:
        from quartz.tui.command_render import _render_mcp

        _render_mcp(rt, result)
