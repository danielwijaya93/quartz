"""The `mcp` and `auth` subcommands: argument parsing, and nothing else.

Both dispatch before the main parser runs (see `cli/app.py::main`). `auth` only
parses its flags here; the flows it runs are interactive and live in
`quartz.tui.provider_setup`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from quartz.providers.catalog import PROVIDERS

__all__ = ["_handle_acp_cli", "_handle_auth_cli", "_handle_mcp_cli"]


def _console() -> Any:
    from quartz.tui.render import console

    return console


def _escape(text: str) -> str:
    from rich.markup import escape

    return escape(text)


def _handle_auth_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="quartz auth",
        description="Manage provider logins (API keys) in ~/.quartz/auth.json",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    provider_choices = list(PROVIDERS.keys())
    login_p = sub.add_parser("login", help="Log in with an API-key provider")
    login_p.add_argument("provider", nargs="?", choices=provider_choices, help="Provider to authenticate")

    sub.add_parser("status", help="Show current authentication status")

    logout_p = sub.add_parser("logout", help="Remove stored credentials")
    logout_p.add_argument("provider", nargs="?", choices=provider_choices, help="Provider to log out")

    args = parser.parse_args(argv)

    import asyncio

    from quartz.tui.provider_setup import _login_provider, _logout_provider, show_auth_status

    if args.action == "login":
        if not asyncio.run(_login_provider(args.provider)):
            sys.exit(1)
        return

    if args.action == "status":
        show_auth_status()
        return

    if args.action == "logout":
        asyncio.run(_logout_provider(args.provider))


def _parse_kv_pairs(items: list[str], flag_name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            _console().print(f"[red]Error: {flag_name} expects KEY=VALUE, got {item!r}[/red]")
            sys.exit(2)
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _build_mcp_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz mcp",
        description="Manage MCP servers in ~/.quartz/mcp.json",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="List configured MCP servers")

    add_p = sub.add_parser("add", help="Add or update an MCP server")
    add_p.add_argument("name", help="Server name")
    add_p.add_argument("--url", help="Streamable HTTP MCP server URL")
    add_p.add_argument("--header", action="append", default=[], help="HTTP header (KEY=VALUE)")
    add_p.add_argument("--env", action="append", default=[], help="Environment variable (KEY=VALUE)")
    add_p.add_argument("--cwd", help="Working directory for stdio server")
    add_p.add_argument("--disabled", action="store_true", help="Add server as disabled")
    add_p.add_argument("cmd", nargs="*", help="Stdio command and args (after --)")

    rm_p = sub.add_parser("remove", help="Remove an MCP server")
    rm_p.add_argument("name", help="Server name to remove")

    for verb in ("enable", "disable"):
        p = sub.add_parser(verb, help=f"{verb.capitalize()} one or more MCP servers")
        p.add_argument("names", nargs="*", help=f"Server name(s) to {verb}")
        p.add_argument("--all", action="store_true", help=f"{verb.capitalize()} all configured servers")

    login_p = sub.add_parser("login", help="Authenticate with an HTTP MCP server via OAuth")
    login_p.add_argument("name", help="Server name to authenticate")
    login_p.add_argument("--no-browser", action="store_true", help="Print auth URL without opening browser")

    logout_p = sub.add_parser("logout", help="Remove stored OAuth tokens for an MCP server")
    logout_p.add_argument("name", help="Server name to log out")
    return parser


def _mcp_list(cfg_path: Any) -> None:
    from quartz.mcp.config import load_raw_mcp_config
    from quartz.mcp.oauth import has_mcp_tokens

    console = _console()
    escape = _escape
    servers = load_raw_mcp_config(cfg_path)
    if not servers:
        console.print(f"[dim]No MCP servers configured in {cfg_path}[/dim]")
        console.print(
            "Add one with `quartz mcp add <name> --url <url>` or "
            "`quartz mcp add <name> -- <command> args...`, then run `quartz mcp list` to confirm."
        )
        return
    for name, spec in sorted(servers.items()):
        enabled = spec.get("enabled", True) is not False
        status = "[green]enabled[/green]" if enabled else "[yellow]disabled[/yellow]"
        if "url" in spec:
            target = f"http: {spec['url']}"
        else:
            cmd = spec.get("command", "")
            cmd_args = " ".join(str(a) for a in spec.get("args", []))
            target = f"stdio: {cmd} {cmd_args}".strip()
        extras: list[str] = []
        if spec.get("headers") or spec.get("x-api-key"):
            extras.append("headers")
        if has_mcp_tokens(name):
            extras.append("oauth")
        if spec.get("env"):
            extras.append("env")
        extra_str = f" [dim]({', '.join(extras)})[/dim]" if extras else ""
        console.print(f"  [cyan]{escape(name)}[/cyan] [{status}] — {escape(target)}{extra_str}")


def _mcp_toggle(args: argparse.Namespace, cfg_path: Any) -> None:
    from quartz.mcp.config import load_raw_mcp_config, set_mcp_server_enabled

    console = _console()
    escape = _escape
    target_enabled = args.action == "enable"
    targets = sorted(load_raw_mcp_config(cfg_path).keys()) if args.all else list(args.names)
    if not targets:
        console.print(
            "[red]Error: specify server name(s) or --all (e.g. `quartz mcp enable <name>`); "
            "run `quartz mcp list` to see configured names[/red]"
        )
        sys.exit(2)
    missing = [n for n in targets if not set_mcp_server_enabled(n, target_enabled, cfg_path)]
    verb = "Enabled" if target_enabled else "Disabled"
    updated = [n for n in targets if n not in missing]
    if updated:
        console.print(f"[green]{verb} MCP server(s): {escape(', '.join(updated))}[/green]")
    if missing:
        console.print(
            f"[red]Not found in {escape(str(cfg_path))}: {escape(', '.join(missing))}. "
            "Run `quartz mcp list` to see configured names.[/red]"
        )
        sys.exit(1)


def _mcp_add(args: argparse.Namespace, cfg_path: Any) -> None:
    from quartz.mcp.config import add_mcp_server

    console = _console()
    escape = _escape
    spec: dict[str, Any] = {}
    if args.url:
        spec["url"] = args.url
        if args.header:
            spec["headers"] = _parse_kv_pairs(args.header, "--header")
    else:
        cmd_parts = list(args.cmd[1:]) if args.cmd and args.cmd[0] == "--" else list(args.cmd)
        if not cmd_parts:
            console.print(
                "[red]Error: provide --url or a stdio command, e.g. "
                "`quartz mcp add <name> --url https://example.com/mcp` or "
                "`quartz mcp add <name> -- npx -y <package>`[/red]"
            )
            sys.exit(2)
        spec["command"] = cmd_parts[0]
        if len(cmd_parts) > 1:
            spec["args"] = cmd_parts[1:]
        if args.env:
            spec["env"] = _parse_kv_pairs(args.env, "--env")
        if args.cwd:
            spec["cwd"] = args.cwd
    if args.disabled:
        spec["enabled"] = False
    saved_path = add_mcp_server(args.name, spec, cfg_path)
    console.print(f"[green]Saved MCP server '{escape(args.name)}' to {escape(str(saved_path))}[/green]")


def _mcp_login(args: argparse.Namespace, cfg_path: Any) -> None:
    import asyncio

    from quartz.mcp.config import load_raw_mcp_config
    from quartz.mcp.oauth import login_mcp_server

    console = _console()
    escape = _escape
    servers = load_raw_mcp_config(cfg_path)
    target_spec = servers.get(args.name)
    if target_spec is None:
        console.print(
            f"[red]MCP server '{escape(args.name)}' not found in {escape(str(cfg_path))}. "
            "Run `quartz mcp list` to see configured names.[/red]"
        )
        sys.exit(1)
    if "url" not in target_spec:
        console.print(
            f"[red]MCP server '{escape(args.name)}' is not an HTTP server, so OAuth login does not apply. "
            "For stdio servers pass credentials with `--env KEY=VALUE` on `quartz mcp add`; "
            "for HTTP servers re-add with `--url`.[/red]"
        )
        sys.exit(2)
    try:
        asyncio.run(
            login_mcp_server(
                args.name,
                target_spec,
                open_browser=not args.no_browser,
                on_auth_url=lambda u: console.print(f"[cyan]Open this URL to authorize:[/cyan] {u}"),
            )
        )
    except Exception as exc:
        console.print(f"[red]OAuth login failed for '{escape(args.name)}': {escape(str(exc))}[/red]")
        sys.exit(1)
    console.print(f"[green]Logged in to MCP server '{escape(args.name)}'[/green]")


def _handle_mcp_cli(argv: list[str]) -> None:
    args = _build_mcp_parser().parse_args(argv)
    from quartz.mcp.config import default_mcp_config_path, remove_mcp_server

    cfg_path = default_mcp_config_path()

    match args.action:
        case "list":
            _mcp_list(cfg_path)
        case "remove":
            console = _console()
            escape = _escape
            if remove_mcp_server(args.name, cfg_path):
                console.print(f"[green]Removed MCP server '{escape(args.name)}' from {escape(str(cfg_path))}[/green]")
            else:
                console.print(
                    f"[red]MCP server '{escape(args.name)}' not found in {escape(str(cfg_path))}. "
                    "Run `quartz mcp list` to see configured names.[/red]"
                )
                sys.exit(1)
        case "enable" | "disable":
            _mcp_toggle(args, cfg_path)
        case "add":
            _mcp_add(args, cfg_path)
        case "login":
            _mcp_login(args, cfg_path)
        case "logout":
            from quartz.mcp.oauth import delete_mcp_auth

            console = _console()
            escape = _escape
            if delete_mcp_auth(args.name):
                console.print(f"[green]Logged out of MCP server '{escape(args.name)}'[/green]")
            else:
                console.print(f"[dim]No stored OAuth credentials for '{escape(args.name)}'[/dim]")


def _build_acp_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz acp",
        description="Drive an external ACP agent (no prompt is sent by `doctor`)",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    doctor = sub.add_parser(
        "doctor",
        help="Check the ACP agent binary, initialize it, and probe a session (sends no prompt)",
    )
    doctor.add_argument("--cwd", type=Path, default=Path.cwd(), help="Workspace directory for the probe session.")
    doctor.add_argument("--json", action="store_true", help="Print the report as JSON.")
    return parser


async def _acp_doctor(cwd: Path) -> Any:
    from quartz.acp.config import load_acp_config
    from quartz.acp.manager import AgyManager

    manager = AgyManager(cwd, load_acp_config())
    try:
        return await manager.doctor()
    finally:
        await manager.aclose()


def _handle_acp_cli(argv: list[str]) -> None:
    args = _build_acp_parser().parse_args(argv)
    if args.action != "doctor":
        return
    report = asyncio.run(_acp_doctor(args.cwd))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        console = _console()
        escape = _escape
        if report.found and report.error is None:
            console.print(
                f"[green]ACP agent found:[/green] {escape(str(report.command))} "
                f"({escape(str(report.agent_name or 'unknown'))} {escape(str(report.agent_version or ''))})"
            )
            console.print(f"Models: {escape(', '.join(report.models) or '(none reported)')}")
            console.print(f"Modes: {escape(', '.join(report.modes) or '(none reported)')}")
            console.print(f"Thought levels: {escape(', '.join(report.thought_levels) or '(none reported)')}")
            console.print(f"Auth methods: {escape(', '.join(report.auth_method_ids) or '(none reported)')}")
        else:
            console.print(
                f"[red]ACP doctor failed for {escape(str(report.command))}:[/red] {escape(str(report.error or 'not found'))}"
            )
            console.print(
                "Install the agent CLI (or fix `command` in ~/.quartz/acp.json), then run `agy acp --login` once in a terminal."
            )
    if not report.found or report.error is not None:
        sys.exit(1)
