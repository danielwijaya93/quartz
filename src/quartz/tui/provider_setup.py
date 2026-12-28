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
    load_model_config,
    policy_efforts,
    provider_status_label,
    resolve_effort,
    save_model_config,
    save_provider_auth,
    saved_provider_base_url,
)
from quartz.tui.modals import _pick_model_and_effort, _pick_option, _prompt_form, _prompt_input
from quartz.tui.native_modals import FormField
from quartz.tui.render import console, console_print, dock_status

__all__ = ["_login_provider", "_logout_provider", "_pick_and_save_default_model", "show_auth_status"]

_PROVIDER_HINTS: dict[str, str] = {
    "openrouter": "Claude, Gemini, GPT, DeepSeek via one key",
    "openai": "GPT-4.1, o3, o4-mini",
    "deepseek": "DeepSeek direct API",
    "opencode-go": "OpenCode Go subscription",
    "custom": "Ollama, vLLM, LM Studio, LiteLLM, etc.",
}


async def _pick_and_save_default_model(
    provider: str,
    *,
    discovered: list[str] | None = None,
) -> tuple[str, str] | None:
    """Prompt the user to pick a default model & effort for *provider* and save it."""
    spec = PROVIDERS[provider]
    if discovered is None:
        with dock_status(f"[dim]Discovering models from {provider}...[/dim]"):
            models, _ = await asyncio.to_thread(discover_models, provider)
        candidate_models = list(models)
    else:
        candidate_models = list(discovered)
    if not candidate_models:
        candidate_models = list(spec.models)

    saved = load_model_config()
    current_model = saved.get("model") if saved.get("provider") == provider else None
    if current_model is None:
        if spec.default_model and (not candidate_models or spec.default_model in candidate_models):
            current_model = spec.default_model
        elif candidate_models:
            current_model = candidate_models[0]

    def _efforts_for(model_name: str) -> list[str]:
        return policy_efforts(provider, model_name) or list(spec.efforts)

    def _default_effort_for(model_name: str) -> str:
        if saved.get("provider") == provider and saved.get("model") == model_name and saved.get("effort"):
            return str(saved["effort"])
        return resolve_effort(provider, model_name)

    picked = await _pick_model_and_effort(
        f"Default Model ({spec.label})",
        candidate_models,
        efforts_for=_efforts_for,
        default_effort_for=_default_effort_for,
        current_model=current_model,
        allow_custom=True,
    )
    if picked is not None:
        picked_model, picked_effort = picked
        save_model_config(provider, picked_model, picked_effort)
        console_print(
            f"[green]Default model set to [bold]{escape(provider)}[/bold] / "
            f"[bold]{escape(picked_model)}[/bold] (effort: [bold]{escape(picked_effort)}[/bold]).[/green]"
        )
        return picked
    if provider == "custom" and candidate_models and not saved.get("model"):
        fallback_model = candidate_models[0]
        fallback_effort = resolve_effort(provider, fallback_model)
        save_model_config(provider, fallback_model, fallback_effort)
        console_print(
            f"[dim]Saved default model {escape(fallback_model)} (effort: {escape(fallback_effort)}). "
            "Run /model anytime to change it.[/dim]"
        )
        return fallback_model, fallback_effort
    return None


