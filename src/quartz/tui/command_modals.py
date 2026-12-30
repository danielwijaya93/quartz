"""Interactive terminal workflows for slash commands (/model, /continue, /settings, /jobs, /mcp).

Every handler here is async and runs inside a Textual worker, so a screen is one
``await dock.ask(screen)`` -- no threads, no blocking bridge. Handlers that only
print take the same shape; the sync front end (line REPL, tests) wraps the whole
dispatch in `asyncio.run` once, at the boundary.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from rich.markup import escape

from quartz.core.commands import (
    COMMAND_REGISTRY,
    CommandHandler,
    CommandResult,
    SlashCommand,
    apply_effort_switch,
    apply_model_switch,
    apply_settings_default_model,
    cmd_jobs,
    cmd_mcp,
    cmd_settings,
    resolve_model_arg,
    switch_session,
)
from quartz.core.images import load_media_file
from quartz.core.providers_service import (
    PROVIDERS,
    check_media_support,
    discover_models,
    is_provider_ready,
    load_model_config,
    policy_efforts,
    provider_status_label,
    resolve_effort,
)
from quartz.core.runtime import AgentRuntime
from quartz.core.session import ORIGIN_CLI, Session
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
    _short_path,
    bypass_command_output_capture,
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
            console_print(f"[yellow]Model discovery warning ({escape(err)}); showing fallback/custom options.[/yellow]")
    else:
        models, _ = await asyncio.to_thread(discover_models, picked_provider)
    return list(models)


async def _pick_model_for_provider(
    rt: AgentRuntime,
    picked_provider: str,
    *,
    current: tuple[str, str, str] | None = None,
    allow_custom: bool | None = None,
) -> tuple[str, str] | None:
    """Discover *picked_provider*'s models and pick a model + effort.

    ``current`` is the (provider, model, effort) triple to preselect when the
    picked provider matches it (the session's triple for ``/model``, the
    stored default for Settings). ``allow_custom=None`` keeps the historical
    behavior (custom entry for openai-backend providers); an empty discovered
    list always re-enables it so the picker cannot dead-end.
    """
    del rt  # preselection comes from ``current``; kept for caller symmetry
    pspec = PROVIDERS[picked_provider]
    models = await _discover_models_for_provider(picked_provider)

    def _efforts_for(model_name: str) -> list[str]:
        return policy_efforts(picked_provider, model_name) or list(pspec.efforts)

    def _default_effort_for(model_name: str) -> str:
        if current is not None and picked_provider == current[0] and model_name == current[1]:
            return current[2]
        return resolve_effort(picked_provider, model_name)

    effective_allow_custom = (pspec.backend == "openai") if allow_custom is None else allow_custom
    return await _pick_model_and_effort(
        f"Model ({pspec.label})",
        models,
        efforts_for=_efforts_for,
        default_effort_for=_default_effort_for,
        current_model=current[1] if current is not None and picked_provider == current[0] else None,
        allow_custom=effective_allow_custom or not models,
    )


def _apply_picked_model(rt: AgentRuntime, picked_provider: str, picked_model: str, picked_effort: str) -> None:
    ok, msg = apply_model_switch(rt, picked_provider, picked_model, picked_effort)
    if not ok:
        console_print(f"[red]Error: {escape(msg)}[/red]")
        return
    console_print(
        f"[green]Switched to [bold]{rt.provider_name}[/bold] / [bold]{rt.model}[/bold] "
        f"(effort: [bold]{rt.effort}[/bold])[/green]"
    )


async def _terminal_model(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    if trimmed:
        provider, model, effort = resolve_model_arg(trimmed, rt.provider_name)
        ok, msg = apply_model_switch(rt, provider, model, effort)
        console_print(f"[green]{escape(msg)}[/green]" if ok else f"[red]Error: {escape(msg)}[/red]")
        return

    ready_providers = [pname for pname in PROVIDERS if is_provider_ready(pname)]
    if len(ready_providers) == 1:
        picked_provider: str | None = ready_providers[0]
    else:
        provider_opts = [(pname, pspec.label, provider_status_label(pname)) for pname, pspec in PROVIDERS.items()]
        picked_provider = await _pick_option("Provider", provider_opts, current=rt.provider_name)
    if not picked_provider:
        console_print("[dim]Cancelled.[/dim]")
        return
    if not is_provider_ready(picked_provider):
        console_print(
            f"[yellow]Provider '{escape(picked_provider)}' is not configured yet. "
            f"Run /login {escape(picked_provider)} first.[/yellow]"
        )
        return

    picked = await _pick_model_for_provider(
        rt,
        picked_provider,
        current=(rt.provider_name, rt.model, rt.effort),
    )
    if not picked:
        console_print("[dim]Cancelled.[/dim]")
        return
    picked_model, picked_effort = picked
    _apply_picked_model(rt, picked_provider, picked_model, picked_effort)


async def _terminal_effort(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    if trimmed:
        ok, msg = apply_effort_switch(rt, trimmed)
        console_print(f"[green]{escape(msg)}[/green]" if ok else f"[red]Error: {escape(msg)}[/red]")
        return
    levels = policy_efforts(rt.provider_name, rt.model)
    if not levels:
        console_print("[yellow]This provider exposes no effort levels.[/yellow]")
        return
    picked = await _pick_option(
        "Effort",
        [(lvl, lvl, "current" if lvl == rt.effort else "") for lvl in levels],
        current=rt.effort,
    )
    if not picked:
        console_print("[dim]Cancelled.[/dim]")
        return
    ok, msg = apply_effort_switch(rt, picked)
    console_print(f"[green]{escape(msg)}[/green]" if ok else f"[red]Error: {escape(msg)}[/red]")


async def _terminal_theme(rt: AgentRuntime, arg: str) -> None:
    from quartz.tui.native_terminal import theme_name
    from quartz.tui.palette import THEME_NAMES, theme_names, uses_terminal_palette

    dock = get_active_dock()
    available = theme_names()
    requested = arg.strip()
    if requested == "list":
        console_print(f"[bold]Themes[/bold] {', '.join(available)}")
        return
    if requested:
        if requested not in THEME_NAMES:
            console_print(f"[red]Unknown theme '{escape(requested)}'.[/red] Available: {escape(', '.join(available))}")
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


def _relative_age(updated_ts: float, *, now_ts: float) -> str:
    """Short relative age for a session row: ``just now``, ``5m``, ``2h``, ``Yesterday``, ``3d``."""
    delta = max(0.0, now_ts - float(updated_ts))
    if delta < 10 * 60:
        return "just now"
    if delta < 60 * 60:
        return f"{int(delta // 60)}m"
    if delta < 24 * 60 * 60:
        hours = int(delta // 60 // 60)
        return "1h" if hours == 1 else f"{hours}h"
    if delta < 48 * 60 * 60:
        return "Yesterday"
    days = int(delta // 24 // 60 // 60)
    return f"{days}d" if days < 30 else f"{days // 30}mo" if days < 365 else f"{days // 365}y"


def _one_line(text: str) -> str:
    """Collapse whitespace so a prompt never breaks the one-line row layout."""
    return " ".join(str(text or "").split())


def _session_row_label(item: dict, *, current_id: str, now_ts: float) -> str:
    """Title-first picker label: name/first prompt, relative age, message count."""
    first = _one_line(str(item.get("title") or item.get("preview") or ""))
    last = _one_line(str(item.get("last_user_preview") or ""))
    headline = _one_line(str(item.get("name") or "")) or first or last or item["id"]
    age = _relative_age(float(item.get("updated_at_ts") or 0), now_ts=now_ts)
    suffix = " (current)" if item["id"] == current_id else ""
    return f"{headline} · {age} · {item['message_count']} msgs{suffix}"


def _session_detail_line(item: dict, *, current_id: str) -> str:
    """Detail for the highlighted session: id, absolute time, and last prompt if distinct."""
    first = _one_line(str(item.get("title") or item.get("preview") or ""))
    last = _one_line(str(item.get("last_user_preview") or ""))
    parts = [item["id"], _one_line(str(item.get("updated_at") or ""))]
    if item["id"] == current_id:
        parts.append("(current)")
    detail = " · ".join(parts)
    if last and last != first:
        detail += f"  Last: {last}"
    return detail


async def _terminal_continue(rt: AgentRuntime, arg: str) -> None:
    if arg:
        resolved = Session.resolve_resume_target(arg, rt.cwd)
        if not resolved:
            console_print(f"[red]No session found matching '{escape(arg)}' in {escape(_short_path(rt.cwd))}.[/red]")
            return
        chosen_id = resolved
    else:
        sessions_list = Session.list_for_cwd(rt.cwd, origins=(ORIGIN_CLI,))
        if not sessions_list:
            console_print(f"[dim]No saved sessions found for {escape(_short_path(rt.cwd))}.[/dim]")
            return
        now_ts = time.time()
        current_id = rt.active_session.id
        session_opts = [
            (item["id"], _session_row_label(item, current_id=current_id, now_ts=now_ts)) for item in sessions_list
        ]
        # Row shows the first prompt and drops the id, so the id stays searchable
        # via the option value, and the last prompt via this haystack.
        search_texts = {
            item["id"]: _one_line(str(item.get("last_user_preview") or item.get("preview") or ""))
            for item in sessions_list
        }
        details = {item["id"]: _session_detail_line(item, current_id=current_id) for item in sessions_list}
        # Preselect the newest session we are not already on (the list is newest-first).
        preselect = next((i["id"] for i in sessions_list if i["id"] != current_id), current_id)
        chosen_id = await _pick_searchable_option(
            "Select a session",
            session_opts,
            current=preselect,
            allow_custom=False,
            search_texts=search_texts,
            details=details,
        )
        if not chosen_id:
            console_print("[dim]Cancelled.[/dim]")
            return

    if chosen_id == rt.active_session.id:
        with bypass_command_output_capture():
            console_print(f"[dim]Already on session {rt.active_session.id} — replaying transcript.[/dim]")
            rt.cell_history.clear()
            await _areplay_session(
                rt.messages,
                rt.cell_history,
                verbose=rt.verbose,
            )
        return
    try:
        await switch_session(rt, chosen_id)
    except FileNotFoundError as exc:
        console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return

    with bypass_command_output_capture():
        console_print(f"\n[bold cyan]Switched to session {rt.active_session.id}[/bold cyan]")
        await _areplay_session(
            rt.messages,
            rt.cell_history,
            verbose=rt.verbose,
        )


async def _pick_default_model(rt: AgentRuntime) -> None:
    """Pick the default (provider, model, effort) for NEW sessions.

    One chained picker -- ready providers only, discovered models, per-model
    effort -- with no typing required. Preselection shows the stored default,
    falling back to the current session's triple. Writes via
    `apply_settings_default_model`; the active session is untouched.
    """
    cfg = load_model_config()
    current_provider = cfg.get("provider") or rt.provider_name
    current_model = cfg.get("model") or rt.model
    current_effort = cfg.get("effort") or rt.effort
    ready = [pname for pname in PROVIDERS if is_provider_ready(pname)]
    if not ready:
        console_print("[yellow]No provider is logged in yet. Run /login <provider> first.[/yellow]")
        return
    if len(ready) == 1:
        picked_provider: str | None = ready[0]
    else:
        picked_provider = await _pick_option(
            "Default provider",
            [(pname, PROVIDERS[pname].label, provider_status_label(pname)) for pname in ready],
            current=current_provider if current_provider in ready else None,
        )
    if not picked_provider:
        console_print("[dim]Cancelled.[/dim]")
        return
    current = (current_provider, current_model, current_effort) if picked_provider == current_provider else None
    picked = await _pick_model_for_provider(rt, picked_provider, current=current, allow_custom=False)
    if not picked:
        console_print("[dim]Cancelled.[/dim]")
        return
    picked_model, picked_effort = picked
    result = apply_settings_default_model(rt, picked_provider, picked_model, picked_effort)
    if result.kind == "error":
        console_print(f"[red]Error: {escape(result.message)}[/red]")
    else:
        console_print(f"[green]{escape(result.body)}[/green]")


async def _terminal_settings(rt: AgentRuntime, arg: str) -> None:
    trimmed = arg.strip()
    if trimmed in ("model", "default", "default_model"):
        await _pick_default_model(rt)
        return
    dock = get_active_dock()
    if not trimmed and not getattr(rt, "headless", True) and dock is not None and getattr(dock, "is_running", False):
        from quartz.tui.native_screens import DEFAULT_MODEL_SENTINEL, NativeSettingsScreen

        while True:
            result = await _ask(NativeSettingsScreen(rt))
            if result != DEFAULT_MODEL_SENTINEL:
                break
            await _pick_default_model(rt)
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
    from quartz.tui.native_screens import NativeActivityScreen

    await _ask(NativeActivityScreen(rt))
    dock._refresh_bg_count()


async def _terminal_mcp(rt: AgentRuntime, arg: str) -> None:
    """Open the MCP server screen, or print the list when there is no dock."""
    dock = get_active_dock()
    if (
        not arg.strip()
        and not getattr(rt, "headless", True)
        and dock is not None
        and getattr(dock, "is_running", False)
    ):
        from quartz.tui.native_screens import NativeMcpScreen

        await _ask(NativeMcpScreen(rt))
        return
    result = await _run_core_handler("/mcp", cmd_mcp, rt, arg.strip())
    if result is not None:
        from quartz.tui.command_render import _render_mcp

        _render_mcp(rt, result)


async def _terminal_login(rt: AgentRuntime, arg: str) -> None:
    del rt
    logged = await _login_provider(arg or None, prompt_model=False)
    if logged:
        console_print(f"[dim]Run /model to select a model from {escape(logged)}.[/dim]")


async def _terminal_logout(rt: AgentRuntime, arg: str) -> None:
    del rt
    await _logout_provider(arg or None)


async def _terminal_attach(rt: AgentRuntime, arg: str) -> None:
    if not arg:
        if not rt.pending_images:
            console_print("[dim]No attachments queued. Use /attach <path> or @media_path.[/dim]")
            return
        names = ", ".join(att.label for att in rt.pending_images)
        console_print(f"[cyan]Queued ({len(rt.pending_images)}):[/cyan] {escape(names)}")
        return
    if arg == "clear":
        rt.pending_images.clear()
        console_print("[dim]Cleared queued attachments.[/dim]")
        return
    media_path = Path(arg).expanduser()
    if not media_path.is_absolute():
        media_path = rt.cwd / media_path
    try:
        att = load_media_file(media_path)
    except (FileNotFoundError, ValueError) as exc:
        console_print(f"[red]Error: {escape(str(exc))}[/red]")
        return
    warning = check_media_support(
        getattr(rt, "provider_name", ""),
        getattr(rt, "model", ""),
        att.resolved_modality,
        att.mime_type,
    )
    if warning:
        console_print(f"[yellow]Warning: {escape(warning)}[/yellow]")
    rt.pending_images.append(att)
    console_print(
        f"[green]Attached [bold]{escape(att.label)}[/bold] "
        f"([cyan]{escape(att.mime_type)}[/cyan]); "
        f"{len(rt.pending_images)} attachment(s) queued for next message.[/green]"
    )
    if att.resolved_modality == "image":
        dock = get_active_dock()
        if dock is None or not getattr(dock, "is_turn_running", False):
            with bypass_command_output_capture():
                show_image_preview(att)


async def _terminal_session(rt: AgentRuntime, arg: str) -> None:
    del arg
    from quartz.core.scratch import session_scratch_dir

    session_name = getattr(rt.active_session, "name", None)
    name_line = f"Name:       [bold]{escape(session_name)}[/bold]\n" if session_name else ""
    sdir = getattr(rt, "scratch_dir", None) or session_scratch_dir(rt.active_session.id, create=False)
    console_print(
        f"Session ID: [bold]{escape(rt.active_session.id)}[/bold]\n"
        f"{name_line}"
        f"Log:        {escape(_short_path(rt.active_session.jsonl_path))}\n"
        f"Scratch:    {escape(_short_path(sdir))}"
    )


async def _terminal_email(rt: AgentRuntime, arg: str) -> None:
    """Bind the active session to a new outbound email thread via `quartz channel send`."""
    import shutil
    import sys

    session_id = rt.active_session.id
    session_name = getattr(rt.active_session, "name", None)
    subject = arg.strip() or (f"Continuing: {session_name}" if session_name else f"Continuing: {session_id}")
    body = (
        f"Handing off terminal session `{session_id}` to email.\n\n"
        "Reply to this email thread to continue right where we left off."
    )
    quartz_bin = shutil.which("quartz")
    cmd = ([quartz_bin] if quartz_bin else [sys.executable, "-m", "quartz"]) + [
        "channel",
        "send",
        "--subject",
        subject,
        "--body",
        body,
        "--session-id",
        session_id,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    except Exception as exc:
        console_print(f"[red]Failed to send handoff email:[/red] {escape(str(exc))}")
        return

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        console_print(f"[red]Failed to send handoff email:[/red] {escape(detail)}")
        return

    summary = stdout or f"bound to session {session_id}"
    console_print(
        f"[green]Sent handoff email[/green] ({escape(summary)}).\n"
        "[dim]Reply from email to continue — exit this terminal session (Ctrl+D or /exit) "
        "so the session lock is released.[/dim]"
    )


TerminalHandler = Callable[[AgentRuntime, str], Awaitable[None]]

#: Commands the terminal runs itself. The registry only carries their metadata.
_TERMINAL_HANDLERS: dict[str, TerminalHandler] = {
    "/login": _terminal_login,
    "/logout": _terminal_logout,
    "/model": _terminal_model,
    "/effort": _terminal_effort,
    "/theme": _terminal_theme,
    "/settings": _terminal_settings,
    "/mcp": _terminal_mcp,
    "/jobs": _terminal_jobs,
    "/continue": _terminal_continue,
    "/attach": _terminal_attach,
    "/session": _terminal_session,
    "/email": _terminal_email,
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
