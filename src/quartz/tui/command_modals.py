"""Interactive terminal workflows for slash commands (/model, /continue, /settings, /jobs, /mcp).

Every handler here is async and runs inside a Textual worker, so a screen is one
``await dock.ask(screen)`` -- no threads, no blocking bridge. Handlers that only
print take the same shape; the sync front end (line REPL, tests) wraps the whole
dispatch in `asyncio.run` once, at the boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable
from pathlib import Path

from rich.markup import escape
from rich.text import Text

from quartz import herdr
from quartz.core.commands import (
    COMMAND_REGISTRY,
    CommandHandler,
    CommandResult,
    SlashCommand,
    cmd_jobs,
    cmd_mcp,
    cmd_settings,
)
from quartz.core.images import load_image_file
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.errors import CredentialError, EndpointConfigError
from quartz.providers.registry import (
    PROVIDERS,
    discover_models,
    resolve_context_tokens,
    save_model_config,
)
from quartz.providers.selection import _provider_ready, _provider_status_label, build_provider
from quartz.tui.command_render import (
    _RENDERERS,
    _render_jobs,
    _render_settings,
    render_command_result,
)
from quartz.tui.images import show_image_preview
from quartz.tui.modals import (
    _ask,
    _pick_model_and_effort,
    _pick_option,
    _pick_searchable_option,
    _pick_theme,
)
from quartz.tui.provider_setup import _login_provider, _logout_provider
from quartz.tui.render import (
    _active_printer,
    _format_turn_footer,
    _short_path,
    console_print,
    dock_status,
    get_active_dock,
)
from quartz.tui.replay import _areplay_session


async def _run_core_handler(
    name: str,
    fallback: CommandHandler,
    rt: AgentRuntime,
    arg: str,
) -> CommandResult | None:
    cmd = COMMAND_REGISTRY.get(name)
    handler = (cmd.handler if cmd is not None else None) or fallback
    result = handler(rt, arg)
    if inspect.isawaitable(result):
        result = await result
    return result if isinstance(result, CommandResult) else None


async def _discover_models_for_provider(picked_provider: str) -> list[str]:
    pspec = PROVIDERS[picked_provider]
    if pspec.backend == "openai":
        with dock_status(f"[dim]Discovering models from {picked_provider}...[/dim]"):
            models, err = await asyncio.to_thread(discover_models, picked_provider)
        if err:
            console_print(
                f"[yellow]Model discovery warning ({escape(err)}); showing fallback/custom options.[/yellow]"
            )
    else:
        models, _ = await asyncio.to_thread(discover_models, picked_provider)
    return list(models)


async def _pick_model_for_provider(rt: AgentRuntime, picked_provider: str) -> tuple[str, str] | None:
    from quartz.providers.registry import policy_efforts, resolve_effort

    pspec = PROVIDERS[picked_provider]
    models = await _discover_models_for_provider(picked_provider)

    def _efforts_for(model_name: str) -> list[str]:
        return policy_efforts(picked_provider, model_name) or list(pspec.efforts)

    def _default_effort_for(model_name: str) -> str:
        if picked_provider == rt.provider_name and model_name == rt.model:
            return rt.effort
        return resolve_effort(picked_provider, model_name)

    return await _pick_model_and_effort(
        f"Model ({pspec.label})",
        models,
        efforts_for=_efforts_for,
        default_effort_for=_default_effort_for,
        current_model=rt.model if picked_provider == rt.provider_name else None,
        allow_custom=(pspec.backend == "openai"),
    )


def _apply_picked_model(
    rt: AgentRuntime, picked_provider: str, picked_model: str, picked_effort: str
) -> None:
    old_client = rt.client
    try:
        rt.client, rt.provider_name, rt.model, rt.effort = build_provider(
            provider=picked_provider,
            model_override=picked_model,
            effort_override=picked_effort,
        )
    except (CredentialError, EndpointConfigError) as exc:
        console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return
    if old_client is not None and old_client is not rt.client:
        close_fn = getattr(old_client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
    save_model_config(rt.provider_name, rt.model, rt.effort)
    rt.max_context_tokens = resolve_context_tokens(rt.provider_name, rt.model, rt.client)
    console_print(
        f"[green]Switched to [bold]{rt.provider_name}[/bold] / [bold]{rt.model}[/bold] "
        f"(effort: [bold]{rt.effort}[/bold])[/green]"
    )


async def _terminal_model(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    if trimmed:
        from quartz.core.commands import apply_model_switch, resolve_model_arg

        provider, model, effort = resolve_model_arg(trimmed, rt.provider_name)
        ok, msg = apply_model_switch(rt, provider, model, effort)
        console_print(f"[green]{escape(msg)}[/green]" if ok else f"[red]Error: {escape(msg)}[/red]")
        return

    ready_providers = [pname for pname in PROVIDERS if _provider_ready(pname)]
    if len(ready_providers) == 1:
        picked_provider: str | None = ready_providers[0]
    else:
        provider_opts = [
            (pname, f"{pspec.label} ({_provider_status_label(pname)})")
            for pname, pspec in PROVIDERS.items()
        ]
        picked_provider = await _pick_option("Provider", provider_opts, current=rt.provider_name)
    if not picked_provider:
        console_print("[dim]Cancelled.[/dim]")
        return
    if not _provider_ready(picked_provider):
        console_print(
            f"[yellow]Provider '{escape(picked_provider)}' is not configured yet. "
            f"Run /login {escape(picked_provider)} first.[/yellow]"
        )
        return

    picked = await _pick_model_for_provider(rt, picked_provider)
    if not picked:
        console_print("[dim]Cancelled.[/dim]")
        return
    picked_model, picked_effort = picked
    _apply_picked_model(rt, picked_provider, picked_model, picked_effort)


async def _terminal_theme(rt: AgentRuntime, arg: str) -> None:
    from quartz.tui.palette import THEME_NAMES, theme_names, uses_terminal_palette
    from quartz.tui.textual_support import theme_name

    dock = get_active_dock()
    requested = arg.strip()
    if requested == "list":
        console_print(f"[bold]Themes[/bold] {', '.join(theme_names())}")
        return
    if requested:
        if requested not in THEME_NAMES:
            console_print(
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
            console_print("[dim]Cancelled.[/dim]")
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
    console_print(f"[dim]Theme {escape(chosen)} {note}.[/dim]")


async def _terminal_continue(rt: AgentRuntime, arg: str) -> None:
    if arg:
        resolved = Session.resolve_resume_target(arg, rt.cwd)
        if not resolved:
            console_print(
                f"[red]No session found matching '{escape(arg)}' in {escape(_short_path(rt.cwd))}.[/red]"
            )
            return
        chosen_id = resolved
    else:
        sessions_list = Session.list_for_cwd(rt.cwd)
        if not sessions_list:
            console_print(f"[dim]No saved sessions found for {escape(_short_path(rt.cwd))}.[/dim]")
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
            console_print("[dim]Cancelled.[/dim]")
            return

    if chosen_id == rt.active_session.id:
        console_print(f"[dim]Already on session {rt.active_session.id}.[/dim]")
        return
    try:
        new_session, new_messages = Session.load(chosen_id)
    except FileNotFoundError as exc:
        console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return

    rt.active_session = new_session
    herdr.session_changed(new_session.id)
    rt.messages = new_messages
    rt.cell_history.clear()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    await asyncio.to_thread(rt.kernel.restart)
    rt.usage_stats = TurnUsage.from_dict(rt.active_session.last_usage)
    console_print(f"\n[bold cyan]Switched to session {rt.active_session.id}[/bold cyan]")
    await _areplay_session(
        rt.messages,
        rt.cell_history,
        verbose=rt.verbose,
        cell_meta=getattr(rt.active_session, "cell_meta", None),
        steering_indices=getattr(rt.active_session, "steering_indices", None),
    )
    if rt.usage_stats.prompt_tokens > 0:
        _active_printer().block(
            Text(_format_turn_footer(rt.usage_stats, rt.max_context_tokens), style="dim")
        )


async def _terminal_settings(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    dock = get_active_dock()
    if not trimmed and not getattr(rt, "headless", True) and dock is not None and getattr(dock, "is_running", False):
        from quartz.tui.settings_screen import SettingsScreen

        await _ask(SettingsScreen(rt))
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

    await _ask(ActivityScreen(rt))
    dock._refresh_bg_count()


async def _terminal_mcp(rt: AgentRuntime, arg: str) -> None:
    """Open the MCP server screen, or print the list when there is no dock."""
    dock = get_active_dock()
    if not arg.strip() and not getattr(rt, "headless", True) and dock is not None and getattr(dock, "is_running", False):
        from quartz.tui.mcp_screen import McpScreen

        await _ask(McpScreen(rt))
        return
    result = await _run_core_handler("/mcp", cmd_mcp, rt, arg.strip())
    if result is not None:
        from quartz.tui.command_render import _render_mcp

        _render_mcp(rt, result)


async def _terminal_login(rt: AgentRuntime, arg: str) -> None:
    del rt
    logged = await _login_provider(arg or None)
    if logged:
        console_print(f"[dim]Run /model to select a model from {escape(logged)}.[/dim]")


async def _terminal_logout(rt: AgentRuntime, arg: str) -> None:
    del rt
    await _logout_provider(arg or None)


async def _terminal_image(rt: AgentRuntime, arg: str) -> None:
    if not arg:
        if not rt.pending_images:
            console_print("[dim]No images queued. Use /image <path> or @image_path.[/dim]")
            return
        names = ", ".join(img.label for img in rt.pending_images)
        console_print(f"[cyan]Queued ({len(rt.pending_images)}):[/cyan] {escape(names)}")
        return
    if arg == "clear":
        rt.pending_images.clear()
        console_print("[dim]Cleared queued images.[/dim]")
        return
    img_path = Path(arg).expanduser()
    if not img_path.is_absolute():
        img_path = rt.cwd / img_path
    try:
        img = load_image_file(img_path)
    except (FileNotFoundError, ValueError) as exc:
        console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return
    rt.pending_images.append(img)
    console_print(
        f"[green]Attached [bold]{escape(img.label)}[/bold] "
        f"([cyan]{escape(img.mime_type)}[/cyan]); "
        f"{len(rt.pending_images)} image(s) queued for next message.[/green]"
    )
    show_image_preview(img)


async def _terminal_session(rt: AgentRuntime, arg: str) -> None:
    del arg
    session_name = getattr(rt.active_session, "name", None)
    name_line = f"Name:       [bold]{escape(session_name)}[/bold]\n" if session_name else ""
    console_print(
        f"Session ID: [bold]{escape(rt.active_session.id)}[/bold]\n"
        f"{name_line}"
        f"Log:        {escape(_short_path(rt.active_session.jsonl_path))}"
    )


TerminalHandler = Callable[[AgentRuntime, str], Awaitable[None]]

#: Commands the terminal runs itself. The registry only carries their metadata.
_TERMINAL_HANDLERS: dict[str, TerminalHandler] = {
    "/login": _terminal_login,
    "/logout": _terminal_logout,
    "/model": _terminal_model,
    "/theme": _terminal_theme,
    "/settings": _terminal_settings,
    "/mcp": _terminal_mcp,
    "/jobs": _terminal_jobs,
    "/continue": _terminal_continue,
    "/image": _terminal_image,
    "/session": _terminal_session,
}


def _parse_slash_command(user_input: str) -> tuple[SlashCommand, str] | None:
    trimmed = user_input.strip()
    if not trimmed.startswith("/"):
        return None
    cmd = COMMAND_REGISTRY.lookup(trimmed)
    if cmd is None:
        return None
    parts = trimmed.split(maxsplit=1)
    return cmd, (parts[1].strip() if len(parts) > 1 else "")


def _draw_result(rt: AgentRuntime, cmd_name: str, result: object) -> None:
    if isinstance(result, CommandResult):
        renderer = _RENDERERS.get(cmd_name)
        if renderer is not None:
            renderer(rt, result)
        else:
            render_command_result(result)


async def _handle_slash_command_async(rt: AgentRuntime, user_input: str) -> bool | None:
    """Run the slash command a line invokes. ``None`` means "not a command"."""
    parsed = _parse_slash_command(user_input)
    if parsed is None:
        return None
    cmd, arg = parsed
    if (terminal := _TERMINAL_HANDLERS.get(cmd.name)) is not None:
        await terminal(rt, arg)
        return bool(cmd.exits)
    if cmd.handler is None:
        console_print(f"[yellow]{cmd.name} only runs in the terminal.[/yellow]")
        return bool(cmd.exits)
    raw = cmd.handler(rt, arg)
    _draw_result(rt, cmd.name, await raw if inspect.isawaitable(raw) else raw)
    return bool(cmd.exits)


def _handle_slash_command(rt: AgentRuntime, user_input: str) -> bool | None:
    """Blocking front end: one `asyncio.run` at the boundary, for callers with no loop."""
    return asyncio.run(_handle_slash_command_async(rt, user_input))