async def _login_provider(
    target_provider: str | None = None,
    *,
    prompt_model: bool | None = None,
) -> str | None:
    """Interactive login flow for API-key providers.

    When ``prompt_model`` is ``True``, always follows login with the default
    model/effort picker. When ``None`` (the default for `quartz auth login`),
    prompts for a model on `custom` endpoints or when no default model is saved
    yet so the first turn never crashes on an unknown default model.
    """
    if target_provider is None:
        opts = [
            (
                pname,
                pspec.label,
                f"{provider_status_label(pname)} · {_PROVIDER_HINTS[pname]}"
                if pname in _PROVIDER_HINTS
                else provider_status_label(pname),
            )
            for pname, pspec in PROVIDERS.items()
        ]
        target_provider = await _pick_option("Log in to Provider", opts)
        if not target_provider:
            console_print("[dim]Cancelled.[/dim]")
            return None

    if target_provider not in PROVIDERS:
        console_print(
            f"[red]Unknown provider '{escape(target_provider)}'. Available: {', '.join(PROVIDERS.keys())}[/red]"
        )
        return None

    import os

    env_key_vars = {
        "openrouter": "OPENROUTER_API_KEY",
        "openai": "OPENAI_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "opencode-go": "OPENCODE_API_KEY",
    }
    env_var = env_key_vars.get(target_provider)
    env_key = os.getenv(env_var, "").strip() if env_var else ""

    spec = PROVIDERS[target_provider]
    already_logged_in = target_provider in list_logged_in_providers()
    if already_logged_in:
        keep_choice = await _pick_option(
            f"{spec.label} is already logged in",
            [
                ("keep", f"Keep existing {spec.label} credentials", "Continue with saved key from ~/.quartz/auth.json"),
                ("replace", "Enter a new API key", "Replace saved key in ~/.quartz/auth.json"),
            ],
            current="keep",
        )
        if not keep_choice:
            console_print("[dim]Cancelled.[/dim]")
            return None
        if keep_choice == "keep":
            saved_cfg = load_model_config()
            should_pick_model = (
                prompt_model
                if prompt_model is not None
                else (target_provider == "custom" or not saved_cfg.get("model"))
            )
            if should_pick_model:
                await _pick_and_save_default_model(target_provider)
            return target_provider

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
        api_key = None
        if env_key:
            import_choice = await _pick_option(
                f"Found {env_var} in environment",
                [
                    ("env", f"Import {env_var} into ~/.quartz/auth.json", "Save key from environment"),
                    ("paste", "Enter a different API key", "Paste key manually"),
                ],
            )
            if import_choice == "env":
                api_key = env_key
            elif not import_choice:
                console_print("[dim]Cancelled.[/dim]")
                return None
        if not api_key:
            api_key = await _prompt_input("API key", title=f"Log in to {spec.label}", secret=True)
            if not api_key:
                console_print("[dim]Cancelled.[/dim]")
                return None

    # Verify credentials before persisting so a mistyped key offers instant retry.
    with dock_status(f"[dim]Verifying {target_provider} & discovering models...[/dim]"):
        from quartz.core.providers_service import discover_models as _orig_discover_models
        from quartz.core.providers_service import discover_models_with_credentials

        if discover_models is not _orig_discover_models:
            # Respect test monkeypatches on `provider_setup.discover_models`.
            models, err = await asyncio.to_thread(discover_models, target_provider)
        else:
            models, err = await asyncio.to_thread(discover_models_with_credentials, target_provider, api_key, base_url)
    if err:
        console_print(f"[yellow]Verification for [bold]{escape(target_provider)}[/bold] failed: {escape(err)}[/yellow]")
        action = await _pick_option(
            "Verification failed",
            [
                ("save", "Save key anyway", "Keep the key and continue with preset models"),
                ("cancel", "Cancel without saving", "Re-run /login or quartz setup to retry"),
            ],
        )
        if action != "save":
            console_print("[dim]Cancelled without saving.[/dim]")
            return None
        saved_path = save_provider_auth(target_provider, api_key, base_url)
        console_print(f"[yellow]Saved API key for [bold]{escape(target_provider)}[/bold] to {saved_path}.[/yellow]")
    else:
        saved_path = save_provider_auth(target_provider, api_key, base_url)
        console_print(
            f"[green]Logged in to [bold]{escape(target_provider)}[/bold] (API key)![/green] "
            f"Discovered [bold]{len(models)}[/bold] model(s) (saved to {saved_path})."
        )
    should_pick_model = (
        prompt_model
        if prompt_model is not None
        else (target_provider == "custom" or not load_model_config().get("model"))
    )
    if should_pick_model:
        await _pick_and_save_default_model(target_provider, discovered=list(models))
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
