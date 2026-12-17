"""CLI entrypoint for `quartz serve`."""

from __future__ import annotations

import argparse
import ipaddress
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import FrameType
from urllib.parse import urlencode

from quartz.logging_config import configure_logging
from quartz.server.app import create_app
from quartz.server.auth import ServerAuth, load_or_create_token
from quartz.server.events import EventBroker
from quartz.server.terminal import TerminalManager

_TAILSCALE_SOCKET_CANDIDATES: tuple[Path, ...] = (
    Path("/var/run/tailscaled.socket"),
    Path("/run/tailscale/tailscaled.sock"),
)


def _run_tailscale_ip(cmd: list[str], *, timeout: float = 2.0) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                ip = line.strip()
                if not ip:
                    continue
                try:
                    ipaddress.IPv4Address(ip)
                except ValueError:
                    continue
                return ip
    except Exception:
        return None
    return None


def _detect_tailscale_ip() -> str | None:
    if not shutil.which("tailscale"):
        return None
    commands: list[list[str]] = []
    for sock in _TAILSCALE_SOCKET_CANDIDATES:
        try:
            if sock.is_socket():
                commands.append(["tailscale", f"--socket={sock}", "ip", "-4"])
        except OSError:
            continue
    commands.append(["tailscale", "ip", "-4"])
    for cmd in commands:
        if ip := _run_tailscale_ip(cmd):
            return ip
    return None


def _build_serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz serve",
        description="Run the Quartz PTY + file/notification server for mobile/web clients.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (default: 127.0.0.1; use --tailscale for Tailscale IP or 0.0.0.0 for all interfaces).",
    )
    parser.add_argument(
        "--tailscale",
        action="store_true",
        help="Bind directly to this machine's Tailscale IPv4 address (recommended for mobile access).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port (default: 8765).",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Default workspace directory for new terminals (default: current directory).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Explicit bearer token (default: QUARTZ_SERVER_TOKEN or ~/.quartz/server.json).",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        help="Disable bearer token authentication (only recommended for localhost).",
    )
    parser.add_argument(
        "--print-token",
        action="store_true",
        help="Print the server bearer token and exit.",
    )
    parser.add_argument(
        "--qr",
        action="store_true",
        help="Print a scannable pairing QR code for the Android app and exit.",
    )
    return parser


def _build_pairing_uri(url: str, token: str, *, name: str | None = None) -> str:
    params: dict[str, str] = {"url": url.rstrip("/")}
    if token:
        params["token"] = token
    host_label = (name or socket.gethostname()).strip()
    if host_label:
        params["name"] = host_label
    return f"quartz://pair?{urlencode(params)}"


def _print_pairing_qr(pair_uri: str) -> None:
    import segno

    qr = segno.make(pair_uri, error="l")
    print("\n  Scan with Quartz Android app (or paste link):")
    qr.terminal(compact=True)
    print(f"  Pair link:     {pair_uri}\n")


def _resolve_bind_host(host_arg: str | None, *, tailscale: bool) -> tuple[str, str | None]:
    ts_ip = _detect_tailscale_ip()
    if tailscale:
        if host_arg is not None:
            raise ValueError("Cannot combine --tailscale with an explicit --host.")
        if not ts_ip:
            raise ValueError("Tailscale IPv4 address not detected. Is Tailscale running?")
        return ts_ip, ts_ip
    return (host_arg or "127.0.0.1"), ts_ip


def _handle_serve_cli(argv: list[str]) -> None:
    parser = _build_serve_parser()
    args = parser.parse_args(argv)

    token = args.token.strip() if args.token else load_or_create_token()
    if args.print_token:
        print(token)
        return

    try:
        bind_host, ts_ip = _resolve_bind_host(args.host, tailscale=bool(args.tailscale))
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)

    if args.qr:
        qr_host = ts_ip if (bind_host in ("0.0.0.0", "::", "127.0.0.1") and ts_ip) else bind_host
        pair_url = f"http://{qr_host}:{args.port}"
        pair_uri = _build_pairing_uri(pair_url, "" if args.no_auth else token)
        _print_pairing_qr(pair_uri)
        return

    configure_logging()
    default_cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    if not default_cwd.is_dir():
        sys.stderr.write(f"Error: workspace directory does not exist: {default_cwd}\n")
        sys.exit(2)

    auth = ServerAuth(token, disabled=bool(args.no_auth))
    broker = EventBroker()
    terminals = TerminalManager(default_cwd=default_cwd, broker=broker)
    app = create_app(terminals=terminals, broker=broker, auth=auth)

    print(f"Quartz server starting (cwd: {default_cwd})")
    if bind_host in ("127.0.0.1", "localhost", "::1"):
        print(f"  Local URL:     http://127.0.0.1:{args.port}/")
    elif bind_host in ("0.0.0.0", "::"):
        print(f"  Local URL:     http://127.0.0.1:{args.port}/")
        if ts_ip:
            print(f"  Tailscale URL: http://{ts_ip}:{args.port}/")
        print("  Warning:       Bound to all interfaces (0.0.0.0). Prefer --tailscale on untrusted networks.")
    else:
        label = "Tailscale URL" if ts_ip and bind_host == ts_ip else "Server URL"
        print(f"  {label}: http://{bind_host}:{args.port}/")

    if auth.disabled:
        print("  Auth:          DISABLED (--no-auth)")
        if bind_host not in ("127.0.0.1", "localhost", "::1"):
            print("  Warning:       Running --no-auth on a non-loopback interface is insecure!")
    else:
        print(f"  Bearer token:  {token}")
        print("  (Stored in ~/.quartz/server.json; use `quartz serve --print-token` or `--qr` anytime)")

    if bind_host not in ("127.0.0.1", "localhost", "::1"):
        qr_host = ts_ip if (bind_host in ("0.0.0.0", "::") and ts_ip) else bind_host
        pair_uri = _build_pairing_uri(f"http://{qr_host}:{args.port}", "" if auth.disabled else token)
        _print_pairing_qr(pair_uri)

    import uvicorn

    class _QuartzServer(uvicorn.Server):
        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            broker.close_threadsafe()
            terminals.initiate_shutdown()
            super().handle_exit(sig, frame)

    config = uvicorn.Config(
        app,
        host=bind_host,
        port=args.port,
        log_level="warning",
        timeout_keep_alive=60,
        timeout_graceful_shutdown=2,
    )
    _QuartzServer(config).run()
