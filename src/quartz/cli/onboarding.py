"""First-run onboarding wizard (`quartz setup` and interactive zero-auth launch).

Lives in `quartz.cli` so it can compose `tui` standalone pickers, `core`
provider services, `settings`, and `acp` without introducing cross-layer
imports in `tui/` or `core/`.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from rich.markup import escape

from quartz._io import atomic_write_json
from quartz.acp.config import acp_config_from_dict, default_acp_config_path, load_acp_config, load_raw_acp_config
from quartz.acp.manager import AgyManager
from quartz.core.providers_service import (
    PROVIDERS,
    list_logged_in_providers,
    load_model_config,
    saved_provider_base_url,
)
from quartz.settings import load_settings, update_config_json
from quartz.tui.modals import _pick_option, _pick_theme, _prompt_input
from quartz.tui.provider_setup import _login_provider, _pick_and_save_default_model
from quartz.tui.render import console_print, dock_status

__all__ = [
    "SandboxEnv",
    "_handle_setup_cli",
    "build_nono_command",
    "build_srt_settings",
    "detect_sandbox_env",
    "run_onboarding_wizard",
    "write_acp_config",
    "write_srt_settings",
]

_DEFAULT_SRT_DOMAINS: tuple[str, ...] = (
    "openrouter.ai",
    "api.openai.com",
    "api.deepseek.com",
    "opencode.ai",
)


@dataclasses.dataclass(frozen=True)
class SandboxEnv:
    """Detected host sandboxing environment and install layout."""

    in_sandbox: bool = False
    has_nono: bool = False
    has_srt: bool = False
    has_docker: bool = False
    editable_root: Path | None = None


def _detect_editable_root() -> Path | None:
    try:
        import quartz

        pkg_file = getattr(quartz, "__file__", None)
        if not pkg_file:
            return None
        init_path = Path(pkg_file).resolve()
        # Editable layout: <repo>/src/quartz/__init__.py with <repo>/pyproject.toml
        if init_path.parent.name == "quartz" and init_path.parent.parent.name == "src":
            repo_root = init_path.parent.parent.parent
            if (repo_root / "pyproject.toml").is_file():
                return repo_root
    except Exception:
        return None
    return None


def detect_sandbox_env() -> SandboxEnv:
    """Detect whether Quartz is already sandboxed and which sandbox tools exist."""
    in_sandbox = (
        Path("/.dockerenv").exists()
        or bool(os.getenv("SANDBOX_RUNTIME"))
        or any(k.startswith(("SRT_", "NONO_")) for k in os.environ)
    )
    return SandboxEnv(
        in_sandbox=in_sandbox,
        has_nono=shutil.which("nono") is not None,
        has_srt=shutil.which("srt") is not None,
        has_docker=shutil.which("docker") is not None,
        editable_root=_detect_editable_root(),
    )


def build_nono_command(editable_root: Path | None = None) -> str:
    """Return a ready-to-paste `nono run` command tailored to this installation."""
    lines = [
        "nono run \\",
        "  --allow-cwd \\",
        "  --allow ~/.quartz \\",
        "  --read ~/.local/share/uv \\",
        "  --read ~/.local/bin \\",
    ]
    if editable_root is not None:
        lines.append(f"  --read {shlex.quote(str(editable_root))} \\")
    lines.append("  -- quartz")
    return "\n".join(lines)


def build_srt_settings(
    provider: str | None = None,
    *,
    custom_base_url: str | None = None,
) -> dict[str, Any]:
    """Build a minimal `~/.srt-settings.json` scoped to *provider*'s API host."""
    domains: list[str] = []
    url = ""
    if provider == "custom":
        url = (custom_base_url or saved_provider_base_url("custom") or "").strip()
    elif provider and provider in PROVIDERS:
        url = PROVIDERS[provider].base_url
    if url:
        host = urlsplit(url).hostname
        if host:
            domains.append(host)
    if not domains:
        domains = list(_DEFAULT_SRT_DOMAINS)
    return {
        "network": {
            "allowedDomains": domains,
            "deniedDomains": [],
        },
        "filesystem": {
            "denyRead": ["~/.ssh", "~/.aws", "~/.gnupg"],
            "allowWrite": [".", "~/.quartz", "/tmp"],
        },
    }


