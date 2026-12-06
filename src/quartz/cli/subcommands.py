"""The `mcp`, `auth` and `web` subcommands: argument parsing, and nothing else.

All three dispatch before the main parser runs (see `cli/app.py::main`). `auth` only
parses its flags here — the flows it runs are interactive and live in
`quartz.tui.provider_setup`. `web` builds the same runtime the terminal does, then
hands it to the browser transport; every import that needs FastAPI or uvicorn is
lazy so a user who never runs `quartz web` never loads them.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.markup import escape

from quartz.mcp.client import (
    add_mcp_server,
    default_mcp_config_path,
    load_raw_mcp_config,
    remove_mcp_server,
    set_mcp_server_enabled,
)
from quartz.mcp.oauth import delete_mcp_auth, has_mcp_tokens, login_mcp_server
from quartz.providers.registry import PROVIDERS
from quartz.tui.render import console

__all__ = ["_handle_auth_cli", "_handle_mcp_cli", "_handle_web_cli"]


def _handle_auth_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="quartz auth",
        description="Manage provider logins (OAuth and API keys) in ~/.quartz/auth.json",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    provider_choices = list(PROVIDERS.keys())
    login_p = sub.add_parser("login", help="Log in with an OAuth or API-key provider")
    login_p.add_argument("provider", nargs="?", choices=provider_choices, help="Provider to authenticate")

    sub.add_parser("status", help="Show current authentication status")

    logout_p = sub.add_parser("logout", help="Remove stored credentials")
    logout_p.add_argument("provider", nargs="?", choices=provider_choices, help="Provider to log out")

    args = parser.parse_args(argv)

    from quartz.tui.provider_setup import _login_provider, _logout_provider, show_auth_status

    if args.action == "login":
        if not _login_provider(args.provider):
            sys.exit(1)
        return

    if args.action == "status":
        show_auth_status()
        return

    if args.action == "logout":
        _logout_provider(args.provider)



def _parse_kv_pairs(items: list[str], flag_name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            console.print(f"[red]Error: {flag_name} expects KEY=VALUE, got {item!r}[/red]")
            sys.exit(2)
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _handle_mcp_cli(argv: list[str]) -> None:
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

    args = parser.parse_args(argv)
    cfg_path = default_mcp_config_path()

    if args.action == "list":
        servers = load_raw_mcp_config(cfg_path)
        if not servers:
            console.print(f"[dim]No MCP servers configured in {cfg_path}[/dim]")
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
        return

    if args.action == "remove":
        if remove_mcp_server(args.name, cfg_path):
            console.print(f"[green]Removed MCP server '{args.name}' from {cfg_path}[/green]")
        else:
            console.print(f"[red]MCP server '{args.name}' not found in {cfg_path}[/red]")
            sys.exit(1)
        return

    if args.action in ("enable", "disable"):
        target_enabled = args.action == "enable"
        targets = sorted(load_raw_mcp_config(cfg_path).keys()) if args.all else list(args.names)
        if not targets:
            console.print("[red]Error: specify server name(s) or --all[/red]")
            sys.exit(2)
        missing: list[str] = []
        for name in targets:
            if not set_mcp_server_enabled(name, target_enabled, cfg_path):
                missing.append(name)
        verb = "Enabled" if target_enabled else "Disabled"
        updated = [n for n in targets if n not in missing]
        if updated:
            console.print(f"[green]{verb} MCP server(s): {', '.join(updated)}[/green]")
        if missing:
            console.print(f"[red]Not found in {cfg_path}: {', '.join(missing)}[/red]")
            sys.exit(1)
        return

    if args.action == "add":
        spec: dict[str, Any] = {}
        if args.url:
            spec["url"] = args.url
            if args.header:
                spec["headers"] = _parse_kv_pairs(args.header, "--header")
        else:
            cmd_parts = list(args.cmd[1:]) if args.cmd and args.cmd[0] == "--" else list(args.cmd)
            if not cmd_parts:
                console.print("[red]Error: provide --url or a stdio command (e.g. -- npx ...)[/red]")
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
        console.print(f"[green]Saved MCP server '{args.name}' to {saved_path}[/green]")
        return

    if args.action == "login":
        servers = load_raw_mcp_config(cfg_path)
        target_spec = servers.get(args.name)
        if target_spec is None:
            console.print(f"[red]MCP server '{args.name}' not found in {cfg_path}[/red]")
            sys.exit(1)
        if "url" not in target_spec:
            console.print(f"[red]MCP server '{args.name}' is not an HTTP server.[/red]")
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
            console.print(f"[red]OAuth login failed for '{args.name}': {escape(str(exc))}[/red]")
            sys.exit(1)
        console.print(f"[green]Logged in to MCP server '{args.name}'[/green]")
        return

    if args.action == "logout":
        if delete_mcp_auth(args.name):
            console.print(f"[green]Logged out of MCP server '{args.name}'[/green]")
        else:
            console.print(f"[dim]No stored OAuth credentials for '{args.name}'[/dim]")


# -- web ---------------------------------------------------------------

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "localhost.localdomain"}


def _is_loopback(host: str) -> bool:
    """Whether binding ``host`` stays on this machine."""
    return host.strip().lower() in _LOOPBACK or host.strip().startswith("127.")


_PORT_SUGGEST_SPAN = 20
"""How many ports past the requested one to probe before giving up on a suggestion."""


def _can_bind(host: str, port: int) -> bool:
    """Whether a TCP listener could take ``host:port`` right now."""
    return _bind_once(host, port, reuse=True)


def _bind_once(host: str, port: int, *, reuse: bool) -> bool:
    """Bind, then close at once: the probe never lingers as a listener."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if reuse:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


