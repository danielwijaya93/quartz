"""CLI entrypoint for `quartz serve`."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from quartz.logging_config import configure_logging
from quartz.server.app import create_app
from quartz.server.auth import ServerAuth, load_or_create_token
from quartz.server.events import EventBroker
from quartz.server.terminal import TerminalManager


def _detect_tailscale_ip() -> str | None:
    if not shutil.which("tailscale"):
        return None
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                ip = line.strip()
                if ip:
                    return ip
    except Exception:
        return None
    return None


def _build_serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz serve",
        description="Run the Quartz PTY + file/notification server for mobile/web clients.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Bind host (default: 0.0.0.0; use 127.0.0.1 for local-only or Termux).",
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
    return parser


def _handle_serve_cli(argv: list[str]) -> None:
    parser = _build_serve_parser()
    args = parser.parse_args(argv)

    token = args.token.strip() if args.token else load_or_create_token()
    if args.print_token:
        print(token)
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

    ts_ip = _detect_tailscale_ip()
    print(f"Quartz server starting (cwd: {default_cwd})")
    print(f"  Local URL:     http://127.0.0.1:{args.port}/")
    if ts_ip and args.host in ("0.0.0.0", "::", ts_ip):
        print(f"  Tailscale URL: http://{ts_ip}:{args.port}/")
    if auth.disabled:
        print("  Auth:          DISABLED (--no-auth)")
    else:
        print(f"  Bearer token:  {token}")
        print("  (Stored in ~/.quartz/server.json; use `quartz serve --print-token` to view again)")

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
