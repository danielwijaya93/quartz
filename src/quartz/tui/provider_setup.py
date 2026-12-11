"""Interactive provider login/logout: the Rich flows behind `/login` and `quartz auth`.

Collecting a credential is a UI job — a secret prompt and a status spinner —
and both the slash command and the `auth` subcommand drive the same flow, so
it lives next to the other TUI code instead of in `cli/`. The non-interactive
half (choosing a provider, reporting its status) is `quartz.providers.selection`.
"""

from __future__ import annotations

import asyncio

from rich.markup import escape

from quartz.core.providers_service import (
    PROVIDERS,
    auth_file_path,
    delete_provider_auth,
    discover_models,
    list_logged_in_providers,
    provider_status_label,
    save_provider_auth,
    saved_provider_base_url,
)
from quartz.tui.modals import _pick_option, _prompt_form, _prompt_input
from quartz.tui.native_modals import FormField
from quartz.tui.render import console, console_print, dock_status

__all__ = ["_login_provider", "_logout_provider", "show_auth_status"]


async def _login_provider(target_provider: str | None = None) -> str | None:
    """Interactive login flow for API-key providers."""
    if target_provider is None:
        opts = [(pname, pspec.label, provider_status_label(pname)) for pname, pspec in PROVIDERS.items()]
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
    base_url: str | None = spec.base_url or None
    if target_provider == "custom":
        values = await _prompt_form(
            f"Log in to {spec.label}",
            [
                FormField(
                    key="base_url",
                    label="Base URL",
                    placeholder="https://api.example.com/v1",
                    default=saved_provider_base_url("custom"),
                ),
                FormField(
                    key="api_key",
                    label="API key",
                    secret=True,
                ),
            ],
        )
        if not values:
            console_print("[dim]Cancelled.[/dim]")
            return None
        base_url = values["base_url"]
        api_key = values["api_key"]
    else:
        api_key = await _prompt_input("API key", title=f"Log in to {spec.label}", secret=True)
        if not api_key:
            console_print("[dim]Cancelled.[/dim]")
            return None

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
            (pname, PROVIDERS[pname].label if pname in PROVIDERS else pname, atype)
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
        console.print(f"  [cyan]{pname}[/cyan]: {provider_status_label(pname)}")
