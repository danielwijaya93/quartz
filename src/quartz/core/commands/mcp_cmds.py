"""MCP server management (`/mcp`) slash command."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import shlex
from typing import TYPE_CHECKING, Any

from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult
from quartz.mcp.config import (
    add_mcp_server,
    default_mcp_config_path,
    load_raw_mcp_config,
    remove_mcp_server,
    set_mcp_server_enabled,
)
from quartz.mcp.oauth import delete_mcp_auth, login_mcp_server

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)
_BG_MCP_CLOSE_TASKS: set[asyncio.Task[Any]] = set()

__all__ = [
    "areload_runtime_mcp",
    "cmd_mcp",
    "format_mcp_detail",
    "list_mcp_servers",
    "save_mcp_server",
]


def list_mcp_servers() -> dict[str, dict[str, Any]]:
    """Load configured MCP servers from the default config path, sorted by name."""
    cfg_path = default_mcp_config_path()
    return {name: spec for name, spec in sorted(load_raw_mcp_config(cfg_path).items()) if isinstance(spec, dict)}


def save_mcp_server(name: str, spec: dict[str, Any]) -> None:
    """Persist one MCP server specification to the default config path."""
    add_mcp_server(name, spec, default_mcp_config_path())


async def areload_runtime_mcp(rt: AgentRuntime) -> None:
    """Drop cached MCP sessions in the active kernel and refresh system_prompt."""
    try:
        reload_fn = getattr(rt.kernel, "reload_mcp", None)
        if callable(reload_fn):
            reload_fn()
        else:
            exec_fn = getattr(rt.kernel, "exec_cell", None)
            if callable(exec_fn):
                res = exec_fn("await mcp.close()", timeout=5.0)
                if inspect.isawaitable(res):

                    async def _close_bg(awaitable: Any) -> None:
                        with contextlib.suppress(Exception):
                            await awaitable

                    task = asyncio.create_task(_close_bg(res))
                    _BG_MCP_CLOSE_TASKS.add(task)
                    task.add_done_callback(_BG_MCP_CLOSE_TASKS.discard)
    except Exception:
        logger.debug("Failed to close kernel MCP sessions", exc_info=True)
    try:
        rebuild_fn = getattr(rt, "rebuild_system_prompt", None)
        if callable(rebuild_fn):
            rebuild_fn()
        else:
            from quartz.core.prompt import build_system_prompt

            rt.system_prompt = build_system_prompt(
                rt.cwd,
                headless=rt.headless,
                meter=bool(getattr(rt, "meter", True)),
            )
    except Exception:
        logger.debug("Failed to rebuild system prompt", exc_info=True)


def format_mcp_detail(spec: dict[str, Any]) -> str:
    """Format a single MCP server configuration spec for display."""
    enabled = spec.get("enabled", True) is not False
    status = "enabled" if enabled else "disabled"
    if "url" in spec:
        target = f"http: {spec['url']}"
    else:
        cmd = str(spec.get("command", ""))
        args = " ".join(str(a) for a in spec.get("args", []))
        target = f"stdio: {cmd} {args}".strip()
    return f"[{status}] {target}"


def _parse_mcp_add_tokens(tokens: list[str]) -> tuple[str, dict[str, Any]]:
    if not tokens:
        raise ValueError("Usage: /mcp add <name> [--url URL | -- <cmd> ...]")
    name = tokens[0]
    url: str | None = None
    headers: dict[str, str] = {}
    env: dict[str, str] = {}
    cwd: str | None = None
    disabled = False
    cmd_parts: list[str] = []

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            cmd_parts = tokens[i + 1 :]
            break
        if tok == "--disabled":
            disabled = True
            i += 1
            continue
        if tok in ("--url", "--header", "--env", "--cwd"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            val = tokens[i + 1]
            if tok == "--url":
                url = val
            elif tok == "--cwd":
                cwd = val
            elif tok in ("--header", "--env"):
                if "=" not in val:
                    raise ValueError(f"{tok} expects KEY=VALUE")
                k, v = val.split("=", 1)
                if tok == "--header":
                    headers[k.strip()] = v
                else:
                    env[k.strip()] = v
            i += 2
            continue
        cmd_parts = tokens[i:]
        break

    spec: dict[str, Any] = {}
    if url:
        spec["url"] = url
        if headers:
            spec["headers"] = headers
    elif cmd_parts:
        spec["command"] = cmd_parts[0]
        if len(cmd_parts) > 1:
            spec["args"] = cmd_parts[1:]
        if env:
            spec["env"] = env
        if cwd:
            spec["cwd"] = cwd
    else:
        raise ValueError("Provide --url <url> or -- <command> [args...]")

    if disabled:
        spec["enabled"] = False
    return name, spec


@COMMAND_REGISTRY.register(
    "/mcp",
    "List, add, remove, enable, or disable MCP servers",
    usage="[list|enable|disable|remove|add ...]",
    immediate=True,
    arg_completions=(
        ("list", "List configured MCP servers"),
        ("enable", "Enable an MCP server"),
        ("disable", "Disable an MCP server"),
        ("remove", "Remove an MCP server"),
        ("add", "Add an MCP server"),
    ),
)
async def cmd_mcp(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """List or modify configured MCP servers."""
    try:
        tokens = shlex.split(arg) if arg.strip() else []
    except ValueError as exc:
        return CommandResult.error(f"Invalid arguments: {exc}")

    cfg_path = default_mcp_config_path()
    action = tokens[0].lower() if tokens else "list"
    rest = tokens[1:]

    if action == "list":
        servers = load_raw_mcp_config(cfg_path)
        if not servers:
            return CommandResult.text(f"No MCP servers configured in {cfg_path}.")
        return CommandResult.listing(
            [{"label": name, "detail": format_mcp_detail(spec)} for name, spec in sorted(servers.items())]
        )

    if action in ("enable", "disable"):
        target_enabled = action == "enable"
        if "--all" in rest:
            targets = sorted(load_raw_mcp_config(cfg_path).keys())
        else:
            targets = [t for t in rest if not t.startswith("-")]
        if not targets:
            return CommandResult.error(f"Usage: /mcp {action} <name...> | --all")
        missing: list[str] = []
        for name in targets:
            if not set_mcp_server_enabled(name, target_enabled, cfg_path):
                missing.append(name)
        updated = [n for n in targets if n not in missing]
        if updated:
            await areload_runtime_mcp(rt)
        verb = "Enabled" if target_enabled else "Disabled"
        if missing and not updated:
            return CommandResult.error(f"MCP server(s) not found: {', '.join(missing)}")
        msg = f"{verb} MCP server(s): {', '.join(updated)}."
        if missing:
            msg += f" Not found: {', '.join(missing)}."
        return CommandResult.text(msg)

    if action == "remove":
        if not rest:
            return CommandResult.error("Usage: /mcp remove <name>")
        name = rest[0]
        if not remove_mcp_server(name, cfg_path):
            return CommandResult.error(f"MCP server '{name}' not found.")
        await areload_runtime_mcp(rt)
        return CommandResult.text(f"Removed MCP server '{name}'.")

    if action == "add":
        try:
            name, spec = _parse_mcp_add_tokens(rest)
        except ValueError as exc:
            return CommandResult.error(str(exc))
        add_mcp_server(name, spec, cfg_path)
        await areload_runtime_mcp(rt)
        return CommandResult.text(f"Saved MCP server '{name}'.")

    if action == "login":
        if not rest:
            return CommandResult.error("Usage: /mcp login <name>")
        name = rest[0]
        servers = load_raw_mcp_config(cfg_path)
        spec = servers.get(name)
        if spec is None:
            return CommandResult.error(f"MCP server '{name}' not found.")
        if "url" not in spec:
            return CommandResult.error(f"MCP server '{name}' is not an HTTP server.")
        try:
            import sys

            def _print_auth_url(url: str) -> None:
                print(f"\nOpen this URL in your browser to log in to '{name}':\n  {url}\n", file=sys.stderr, flush=True)

            await login_mcp_server(name, spec, on_auth_url=_print_auth_url)
        except Exception as exc:
            return CommandResult.error(f"OAuth login failed for '{name}': {exc}")
        await areload_runtime_mcp(rt)
        return CommandResult.text(f"Logged in to MCP server '{name}'.")

    if action == "logout":
        if not rest:
            return CommandResult.error("Usage: /mcp logout <name>")
        name = rest[0]
        removed = delete_mcp_auth(name)
        await areload_runtime_mcp(rt)
        if not removed:
            return CommandResult.text(f"No stored OAuth credentials for '{name}'.")
        return CommandResult.text(f"Logged out of MCP server '{name}'.")

    return CommandResult.error("Unknown /mcp action. Use: list, enable, disable, remove, add, login, or logout.")
