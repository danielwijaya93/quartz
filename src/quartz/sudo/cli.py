"""CLI entrypoint for ``quartz sudo <req|status|setup|enroll|doctor|restart|uninstall>``."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from quartz.sudo.protocol import DEFAULT_PORT, REQ_SOCK, ipc_call

_ROOT_ACTIONS = frozenset({"setup", "enroll", "doctor", "restart", "uninstall"})


def _maybe_reexec_with_sudo(action: str, argv: list[str]) -> None:
    """Re-exec privileged ``quartz sudo`` subcommands via ``sudo`` when invoked non-root interactively."""
    if action not in _ROOT_ACTIONS:
        return
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() == 0:
        return
    if os.environ.get("QUARTZ_SUDO_NO_REEXEC") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    if shutil.which("sudo") is None:
        return
    os.execvp(
        "sudo",
        ["sudo", "PYTHONDONTWRITEBYTECODE=1", sys.executable, "-B", "-m", "quartz", "sudo", *argv],
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz sudo",
        description="Privileged command broker with Tailscale HTTPS + phone biometric (Passkey) approval",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    req_p = sub.add_parser("req", help="Request biometric-approved root execution of a command")
    req_p.add_argument("--reason", required=True, help="Human-readable reason shown on the approval page")
    req_p.add_argument("--async", dest="async_mode", action="store_true", help="Return immediately with request_id")
    req_p.add_argument("--json", dest="as_json", action="store_true", help="Print raw JSON result")
    req_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Absolute binary path and arguments (after --)")

    st_p = sub.add_parser("status", help="Check the status of a pending or completed request")
    st_p.add_argument("request_id", help="Request ID returned by --async")

    setup_p = sub.add_parser("setup", help="Install broker, systemd units, Tailscale HTTPS, and enroll passkey (root)")
    setup_p.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"Dedicated Tailscale HTTPS port (default {DEFAULT_PORT})"
    )
    setup_p.add_argument("--user", help="Unix username allowed to submit sudo requests (default: SUDO_USER)")
    setup_p.add_argument("--notify", choices=["jmap", "smtp", "webhook", "none"], help="Override wake-up notifier type")
    setup_p.add_argument("--to", dest="to_addr", help="Override wake-up recipient email")
    setup_p.add_argument("--from", dest="from_addr", help="Override wake-up sender email")
    setup_p.add_argument("--jmap-url", help="Override JMAP URL")
    setup_p.add_argument("--webhook-url", help="Webhook URL when --notify webhook")
    setup_p.add_argument("--skip-enroll", action="store_true", help="Skip passkey enrollment during setup")

    enroll_p = sub.add_parser("enroll", help="Enroll an additional phone passkey (root)")
    enroll_p.add_argument("--label", default="Phone Passkey", help="Label for this passkey")
    enroll_p.add_argument("--ttl", type=int, default=180, help="One-time enrollment link TTL in seconds")

    sub.add_parser("doctor", help="Check broker health, sockets, systemd units, Tailscale, and passkeys")

    sub.add_parser("restart", help="Restart the sudo broker and web approval daemons (root)")

    un_p = sub.add_parser("uninstall", help="Disable units and remove installed runtime (root)")
    un_p.add_argument("--purge", action="store_true", help="Also delete /etc/quartz-sudo and /var/log/quartz-sudo")

    return parser


def _handle_sudo_cli(argv: list[str]) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _maybe_reexec_with_sudo(str(args.action), argv)

    if args.action == "req":
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("Command is required (e.g. quartz sudo req --reason '...' -- /usr/bin/id)")
        try:
            res = ipc_call(
                REQ_SOCK,
                {"action": "request", "reason": args.reason, "argv": cmd, "wait": not args.async_mode},
                timeout=420.0 if not args.async_mode else 15.0,
            )
        except OSError as exc:
            sys.stderr.write(f"Error connecting to {REQ_SOCK}: {exc}\nRun `quartz sudo doctor` to check the broker.\n")
            sys.exit(1)

        if args.as_json:
            print(json.dumps(res, indent=2))
            sys.exit(0 if res.get("ok") else int(res.get("exit_code") or 1))

        if args.async_mode:
            if not res.get("ok"):
                sys.stderr.write(f"Error: {res.get('error')}\n")
                sys.exit(1)
            print(f"pending {res['request_id']} {res.get('url', '')}")
            return

        if res.get("stdout"):
            sys.stdout.write(str(res["stdout"]))
        if res.get("stderr"):
            sys.stderr.write(str(res["stderr"]))
        if not res.get("ok"):
            if res.get("error"):
                sys.stderr.write(f"Error: {res['error']}\n")
            sys.exit(int(res.get("exit_code") or 1))
        sys.exit(int(res.get("exit_code", 0)))

    if args.action == "status":
        try:
            res = ipc_call(REQ_SOCK, {"action": "status", "request_id": args.request_id}, timeout=15.0)
        except OSError as exc:
            sys.stderr.write(f"Error connecting to {REQ_SOCK}: {exc}\nRun `quartz sudo doctor` to check the broker.\n")
            sys.exit(1)
        print(json.dumps(res, indent=2))
        sys.exit(0 if res.get("ok") else 1)

    if args.action == "setup":
        from quartz.sudo.setup import run_setup

        sys.exit(
            run_setup(
                port=args.port,
                user=args.user,
                notify_type=args.notify,
                to_addr=args.to_addr,
                from_addr=args.from_addr,
                jmap_url=args.jmap_url,
                webhook_url=args.webhook_url,
                skip_enroll=args.skip_enroll,
            )
        )

    if args.action == "enroll":
        from quartz.sudo.setup import run_enroll

        sys.exit(run_enroll(label=args.label, ttl_s=args.ttl))

    if args.action == "doctor":
        from quartz.sudo.setup import run_doctor

        sys.exit(run_doctor())

    if args.action == "restart":
        from quartz.sudo.setup import run_restart

        sys.exit(run_restart())

    if args.action == "uninstall":
        from quartz.sudo.setup import run_uninstall

        sys.exit(run_uninstall(purge=args.purge))
