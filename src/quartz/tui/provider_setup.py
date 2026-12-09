"""Interactive provider login/logout: the Rich flows behind `/login` and `quartz auth`.

Collecting a credential is a UI job — a secret prompt and a status spinner —
and both the slash command and the `auth` subcommand drive the same flow, so
it lives next to the other TUI code instead of in `cli/`. The non-interactive
half (choosing a provider, reporting its status) is `quartz.providers.selection`.
"""

from __future__ import annotations

import asyncio

from rich.markup import escape

from quartz.auth.store import auth_file_path
from quartz.providers.registry import (
    PROVIDERS,
    delete_provider_auth,
    discover_models,
    list_logged_in_providers,
    save_provider_auth,
)
from quartz.providers.selection import _provider_status_label
from quartz.tui.modals import _pick_option, _prompt_input
from quartz.tui.render import console, console_print, dock_status

__all__ = ["_login_provider", "_logout_provider", "show_auth_status"]


async def _login_provider(target_provider: str | None = None) -> str | None:
    """Interactive login flow for API-key providers."""
    if target_provider is None:
        opts = [(pname, f"{pspec.label} ({_provider_status_label(pname)})") for pname, pspec in PROVIDERS.items()]
        target_provider = await _pick_option("Log in to Provider", opts)
        if not target_provider:
            console_print("[dim]Cancelled.[/dim]")
            return None

    if target_provider not in PROVIDERS:
        console_print(
            f"[red]Unknown provider '{escape(target_provider)}'. "
            f"Available: {', '.join(PROVIDERS.keys())}[/red]"
        )
        return None

    spec = PROVIDERS[target_provider]
    api_key = await _prompt_input(f"{target_provider} API key: ", secret=True)
    if not api_key:
        console_print("[dim]Cancelled.[/dim]")
        return None

    base_url: str | None = spec.base_url or None
    if target_provider == "custom":
        entered_url = await _prompt_input("Base URL (e.g. https://api.example.com/v1): ")
        if not entered_url:
            console_print("[dim]Cancelled.[/dim]")
            return None
        base_url = entered_url

    saved_path = save_provider_auth(target_provider, api_key, base_url)
    with dock_status(f"[dim]Verifying {target_provider} & discovering models...[/dim]"):
        models, err = await asyncio.to_thread(discover_models, target_provider)
    if err:
        console_print(
            f"[yellow]Saved API key for [bold]{escape(target_provider)}[/bold] to {saved_path}, "
            f"but model discovery failed: {escape(err)}[/yellow]"
        )
    else:
        console_print(
            f"[green]Logged in to [bold]{escape(target_provider)}[/bold] (API key)![/green] "
            f"Discovered [bold]{len(models)}[/bold] model(s) (saved to {saved_path})."
        )
    return target_provider


async def _logout_provider(target_provider: str | None = None) -> bool:
    """Remove stored credentials for a provider from ~/.quartz/auth.json."""
    logged_in = list_logged_in_providers()
    if target_provider is None:
        if not logged_in:
            console_print(f"[dim]No stored provider logins found in {auth_file_path()}.[/dim]")
            return False
        opts = [
            (pname, f"{PROVIDERS[pname].label if pname in PROVIDERS else pname} (api_key)")
            for pname, atype in logged_in.items()
        ]
        target_provider = await _pick_option("Log out from Provider", opts)
        if not target_provider:
            console_print("[dim]Cancelled.[/dim]")
            return False

    removed = delete_provider_auth(target_provider)

    if removed:
        console_print(f"[green]Logged out from [bold]{escape(target_provider)}[/bold].[/green]")
    else:
        console_print(f"[dim]No stored credentials found for {escape(target_provider)}.[/dim]")
    return removed


def show_auth_status() -> None:
    """Print the api-key status of every provider (`quartz auth status`)."""
    for pname in PROVIDERS:
        console.print(f"  [cyan]{pname}[/cyan]: {_provider_status_label(pname)}")