@dataclass(frozen=True)
class _PortOwner:
    """The process holding a port, as far as this machine lets us look."""

    pid: int
    command: str


def _port_owner(port: int) -> _PortOwner | None:
    """The process listening on ``port``, or ``None`` when it cannot be known.

    Best effort and Linux-only: `ss` first, then `/proc` for the boxes where it is
    not installed. Nothing here may raise -- this runs while Quartz is already
    explaining a failure, and a traceback from the diagnostics would bury it.
    """
    try:
        found = _owner_via_ss(port) or _owner_via_proc(port)
    except Exception:
        return None
    if found is None:
        return None
    pid, name = found
    return _PortOwner(pid=pid, command=_command_line(pid) or name)


def _owner_via_ss(port: int) -> tuple[int, str] | None:
    """Read the owner out of ``ss -tlnp`` (``users:(("python3",pid=1,fd=3))``)."""
    try:
        done = subprocess.run(
            ["ss", "-tlnp"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        match = re.search(r'\("(?P<name>[^"]*)",pid=(?P<pid>\d+)', line)
        if match is None:
            continue
        # The local column is "address:port"; the peer column is never this port.
        local = line.split()[3] if len(line.split()) > 3 else ""
        if local.rpartition(":")[2] == str(port):
            return int(match.group("pid")), match.group("name")
    return None


def _owner_via_proc(port: int) -> tuple[int, str] | None:
    """Read the owner out of ``/proc/net/tcp*`` and the socket's owning ``/proc/<pid>``."""
    inode = _listening_inode(port)
    if inode is None:
        return None
    target = f"socket:[{inode}]"
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            fds = os.scandir(f"/proc/{entry.name}/fd")
        except OSError:
            continue  # another user's process, or one that just exited
        with fds:
            for fd in fds:
                try:
                    if os.readlink(fd.path) == target:
                        return int(entry.name), ""
                except OSError:
                    continue
    return None


def _listening_inode(port: int) -> str | None:
    """The socket inode listening on ``port``, or ``None``; needs no privileges."""
    wanted = f"{port:04X}"
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 10 or fields[3] != "0A":  # 0A is TCP_LISTEN
                continue
            if fields[1].rpartition(":")[2] == wanted:
                return fields[9]
    return None


def _command_line(pid: int) -> str:
    """A process's command line, or ``""`` when it is unreadable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return " ".join(part for part in raw.decode("utf-8", "replace").split("\0") if part)


def _suggest_free_port(host: str, port: int, span: int = _PORT_SUGGEST_SPAN) -> int | None:
    """The first port after ``port`` that binds, or ``None`` when the range is full."""
    for candidate in range(port + 1, min(port + span, 65535) + 1):
        if _can_bind(host, candidate):
            return candidate
    return None


def _report_port_in_use(host: str, port: int) -> None:
    """Explain a taken port: what holds it, and the command that would work.

    One message path for both the pre-flight check and the `uvicorn.run` backstop,
    so the two can never drift apart. Never raises.
    """
    console.print(
        f"[red]Error: {escape(host)}:{port} is already in use, so the web client cannot start.[/red]"
    )
    owner = _port_owner(port)
    if owner is None:
        console.print("  Held by: another process on this machine (could not be identified).")
    elif owner.command:
        console.print(f"  Held by: pid {owner.pid} [cyan]{escape(owner.command)}[/cyan]")
    else:
        console.print(f"  Held by: pid {owner.pid}")
    suggestion = _suggest_free_port(host, port)
    if suggestion is not None:
        console.print(f"  Free port: try [cyan]quartz web --port {suggestion}[/cyan]")
    else:
        last = min(port + _PORT_SUGGEST_SPAN, 65535)
        console.print(
            f"  No free port in {port + 1}-{last} either: stop the process above, "
            "or pass [cyan]--port[/cyan] with a port you know is free."
        )


def _is_addr_in_use(exc: BaseException) -> bool:
    """Whether ``exc``, or whatever it was raised from, is a failed bind (`Errno 98`).

    uvicorn logs the bind error and then exits with plain ``SystemExit(1)``; the
    errno survives only in the chained ``__context__``, so walk the chain instead
    of trusting the exit code.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.EADDRINUSE:
            return True
        if "address already in use" in str(current).lower():
            return True
        current = current.__cause__ or current.__context__
    return False


def _serve_web_app(
    argv: list[str],
    *,
    prog: str,
    description: str,
    default_port: int,
) -> None:
    """Shared launcher for `quartz web` (8765)."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: loopback only).")
    parser.add_argument("--port", type=int, default=default_port, help=f"Bind port (default: {default_port}).")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory for the agent.")
    parser.add_argument("--open", action="store_true", help="Open the default browser once listening.")
    parser.add_argument(
        "--dev",
        action="store_true",
        help="API-only: serve no built client, for use with `npm run dev` in webapp/.",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Auto-reload on Python changes in src/quartz (defers while a turn is running).",
    )
    parser.add_argument(
        "--trust-project",
        action="store_true",
        help="Trust project-local .quartz/helpers.py and .quartz/mcp.json in --cwd.",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        default=False,
        help="Disable persistent web token authentication.",
    )
    sb_group = parser.add_mutually_exclusive_group()
    sb_group.add_argument(
        "--sandbox",
        dest="sandbox",
        action="store_true",
        default=None,
        help="Run the kernel inside the OS sandbox (default).",
    )
    sb_group.add_argument(
        "--sandbox-off",
        dest="sandbox",
        action="store_false",
        help="Disable the OS sandbox for this session.",
    )
    args = parser.parse_args(argv)

    cwd = args.cwd.expanduser().resolve()
    if not cwd.is_dir():
        console.print(f"[red]Error: --cwd is not a directory: {escape(str(cwd))}[/red]")
        sys.exit(2)

    if args.trust_project:
        os.environ["QUARTZ_TRUST_PROJECT"] = "1"

    # Probe the bind before anything is built or served: a doomed server that
    # prints a URL and then dies reads as "Quartz started" for as long as it takes
    # uvicorn to fail, which is exactly the confusion this avoids.
    if not _can_bind(args.host, args.port):
        _report_port_in_use(args.host, args.port)
        sys.exit(1)

    if args.no_auth and not _is_loopback(args.host):
        console.print(
            f"[bold yellow]Warning:[/bold yellow] binding {escape(args.host)} with --no-auth exposes Quartz "
            "to your network without authentication. "
            "Use [cyan]--host 127.0.0.1[/cyan] or omit [cyan]--no-auth[/cyan]."
        )

    from quartz.bootstrap import BootstrapOptions, build_runtime

    base_cwd = cwd

    def build(
        session_id: str | None,
        cwd: Path | None = None,
        *,
        sandbox: bool | None = None,
    ) -> Any:
        """Build the runtime for a new session (``None``) or an existing one.

        A browser tab resuming history goes through the same bootstrap the terminal
        uses, so a web session is indistinguishable on disk from a terminal session
        -- apart from `origin`, which is what lets the browser's sidebar tell its
        own sessions apart from ones started at a prompt.

        `session_cwd` is the folder to build in: the one picked in the browser for a
        *new* session, or -- on a resume -- the folder that session's own log records,
        resolved by the caller. Omitting it means the server's `--cwd`.

        `transport="web"` is what lets `/help` and `/session` answer with browser
        text instead of "run this in the terminal": it is a fact about who is drawing,
        which the session's `origin` cannot tell us (a terminal session opened in the
        browser still has `origin="cli"`).
        """
        return build_runtime(
            BootstrapOptions(
                cwd=cwd or base_cwd,
                resume_id=session_id,
                headless=False,
                plain_output=False,
                origin="web",
                transport="web",
                sandbox=args.sandbox if sandbox is None else sandbox,
                shared_resources=True,
                lazy_provider=True,
                lazy_kernel=True,
            )
        )

    from quartz.logging_config import configure_logging

    configure_logging()
    from quartz.web.auth import default_web_token_path, load_or_create_web_token

    auth_token: str | None = None
    if not args.no_auth:
        token_path = default_web_token_path()
        auth_token = load_or_create_web_token(token_path)
        console.print(f"[bold]Web auth token:[/bold] [cyan]{escape(auth_token)}[/cyan]")
        console.print(f"Token file: [dim]{escape(str(token_path))}[/dim]")
    else:
        console.print("[yellow]Web auth disabled (--no-auth).[/yellow]")

    from quartz.web.app import create_app

    app = create_app(
        build=build,
        cwd=cwd,
        dev=args.dev,
        auth_token=auth_token,
    )

    from quartz.web.reloader import RELOADED_ENV_VAR

    if args.open and os.environ.get(RELOADED_ENV_VAR) != "1":
        _open_browser_when_ready(args.host, args.port)

    import uvicorn

    should_reexec = False
    try:
        if args.reload:
            import asyncio

            from quartz.web.reloader import (
                SmartReloader,
                build_reexec_argv,
                default_reload_dir,
                has_active_turns,
                serve_with_smart_reload,
            )

            reload_dir = default_reload_dir()
            console.print(f"[dim]Smart reload enabled: watching {escape(str(reload_dir))}[/dim]")
            config = uvicorn.Config(
                app,
                host=args.host,
                port=args.port,
                log_level="info",
                ws_ping_interval=30.0,
                ws_ping_timeout=60.0,
            )
            server = uvicorn.Server(config)
            manager = getattr(getattr(app, "state", None), "manager", None)
            reloader = SmartReloader(
                watch_dirs=[reload_dir],
                is_busy=lambda: has_active_turns(manager),
                on_reload=lambda: setattr(server, "should_exit", True),
            )
            asyncio.run(serve_with_smart_reload(server, reloader))
            should_reexec = reloader.should_reexec
        else:
            uvicorn.run(
                app,
                host=args.host,
                port=args.port,
                log_level="info",
                ws_ping_interval=30.0,
                ws_ping_timeout=60.0,
            )
    except KeyboardInterrupt:
        pass
    except (OSError, SystemExit) as exc:
        # The probe passed and the bind failed anyway -- a genuine race with another
        # process, or a platform where the probe is optimistic. Same message, same
        # exit, so a race reads exactly like a conflict found up front.
        if not _is_addr_in_use(exc):
            raise
        _report_port_in_use(args.host, args.port)
        sys.exit(1)

    if should_reexec:
        from quartz.web.reloader import build_reexec_argv

        os.environ[RELOADED_ENV_VAR] = "1"
        reexec_argv = build_reexec_argv()
        os.execv(reexec_argv[0], reexec_argv)


def _handle_web_cli(argv: list[str]) -> None:
    """Run `quartz web`: the browser transport over the same core as the terminal."""
    _serve_web_app(
        argv,
        prog="quartz web",
        description="Serve the Quartz web client (one WebSocket over one AgentRuntime).",
        default_port=8765,
    )


def _open_browser_when_ready(host: str, port: int, timeout: float = 15.0) -> None:
    """Open the browser once the port accepts connections, off the main thread.

    Polling rather than opening immediately because uvicorn binds after `run` is
    called: opening first would land the user on a connection-refused page.
    """
    import socket
    import threading
    import time
    import webbrowser

    target = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url_host = f"[{target}]" if ":" in target else target
    url = f"http://{url_host}:{port}/"

    def _wait() -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((target, port), timeout=0.25):
                    webbrowser.open(url)
                    return
            except OSError:
                pass
            time.sleep(0.1)

    threading.Thread(target=_wait, name="quartz-web-open", daemon=True).start()