def write_srt_settings(payload: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically write `~/.srt-settings.json` (or *path*)."""
    target = (path or (Path.home() / ".srt-settings.json")).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, payload)
    return target


def write_acp_config(updates: dict[str, Any], path: Path | None = None) -> Path:
    """Merge *updates* into `~/.quartz/acp.json` (or *path*) and write atomically."""
    target = (path or default_acp_config_path()).expanduser().resolve()
    existing = load_raw_acp_config(target)
    merged: dict[str, Any] = dict(existing)
    for key, value in updates.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, merged)
    return target


def _print_sandbox_commands(env: SandboxEnv) -> None:
    console_print("\n[bold]Sandbox wrapper commands[/bold]")
    nono_tag = " [green](detected)[/green]" if env.has_nono else ""
    srt_tag = " [green](detected)[/green]" if env.has_srt else ""
    docker_tag = " [green](detected)[/green]" if env.has_docker else ""

    console_print(f"\n[cyan]1. Nono[/cyan]{nono_tag} (Linux Landlock / macOS Seatbelt — zero config):")
    console_print(f"[dim]{escape(build_nono_command(env.editable_root))}[/dim]")

    console_print(f"\n[cyan]2. Anthropic Sandbox Runtime (srt)[/cyan]{srt_tag} (domain allowlist + filesystem):")
    console_print("[dim]srt -- quartz[/dim]")

    console_print(f"\n[cyan]3. Docker[/cyan]{docker_tag}:")
    console_print(
        "[dim]docker run --rm -it --cap-drop=ALL --security-opt=no-new-privileges "
        '-v "$PWD:/workspace" -v "$HOME/.quartz:/home/quartz/.quartz" quartz --cwd /workspace[/dim]'
    )


async def _handle_sandbox_flow(
    provider: str | None,
    env: SandboxEnv,
    *,
    srt_path: Path | None = None,
) -> None:
    _print_sandbox_commands(env)
    target_srt = (srt_path or (Path.home() / ".srt-settings.json")).expanduser()
    action_label = (
        f"Overwrite {target_srt} for {provider or 'default providers'}"
        if target_srt.exists()
        else f"Write minimal {target_srt} for {provider or 'default providers'}"
    )
    choice = await _pick_option(
        "Anthropic Sandbox Runtime (srt) config",
        [
            ("write", action_label, "Allow only your provider API domain & deny ~/.ssh, ~/.aws, ~/.gnupg"),
            ("skip", "Skip writing ~/.srt-settings.json", "Keep the printed commands only"),
        ],
    )
    if choice == "write":
        payload = build_srt_settings(provider)
        written = write_srt_settings(payload, target_srt)
        domains = ", ".join(payload["network"]["allowedDomains"])
        console_print(f"[green]Wrote {escape(str(written))}[/green] [dim](allowedDomains: {escape(domains)})[/dim]")


async def _pick_and_save_theme() -> str | None:
    current = load_settings().theme
    chosen = await _pick_theme(current)
    if chosen:
        update_config_json(lambda data: {**data, "theme": chosen})
        console_print(f"[green]Saved theme [bold]{escape(chosen)}[/bold].[/green]")
    return chosen


def _print_next_steps() -> None:
    console_print(
        "[dim]Tips: /help for commands · /model to switch models · Ctrl+O to inspect cell outputs · "
        "Ctrl+Shift+P command palette[/dim]"
    )


async def _run_acp_setup(
    cwd: Path,
    *,
    config_path: Path | None = None,
    standalone: bool = True,
) -> bool:
    """Interactive setup for driving an external ACP coding agent (e.g. `agy acp`)."""
    console_print("[bold]Direct ACP Agent Setup (agy acp)[/bold]")
    console_print(
        "[dim]Forwards a dedicated email inbox verbatim to an external ACP agent "
        "(no Quartz LLM credentials or IPython kernel required).[/dim]"
    )
    current = load_acp_config(config_path)
    command = await _prompt_input(
        "ACP agent binary",
        title="Direct ACP Agent (agy acp)",
        default=current.command,
        placeholder="agy",
    )
    if not command:
        console_print("[dim]Cancelled.[/dim]")
        return False

    mode = await _pick_option(
        "ACP session mode",
        [
            ("auto", "auto (Recommended)", "Allow read, edit, delete, move, execute, and MCP/other tools"),
            ("accept-edits", "accept-edits", "Allow read/edit/delete/move; deny shell execute"),
            ("plan", "plan", "Read-only research & planning"),
        ],
        current=current.mode,
    )
    if not mode:
        console_print("[dim]Cancelled.[/dim]")
        return False

    probe_cfg = acp_config_from_dict(
        {
            "enabled": True,
            "command": command,
            "mode": mode,
            "permission_policy": {"execute": True},
        }
    )
    manager = AgyManager(cwd, probe_cfg)
    try:
        with dock_status(f"[dim]Probing {command} acp (sends no prompt)...[/dim]"):
            report = await manager.doctor()
    finally:
        await manager.aclose()

    if not report.found or report.error is not None:
        console_print(
            f"[red]ACP probe failed for {escape(str(report.command))}:[/red] "
            f"{escape(str(report.error or 'binary not found'))}"
        )
        console_print(
            "[dim]Install the agent CLI (or pass its path above), then run `agy acp --login` once in a terminal "
            "and re-run `quartz acp doctor`.[/dim]"
        )
        return False

    console_print(
        f"[green]Connected to {escape(str(report.agent_name or report.command))} "
        f"{escape(str(report.agent_version or ''))}[/green] ({escape(str(report.command))})"
    )

    chosen_model: str | None = current.model
    if report.models:
        model_opts: list[tuple[str, str, str]] = [("", "(Agent default)", "Use the agent's default model")]
        model_opts.extend((m, m, "") for m in report.models)
        picked_model = await _pick_option("Default ACP model", model_opts, current=current.model or "")
        if picked_model is None:
            console_print("[dim]Cancelled.[/dim]")
            return False
        chosen_model = picked_model or None

    chosen_thought: str | None = current.thought_level
    if report.thought_levels:
        thought_opts: list[tuple[str, str, str]] = [("", "(Agent default)", "Use the agent's default thinking level")]
        thought_opts.extend((t, t, "") for t in report.thought_levels)
        picked_thought = await _pick_option(
            "Default ACP thought level", thought_opts, current=current.thought_level or ""
        )
        if picked_thought is None:
            console_print("[dim]Cancelled.[/dim]")
            return False
        chosen_thought = picked_thought or None

    saved_path = write_acp_config(
        {
            "enabled": True,
            "command": command,
            "mode": mode,
            "model": chosen_model,
            "thought_level": chosen_thought,
            "permission_policy": {"execute": True},
        },
        path=config_path,
    )
    console_print(f"[green]Saved ACP config to {escape(str(saved_path))}.[/green]")
    if standalone:
        console_print("\n[bold]Next steps for direct ACP email gateway:[/bold]")
        console_print("  [dim]1. Verify health anytime:[/dim] quartz acp doctor")
        console_print(
            "  [dim]2. Run `quartz channel setup` (agy@<domain> will be pre-filled in Extra inboxes) "
            "so `apply-stalwart.sh` installs both `quartz-proxy-agy.service` and `quartz-channel-agy.service`.[/dim]"
        )
    return True


async def _run_channel_setup_step(*, include_agy: bool = False) -> None:
    """Run the interactive email channel setup and optionally apply the generated script."""
    from quartz.channels.setup import run_channel_setup

    console_print("\n[bold]Email channel setup (Stalwart + secure mailbox-proxy + Quartz Mail)[/bold]")
    try:
        kwargs: dict[str, Any] = {}
        if include_agy:
            kwargs["default_extra_inboxes"] = ("agy",)
        result = await asyncio.to_thread(run_channel_setup, **kwargs)
    except KeyboardInterrupt, EOFError:
        console_print("[dim]Email channel setup cancelled.[/dim]")
        return
    except Exception as exc:
        console_print(f"[red]Email channel setup failed:[/red] {escape(str(exc))}")
        return

    apply_script = next((p for p in result.files_written if p.name.startswith("apply-") and p.suffix == ".sh"), None)
    if apply_script is not None and shutil.which("sudo"):
        run_now = await _pick_option(
            f"Run `sudo {apply_script}` now?",
            [
                (
                    "yes",
                    "Yes — apply now (recommended before quartz sudo setup)",
                    "Installs Stalwart, proxies, workers & webmail",
                ),
                ("no", "No — I'll run it manually later", f"Run `sudo {apply_script}` when ready"),
            ],
            current="yes",
        )
        if run_now == "yes":
            proc = await asyncio.to_thread(subprocess.run, ["sudo", str(apply_script)], check=False)
            if proc.returncode != 0:
                console_print(
                    f"[yellow]Apply script exited with code {proc.returncode}. Fix any errors above and re-run `sudo {apply_script}`.[/yellow]"
                )
                return
            console_print("[green]Email channel applied.[/green] Run `quartz channel doctor` to verify.")


async def _run_sudo_setup_step() -> None:
    """Run `quartz sudo setup` (auto-elevates via sudo in an interactive terminal)."""
    console_print("\n[bold]Mobile biometric sudo setup (`quartz sudo`)[/bold]")
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-m", "quartz", "sudo", "setup"],
        check=False,
    )
    if proc.returncode != 0:
        console_print(f"[yellow]`quartz sudo setup` exited with code {proc.returncode}.[/yellow]")


async def _run_full_setup(
    cwd: Path,
    *,
    srt_path: Path | None = None,
    acp_config_path: Path | None = None,
) -> None:
    """Guided end-to-end setup: provider/model, optional sandbox/theme, ACP, email channel, and mobile sudo."""
    logged_in = list(list_logged_in_providers())
    provider: str | None = None
    if logged_in:
        saved_cfg = load_model_config()
        saved_provider = saved_cfg.get("provider") if saved_cfg.get("provider") in logged_in else None
        saved_model = str(saved_cfg.get("model") or "").strip()
        saved_effort = str(saved_cfg.get("effort") or "").strip()
        if saved_provider and saved_model:
            detail = f"{saved_provider} / {saved_model}" + (f" ({saved_effort})" if saved_effort else "")
            auth_choice = await _pick_option(
                f"Provider & default model (logged in: {', '.join(logged_in)})",
                [
                    ("keep", f"Keep existing ({detail})", "Continue setup with current provider & model"),
                    (
                        "choose",
                        "Choose provider / model / effort",
                        "Pick from logged-in providers or add a new API key",
                    ),
                ],
                current="keep",
            )
            if not auth_choice:
                console_print("[dim]Cancelled.[/dim]")
                return
            if auth_choice == "keep":
                provider = str(saved_provider)
        if provider is None:
            provider_opts: list[tuple[str, str, str]] = [
                (
                    pname,
                    PROVIDERS[pname].label if pname in PROVIDERS else pname,
                    "Logged in — choose default model & effort",
                )
                for pname in logged_in
                if pname in PROVIDERS
            ]
            provider_opts.append(("__login__", "Add / replace provider API key", "Log in to another provider"))
            picked = await _pick_option(
                "Choose default provider", provider_opts, current=saved_provider or logged_in[0]
            )
            if not picked:
                console_print("[dim]Cancelled.[/dim]")
                return
            if picked == "__login__":
                provider = await _login_provider(prompt_model=True)
                if not provider:
                    return
            else:
                provider = picked
                await _pick_and_save_default_model(provider)
    else:
        provider = await _login_provider(prompt_model=True)
        if not provider:
            return

    env = detect_sandbox_env()
    if not env.in_sandbox:
        extras_choice = await _pick_option(
            "Terminal theme / sandbox",
            [
                ("skip", "Continue with defaults", "Default quartz-ansi theme, unsandboxed"),
                ("theme", "Pick a terminal theme", "Live preview & save to ~/.quartz/config.json"),
                ("sandbox", "Show / configure sandbox (nono / srt / Docker)", "Optionally write ~/.srt-settings.json"),
            ],
            current="skip",
        )
        if extras_choice == "theme":
            await _pick_and_save_theme()
        elif extras_choice == "sandbox":
            await _handle_sandbox_flow(provider, env, srt_path=srt_path)

    acp_choice = await _pick_option(
        "Configure Direct ACP email agent (agy acp)?",
        [
            ("no", "Skip", "Run `quartz setup --acp` later if needed"),
            ("yes", "Yes — configure agy acp", "Probe agy acp & write ~/.quartz/acp.json"),
        ],
        current="no",
    )
    acp_configured = False
    if acp_choice == "yes":
        acp_configured = await _run_acp_setup(cwd, config_path=acp_config_path, standalone=False)

    channel_choice = await _pick_option(
        "Set up private Email Channel (Stalwart + Quartz Mail webmail)?",
        [
            (
                "yes",
                "Yes — set up email channel",
                "Private JMAP over Tailscale + secure mailbox-proxy + optional /mail",
            ),
            ("no", "Skip", "Run `quartz channel setup` later if needed"),
        ],
        current="yes",
    )
    if channel_choice == "yes":
        await _run_channel_setup_step(include_agy=acp_configured)

    sudo_choice = await _pick_option(
        "Set up Mobile Biometric Sudo (`quartz sudo`)?",
        [
            (
                "yes",
                "Yes — set up biometric mobile sudo",
                "Approve privileged commands via phone FaceID/fingerprint over Tailscale",
            ),
            ("no", "Skip", "Run `quartz sudo setup` later if needed"),
        ],
        current="yes",
    )
    if sudo_choice == "yes":
        await _run_sudo_setup_step()

    _print_next_steps()


async def run_onboarding_wizard(
    *,
    cwd: Path,
    allow_mode_choice: bool = False,
    acp_only: bool = False,
    srt_path: Path | None = None,
    acp_config_path: Path | None = None,
) -> bool:
    """Run the interactive Quartz onboarding wizard.

    Returns ``True`` when the caller should proceed directly into the
    interactive Quartz dock, or ``False`` when setup exited (cancelled,
    printed sandbox commands for relaunch, or ran `quartz setup` standalone).
    """
    if acp_only:
        await _run_acp_setup(cwd, config_path=acp_config_path)
        return False

    if allow_mode_choice:
        console_print("[bold]Welcome to Quartz setup[/bold]")
        mode_choice = await _pick_option(
            "What would you like to configure?",
            [
                (
                    "full",
                    "Full guided setup (recommended)",
                    "Provider/model, optional agy ACP, private email channel & mobile biometric sudo",
                ),
                ("quartz", "Quartz coding agent only", "Provider API key, default model, sandbox & theme"),
                (
                    "channel",
                    "Email channel (Stalwart + Quartz Mail)",
                    "Private JMAP over Tailscale, secure mailbox proxies & webmail",
                ),
                (
                    "acp",
                    "Direct ACP email agent (agy acp)",
                    "Probe agy acp & write ~/.quartz/acp.json",
                ),
                (
                    "sudo",
                    "Mobile biometric sudo (quartz sudo)",
                    "Phone FaceID/fingerprint passkey approval over Tailscale HTTPS",
                ),
            ],
        )
        if not mode_choice:
            console_print("[dim]Cancelled.[/dim]")
            return False
        if mode_choice == "full":
            await _run_full_setup(cwd, srt_path=srt_path, acp_config_path=acp_config_path)
            return False
        if mode_choice == "channel":
            await _run_channel_setup_step()
            return False
        if mode_choice == "acp":
            await _run_acp_setup(cwd, config_path=acp_config_path)
            return False
        if mode_choice == "sudo":
            await _run_sudo_setup_step()
            return False
    else:
        console_print("[bold]Welcome to Quartz[/bold] [dim]— let's configure your first provider (~30s).[/dim]")

    provider = await _login_provider(prompt_model=True)
    if not provider:
        return False

    env = detect_sandbox_env()
    if env.in_sandbox:
        _print_next_steps()
        return not allow_mode_choice

    detected = [name for name, ok in (("nono", env.has_nono), ("srt", env.has_srt), ("docker", env.has_docker)) if ok]
    detected_note = f" Detected on PATH: {', '.join(detected)}." if detected else ""
    console_print(
        f"[yellow]Safety note:[/yellow] Quartz runs Python/bash directly on your machine by default. "
        f"For OS isolation, wrap it with nono, srt, or Docker.{escape(detected_note)}"
    )

    if allow_mode_choice:
        next_opts: list[tuple[str, str, str]] = [
            ("done", "Finish setup", "Run `quartz` anytime to start coding"),
            (
                "sandbox",
                "Configure / show sandbox (nono / srt / Docker)",
                "Print commands & optionally write ~/.srt-settings.json",
            ),
            ("theme", "Pick a terminal theme", "Live preview & save to ~/.quartz/config.json"),
            ("acp", "Also configure Direct ACP email agent (agy acp)", "Probe agy acp & write ~/.quartz/acp.json"),
        ]
    else:
        next_opts = [
            ("start", "Start Quartz now", "Launch interactive session (unsandboxed)"),
            ("sandbox", "Configure / show sandbox & exit", "Print commands & optionally write ~/.srt-settings.json"),
            ("theme", "Pick a theme first", "Live preview & save a theme, then start"),
        ]

    action = await _pick_option("Ready to launch", next_opts)
    if action == "theme":
        await _pick_and_save_theme()
        _print_next_steps()
        return not allow_mode_choice
    if action == "sandbox":
        await _handle_sandbox_flow(provider, env, srt_path=srt_path)
        return False
    if action == "acp":
        await _run_acp_setup(cwd, config_path=acp_config_path)
        return False
    if action == "start":
        _print_next_steps()
        return True
    if action == "done":
        _print_next_steps()
        return False
    return False


def _build_setup_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz setup",
        description="Interactive onboarding wizard for Quartz (provider, model, sandbox, theme, or agy acp).",
    )
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory for ACP probe.")
    parser.add_argument(
        "--acp",
        action="store_true",
        default=False,
        help="Jump directly to Direct ACP email agent (agy acp) setup.",
    )
    return parser


def _handle_setup_cli(argv: list[str]) -> None:
    args = _build_setup_parser().parse_args(argv)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        console_print("[red]Error: `quartz setup` requires an interactive terminal.[/red]")
        sys.exit(1)
    asyncio.run(run_onboarding_wizard(cwd=args.cwd, allow_mode_choice=True, acp_only=bool(args.acp)))
