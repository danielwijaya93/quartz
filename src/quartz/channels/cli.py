"""CLI entrypoint for `quartz channel` (email daemon, status, systemd unit)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import shlex
import shutil
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from quartz.channels._common import SYSTEMD_UNIT_NAME, reject_newlines, sanitize_url
from quartz.channels.config import get_channel_entry, list_channel_entries, save_channel_entry
from quartz.channels.jmap import DEFAULT_PASSWORD_FILE

if TYPE_CHECKING:
    from quartz.channels.gateway import ChannelGateway
    from quartz.channels.types import ChannelAdapter

__all__ = [
    "_handle_channel_cli",
    "build_channel_adapter",
    "build_parser",
    "render_systemd_unit",
]

DEFAULT_STATE_DB = Path.home() / ".quartz" / "channels" / "state.db"
DEFAULT_ACP_STATE_DB = Path.home() / ".quartz" / "channels" / "agy-state.db"
SUPPORTED_TRANSPORTS = ("jmap",)


def _add_transport_options(
    parser: argparse.ArgumentParser,
    *,
    for_systemd: bool = False,
    default_state_db: bool = True,
) -> None:
    default_transport = (os.getenv("QUARTZ_CHANNEL_TRANSPORT") or "jmap").strip().lower()
    parser.add_argument(
        "--transport",
        choices=SUPPORTED_TRANSPORTS,
        default=default_transport,
        help="Email channel transport backend (default: QUARTZ_CHANNEL_TRANSPORT or 'jmap').",
    )
    parser.add_argument(
        "--inbox",
        default=os.getenv("QUARTZ_CHANNEL_INBOX"),
        help="Email inbox ID/address (or QUARTZ_CHANNEL_INBOX).",
    )
    parser.add_argument(
        "--jmap-url",
        default=os.getenv("QUARTZ_JMAP_URL"),
        help="JMAP server base URL or session URL (required when --transport jmap; or QUARTZ_JMAP_URL).",
    )
    parser.add_argument(
        "--jmap-username",
        default=os.getenv("QUARTZ_JMAP_USERNAME"),
        help="JMAP login username (defaults to --inbox; or QUARTZ_JMAP_USERNAME).",
    )
    parser.add_argument(
        "--password-file",
        type=Path,
        default=DEFAULT_PASSWORD_FILE,
        help=f"Path to file containing JMAP password (default: {DEFAULT_PASSWORD_FILE}).",
    )
    parser.add_argument(
        "--max-attachment-mb",
        type=float,
        default=None,
        help="Max attachment size in MB for JMAP inbound/outbound (default: adapter default, 50 MB).",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=DEFAULT_STATE_DB if (default_state_db and not for_systemd) else None,
        help=f"SQLite state database path (default: {DEFAULT_STATE_DB}, or {DEFAULT_ACP_STATE_DB} with --acp-direct).",
    )
    if not for_systemd:
        parser.add_argument(
            "--insecure-tls",
            action="store_true",
            default=False,
            help="Disable TLS certificate verification for JMAP local dev testing (UNSAFE).",
        )


def _add_email_options(parser: argparse.ArgumentParser, *, for_systemd: bool = False) -> None:
    _add_transport_options(parser, for_systemd=for_systemd, default_state_db=False)
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        help="Allowed sender email address (repeatable; falls back to QUARTZ_CHANNEL_ALLOW comma-separated).",
    )
    parser.add_argument(
        "--internal-domain",
        action="append",
        default=[],
        help="Domain whose locally submitted mail may lack Authentication-Results (repeatable; defaults to the inbox domain). Excused only when the header is entirely absent and the sender is allowlisted.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=Path.home(),
        help="Working directory for Quartz sessions (default: home directory).",
    )
    parser.add_argument("--provider", default=None, help="LLM provider override.")
    parser.add_argument("--model", default=None, help="Model override.")
    parser.add_argument("--effort", default=None, help="Reasoning effort override.")
    parser.add_argument(
        "--acp-direct",
        action="store_true",
        default=False,
        help="Forward email turns directly to the configured ACP agent instead of the Quartz LLM loop.",
    )
    parser.add_argument(
        "--idle-minutes",
        type=float,
        default=None if for_systemd else 30.0,
        help="Idle timeout in minutes before closing an inactive thread session (default: 30).",
    )
    parser.add_argument(
        "--catchup-seconds",
        type=float,
        default=None if for_systemd else 300.0,
        help="Periodic catch-up poll interval in seconds (default: 300).",
    )
    parser.add_argument(
        "--max-replies",
        "--max-replies-per-hour",
        dest="max_replies_per_hour",
        type=int,
        default=None if for_systemd else 10,
        help="Maximum outbound replies allowed per rolling burst window per thread (default: 10).",
    )
    parser.add_argument(
        "--rate-limit-window-seconds",
        type=float,
        default=None if for_systemd else 300.0,
        help="Rolling circuit-breaker window in seconds for --max-replies (default: 300 = 5m).",
    )
    parser.add_argument(
        "--ack-after-seconds",
        type=float,
        default=None,
        help=(
            "Send a short 'still working' reply if a turn runs longer than N seconds (0 disables; "
            "default: email_ack_after_seconds in ~/.quartz/config.json, currently 300)"
        ),
    )
    if not for_systemd:
        parser.add_argument(
            "--allow-unauthenticated",
            action="store_true",
            default=False,
            help="Allow messages lacking authentication checks (UNSAFE).",
        )
        parser.add_argument(
            "--process-backlog",
            action="store_true",
            default=False,
            help="Process existing inbox history on first startup instead of starting from a clean baseline.",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz channel",
        description="Manage Quartz external communication channel gateways.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    email_parser = sub.add_parser(
        "email",
        aliases=["run"],
        help="Run the email channel gateway daemon (JMAP).",
    )
    _add_email_options(email_parser)

    send_parser = sub.add_parser(
        "send",
        help="Send a proactive email starting a new thread and optionally bind it to a session.",
    )
    _add_transport_options(send_parser)
    send_parser.add_argument(
        "--to",
        default=None,
        help="Recipient email address (defaults to QUARTZ_CHANNEL_TO or first QUARTZ_CHANNEL_ALLOW entry).",
    )
    send_parser.add_argument(
        "--subject",
        required=True,
        help="Subject line for the new email thread.",
    )
    send_parser.add_argument(
        "--body",
        default=None,
        help="Plain-text/Markdown body (omit or pass '-' to read from stdin).",
    )
    send_parser.add_argument(
        "--attach",
        action="append",
        type=Path,
        default=[],
        help="Local file path to attach (repeatable).",
    )
    send_parser.add_argument(
        "--session-id",
        default=None,
        help="Bind the new thread to this Quartz session ID in state.db.",
    )
    send_parser.add_argument(
        "--bind-current-session",
        action="store_true",
        default=False,
        help="Bind to QUARTZ_SESSION_ID from the environment when --session-id is not provided.",
    )

    status_parser = sub.add_parser(
        "status",
        help="Show known channel threads from the state database.",
    )
    status_parser.add_argument(
        "--state-db",
        type=Path,
        default=DEFAULT_STATE_DB,
        help=f"SQLite state database path (default: {DEFAULT_STATE_DB}).",
    )

    systemd_parser = sub.add_parser(
        "systemd",
        help="Render or install a systemd user service for the email gateway.",
    )
    _add_email_options(systemd_parser, for_systemd=True)
    systemd_parser.add_argument(
        "--unit-name",
        default=None,
        help="Systemd unit file name (defaults to the email unit, or an ACP-specific unit with --acp-direct).",
    )
    systemd_parser.add_argument(
        "--install",
        action="store_true",
        default=False,
        help="Write the systemd user unit and print enable instructions.",
    )

    doctor_parser = sub.add_parser(
        "doctor",
        help="Run end-to-end health checks on your email channel setup (auto-detects systemd config).",
    )
    doctor_parser.add_argument(
        "--transport",
        choices=SUPPORTED_TRANSPORTS,
        default=None,
        help="Override detected transport backend (jmap).",
    )
    doctor_parser.add_argument("--inbox", default=None, help="Override detected inbox address.")
    doctor_parser.add_argument("--jmap-url", default=None, help="Override detected JMAP server URL.")
    doctor_parser.add_argument("--jmap-username", default=None, help="Override detected JMAP login username.")
    doctor_parser.add_argument("--password-file", type=Path, default=None, help="Override JMAP password file.")
    doctor_parser.add_argument("--state-db", type=Path, default=None, help="Override channel state.db path.")
    doctor_parser.add_argument("--allow", action="append", default=[], help="Allowed sender (repeatable).")
    doctor_parser.add_argument(
        "--insecure-tls",
        action="store_true",
        default=False,
        help="Disable TLS verification during checks (UNSAFE; local dev only).",
    )
    doctor_parser.add_argument(
        "--send-test",
        action="store_true",
        default=False,
        help="Send a live Stage 3 smoke-test email to verify end-to-end delivery.",
    )
    doctor_parser.add_argument("--to", default=None, help="Recipient for --send-test.")
    doctor_parser.add_argument(
        "--unit-path",
        type=Path,
        default=None,
        help="Path to quartz-channel-email.service for auto-discovery.",
    )
    doctor_parser.add_argument(
        "--plist-path",
        type=Path,
        default=None,
        help="Path to com.quartz.channel.email.plist for macOS launchd auto-discovery.",
    )
    doctor_parser.add_argument(
        "--no-local-ports",
        action="store_true",
        default=False,
        help="Skip local listening port checks (useful for remote-only hosts).",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    setup_parser = sub.add_parser(
        "setup",
        help="Interactive or scripted wizard to set up private Stalwart (native/Docker) or remote node.",
    )
    setup_parser.add_argument(
        "--mode",
        choices=("stalwart-native", "stalwart-docker", "remote-node"),
        default=None,
        help="Setup mode (default: prompts interactively).",
    )
    setup_parser.add_argument("--hostname", default=None, help="Stalwart server FQDN (e.g. host.tailnet.ts.net).")
    setup_parser.add_argument(
        "--domain",
        default=None,
        help="Private mail domain (inferred from --inbox/--user-email or defaults to example.internal).",
    )
    setup_parser.add_argument("--user-email", default=None, help="Your personal allowed sender email.")
    setup_parser.add_argument("--inbox", default=None, help="Local Quartz machine inbox address.")
    setup_parser.add_argument(
        "--extra-inbox",
        action="append",
        default=[],
        help="Additional machine inbox to provision on Stalwart (repeatable, e.g. macmini@example.internal).",
    )
    setup_parser.add_argument(
        "--https-port",
        type=int,
        default=None,
        help="Override Stalwart HTTPS listener port (auto-detects 8444 vs 443).",
    )
    setup_parser.add_argument(
        "--reset",
        action="store_true",
        default=False,
        help="Back up and wipe existing Stalwart data/config before provisioning from scratch.",
    )
    setup_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=False,
        help="Accept defaults without interactive prompts.",
    )
    setup_parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for generated scripts and credential files (default: ~/.quartz/channels).",
    )
    setup_parser.add_argument(
        "--no-install-service",
        action="store_true",
        default=False,
        help="Do not write the systemd/launchd service file automatically.",
    )
    setup_parser.add_argument(
        "--webmail",
        action="store_true",
        default=None,
        help="Also install and configure optional quartz-mail JMAP webmail at /mail.",
    )
    setup_parser.add_argument(
        "--webmail-port",
        type=int,
        default=8505,
        help="Local port for quartz-mail webmail when --webmail is enabled (default: 8505).",
    )
    setup_parser.add_argument(
        "--acp-direct",
        action="store_true",
        default=False,
        help="Configure a dedicated --acp-direct gateway service (separate unit/plist and state DB).",
    )

    add_acct_parser = sub.add_parser(
        "add-account",
        help="Create a new Stalwart mailbox (e.g. for a second machine) without touching existing accounts.",
    )
    add_acct_parser.add_argument(
        "account",
        help="New mailbox address or local name (e.g. macmini@example.internal or macmini).",
    )
    add_acct_parser.add_argument(
        "--hostname",
        default=None,
        help="Stalwart server FQDN (auto-detected from local setup or Tailscale).",
    )
    add_acct_parser.add_argument(
        "--domain",
        default=None,
        help="Mail domain (auto-detected from account address or existing local setup).",
    )
    add_acct_parser.add_argument(
        "--user-email",
        default=None,
        help="Allowed personal sender email for the printed remote-node setup command.",
    )
    add_acct_parser.add_argument(
        "--description",
        default="Remote Quartz daemon",
        help="Human-readable account description in Stalwart (default: Remote Quartz daemon).",
    )
    add_acct_parser.add_argument(
        "--mode",
        choices=("stalwart-native", "stalwart-docker"),
        default=None,
        help="Override Stalwart deployment mode (auto-detected from ~/.quartz/channels).",
    )
    add_acct_parser.add_argument(
        "--reset-password",
        action="store_true",
        default=False,
        help="Rotate password if the account already exists instead of failing safely.",
    )
    add_acct_parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for generated scripts and credentials (default: ~/.quartz/channels).",
    )

    provision_parser = sub.add_parser(
        "provision-stalwart",
        help="Run unattended Stalwart 1.3+ JMAP bootstrap or configuration from a 0600 spec file.",
    )
    provision_parser.add_argument(
        "--phase",
        choices=("bootstrap", "configure", "add-accounts"),
        required=True,
        help="Provisioning phase to execute against Stalwart recovery mode.",
    )
    provision_parser.add_argument(
        "--allow-update",
        action="store_true",
        default=False,
        help="For --phase add-accounts, allow rotating passwords on existing accounts.",
    )
    provision_parser.add_argument(
        "--spec",
        type=Path,
        required=True,
        help="Path to the 0600 JSON provision spec file.",
    )
    provision_parser.add_argument(
        "--url",
        default="http://127.0.0.1:18080",
        help="Stalwart recovery mode base URL (default: http://127.0.0.1:18080).",
    )
    provision_parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Seconds to wait for Stalwart recovery JMAP endpoint (default: 20).",
    )
    return parser


def _resolve_transport(args: argparse.Namespace, parser: argparse.ArgumentParser | None = None) -> str:
    transport = str(getattr(args, "transport", None) or "jmap").strip().lower()
    if parser is not None and transport not in SUPPORTED_TRANSPORTS:
        parser.error(f"Unsupported transport {transport!r}. Choose one of: {', '.join(SUPPORTED_TRANSPORTS)}.")
    return transport


def _resolve_allowlist(explicit: list[str]) -> list[str]:
    senders = [s.strip().lower() for s in explicit if s.strip()]
    if not senders:
        env_raw = os.getenv("QUARTZ_CHANNEL_ALLOW", "")
        senders = [s.strip().lower() for s in env_raw.split(",") if s.strip()]
    return senders


def _resolve_internal_domains(args: argparse.Namespace, inbox: str) -> list[str]:
    """Normalise --internal-domain values; default to the inbox domain."""
    raw_values = list(getattr(args, "internal_domain", []) or [])
    domains: list[str] = []
    for raw in raw_values:
        value = str(raw).strip().lower().rstrip(".")
        if "@" in value:
            value = value.rsplit("@", 1)[-1]
        value = value.strip().strip("@")
        if value and value not in domains:
            domains.append(value)
    if raw_values:
        # Explicitly specified (even if all values were empty): respect it
        # as-is, so `--internal-domain ""` disables the exception entirely.
        return domains
    if "@" in inbox:
        inbox_domain = inbox.strip().lower().rsplit("@", 1)[-1].rstrip(".")
        if inbox_domain:
            domains.append(inbox_domain)
    return domains


def _require_inbox_and_allow(parser: argparse.ArgumentParser, args: argparse.Namespace) -> tuple[str, list[str]]:
    inbox = (args.inbox or "").strip()
    if not inbox:
        parser.error("--inbox is required (or set QUARTZ_CHANNEL_INBOX).")
    senders = _resolve_allowlist(args.allow)
    if not senders:
        parser.error("At least one allowed sender is required via --allow or QUARTZ_CHANNEL_ALLOW.")
    return inbox, senders


def _validate_positive_finite(parser: argparse.ArgumentParser, flag: str, value: float | None) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0:
        parser.error(f"{flag} must be a finite number greater than 0.")
    return value


def _validate_non_negative_finite(parser: argparse.ArgumentParser, flag: str, value: float | None) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value) or value < 0:
        parser.error(f"{flag} must be a finite number >= 0.")
    return value


def _validate_max_attachment_mb(parser: argparse.ArgumentParser, value: float | None) -> int | None:
    validated = _validate_positive_finite(parser, "--max-attachment-mb", value)
    if validated is None:
        return None
    return max(1, int(validated * 1024 * 1024))


def _reject_unit_newlines(name: str, value: str) -> str:
    return reject_newlines(name, value)


def _sanitize_url_for_display(url: str) -> str:
    return sanitize_url(url) or url.strip()


def build_channel_adapter(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    inbox: str,
) -> ChannelAdapter:
    """Construct the configured :class:`ChannelAdapter` for `quartz channel` commands."""
    _resolve_transport(args, parser)
    from quartz.channels.jmap import DEFAULT_MAX_ATTACHMENT_BYTES, JmapAdapter, JmapConfig, load_password

    jmap_url = (getattr(args, "jmap_url", None) or "").strip()
    if not jmap_url:
        parser.error("--jmap-url is required when --transport jmap (or set QUARTZ_JMAP_URL).")
    max_bytes = _validate_max_attachment_mb(parser, getattr(args, "max_attachment_mb", None))
    effective_max = max_bytes if max_bytes is not None else DEFAULT_MAX_ATTACHMENT_BYTES
    username = (getattr(args, "jmap_username", None) or "").strip() or inbox
    password = load_password(password_file=getattr(args, "password_file", None))
    insecure_tls = bool(getattr(args, "insecure_tls", False))
    if insecure_tls:
        print(
            "WARNING: --insecure-tls is enabled. TLS certificate verification is DISABLED for JMAP!",
            file=sys.stderr,
        )
    config = JmapConfig(
        server_url=jmap_url,
        username=username,
        password=password,
        self_address=inbox,
        max_attachment_bytes=effective_max,
        max_inbound_attachment_bytes=effective_max,
        verify_tls=not insecure_tls,
    )
    return JmapAdapter(config)


def render_systemd_unit(
    *,
    inbox: str,
    allowed_senders: list[str],
    cwd: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    idle_minutes: float | None = None,
    catchup_seconds: float | None = None,
    max_replies_per_hour: int | None = None,
    rate_limit_window_seconds: float | None = None,
    ack_after_seconds: float | None = None,
    state_db: Path | None = None,
    executable: str = "quartz",
    transport: str = "jmap",
    jmap_url: str | None = None,
    jmap_username: str | None = None,
    password_file: Path = DEFAULT_PASSWORD_FILE,
    max_attachment_mb: float | None = None,
    internal_domains: list[str] | None = None,
    acp_direct: bool = False,
) -> str:
    """Render a systemd user service unit for `quartz channel email` without embedding secrets."""
    work_dir = cwd if cwd is not None else Path.home()
    _reject_unit_newlines("inbox", inbox)
    for sender in allowed_senders:
        _reject_unit_newlines("allowed_senders", sender)
    for domain in internal_domains or []:
        _reject_unit_newlines("internal_domains", domain)
    _reject_unit_newlines("cwd", str(work_dir))
    _reject_unit_newlines("password_file", str(password_file))
    _reject_unit_newlines("executable", executable)
    if provider is not None:
        _reject_unit_newlines("provider", provider)
    if model is not None:
        _reject_unit_newlines("model", model)
    if effort is not None:
        _reject_unit_newlines("effort", effort)
    if state_db is not None:
        _reject_unit_newlines("state_db", str(state_db))
    if jmap_url is not None:
        _reject_unit_newlines("jmap_url", jmap_url)
    if jmap_username is not None:
        _reject_unit_newlines("jmap_username", jmap_username)
    if idle_minutes is not None and (not math.isfinite(idle_minutes) or idle_minutes <= 0):
        raise ValueError("idle_minutes must be greater than 0")
    if catchup_seconds is not None and (not math.isfinite(catchup_seconds) or catchup_seconds <= 0):
        raise ValueError("catchup_seconds must be greater than 0")
    if ack_after_seconds is not None and (not math.isfinite(ack_after_seconds) or ack_after_seconds < 0):
        raise ValueError("ack_after_seconds must be >= 0")

    if transport.strip().lower() != "jmap":
        raise ValueError(f"Unsupported transport: {transport!r}")
    url = (jmap_url or "").strip()
    if not url:
        raise ValueError("jmap_url is required when transport='jmap'")
    parsed_url = urlsplit(url)
    if parsed_url.username is not None or parsed_url.password is not None:
        raise ValueError("jmap_url must not contain embedded credentials; use --jmap-username and --password-file")
    if max_attachment_mb is not None and (not math.isfinite(max_attachment_mb) or max_attachment_mb <= 0):
        raise ValueError("max_attachment_mb must be greater than 0")
    cmd = [
        executable,
        "channel",
        "email",
        "--transport",
        "jmap",
        "--inbox",
        inbox,
        "--jmap-url",
        url,
        "--password-file",
        str(password_file),
        "--cwd",
        str(work_dir),
    ]
    if acp_direct:
        cmd.append("--acp-direct")
    username = (jmap_username or "").strip()
    if username and username != inbox:
        cmd.extend(["--jmap-username", username])
    if max_attachment_mb is not None:
        cmd.extend(["--max-attachment-mb", str(max_attachment_mb)])

    for sender in allowed_senders:
        cmd.extend(["--allow", sender])
    for domain in internal_domains or []:
        cmd.extend(["--internal-domain", domain])
    if provider:
        cmd.extend(["--provider", provider])
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    if idle_minutes is not None:
        cmd.extend(["--idle-minutes", str(idle_minutes)])
    if catchup_seconds is not None:
        cmd.extend(["--catchup-seconds", str(catchup_seconds)])
    if max_replies_per_hour is not None:
        cmd.extend(["--max-replies-per-hour", str(max_replies_per_hour)])
    if rate_limit_window_seconds is not None:
        cmd.extend(["--rate-limit-window-seconds", str(rate_limit_window_seconds)])
    if ack_after_seconds is not None:
        cmd.extend(["--ack-after-seconds", str(ack_after_seconds)])
    if state_db is not None:
        cmd.extend(["--state-db", str(state_db)])

    wd_str = str(work_dir).replace("%", "%%")
    if " " in wd_str:
        wd_quoted = wd_str.replace("\\", "\\\\").replace('"', '\\"')
        wd_line = f'WorkingDirectory="{wd_quoted}"'
    else:
        wd_line = f"WorkingDirectory={wd_str}"
    exec_start = shlex.join(cmd).replace("\\", "\\\\").replace("%", "%%")
    return "\n".join(
        [
            "[Unit]",
            "Description=Quartz Email Channel Gateway",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            wd_line,
            "Environment=MALLOC_ARENA_MAX=2",
            f"ExecStart={exec_start}",
            "Restart=always",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


async def _run_gateway_with_signals(gateway: ChannelGateway, acp_manager: Any = None) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def _request_stop() -> None:
        if task is not None and not task.done():
            task.cancel()

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, ValueError):
            loop.add_signal_handler(sig, _request_stop)
            installed_signals.append(sig)

    try:
        await gateway.run()
    except asyncio.CancelledError:
        pass
    finally:
        for sig in installed_signals:
            with suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(sig)
        from quartz.mcp.pool import aclose_shared_host_mcp_pool
        from quartz.providers.http_pool import close_shared_async_http_clients

        if acp_manager is not None:
            with suppress(Exception):
                await acp_manager.aclose()
        with suppress(Exception):
            await aclose_shared_host_mcp_pool()
        with suppress(Exception):
            await close_shared_async_http_clients()


_STDERR_HANDLER_ATTR = "_quartz_channel_stderr_handler"


def _attach_channel_stderr_logging() -> None:
    """Mirror `quartz.channels` INFO logs to stderr (idempotent) for terminal & systemd journal."""
    ch_logger = logging.getLogger("quartz.channels")
    for existing in ch_logger.handlers:
        if getattr(existing, _STDERR_HANDLER_ATTR, False):
            return
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", "%H:%M:%S"))
    setattr(handler, _STDERR_HANDLER_ATTR, True)
    if ch_logger.level == logging.NOTSET or ch_logger.level > logging.INFO:
        ch_logger.setLevel(logging.INFO)
    ch_logger.addHandler(handler)
    acp_logger = logging.getLogger("quartz.acp")
    acp_logger.propagate = False
    if acp_logger.level == logging.NOTSET or acp_logger.level > logging.INFO:
        acp_logger.setLevel(logging.INFO)
    acp_logger.addHandler(handler)


def _run_email_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from quartz.channels.gateway import ChannelGateway, GatewayConfig
    from quartz.channels.guard import InboundGuard
    from quartz.channels.store import ChannelStore
    from quartz.logging_config import configure_logging
    from quartz.mcp.pool import close_shared_host_mcp_pool

    configure_logging()
    _attach_channel_stderr_logging()
    inbox, senders = _require_inbox_and_allow(parser, args)
    _validate_positive_finite(parser, "--idle-minutes", args.idle_minutes)
    _validate_positive_finite(parser, "--catchup-seconds", args.catchup_seconds)
    _validate_non_negative_finite(parser, "--ack-after-seconds", getattr(args, "ack_after_seconds", None))
    if args.allow_unauthenticated:
        print(
            "WARNING: --allow-unauthenticated is enabled. Unauthenticated emails may spoof allowed senders!",
            file=sys.stderr,
        )

    transport = _resolve_transport(args, parser)
    state_db = _resolve_state_db(args, for_systemd=False) or DEFAULT_STATE_DB
    loop_fn = None
    runtime_factory = None
    acp_manager = None
    if getattr(args, "acp_direct", False):
        from quartz.acp.config import load_acp_config
        from quartz.acp.manager import AgyManager
        from quartz.core.acp_loop import make_direct_loop, make_direct_runtime_factory

        acp_config = load_acp_config()
        if not acp_config.enabled:
            parser.error("--acp-direct requires ACP enabled in ~/.quartz/acp.json")
        acp_manager = AgyManager(cwd=args.cwd, config=acp_config)
        loop_fn = make_direct_loop(acp_manager)
        runtime_factory = make_direct_runtime_factory(args.cwd)
    adapter = build_channel_adapter(parser, args, inbox=inbox)
    store = ChannelStore(state_db)
    internal_domains = _resolve_internal_domains(args, inbox)
    if internal_domains and not args.allow_unauthenticated:
        print(
            "WARNING: allowlisted mail from internal domain(s) "
            f"{', '.join(internal_domains)} with no Authentication-Results header "
            "will be accepted without sender authentication. Restrict "
            "unauthenticated SMTP submission on your mail server, or pass "
            "--internal-domain with an explicit empty value to disable.",
            file=sys.stderr,
        )
    window_s = float(getattr(args, "rate_limit_window_seconds", 300.0) or 300.0)
    guard = InboundGuard(
        self_address=inbox,
        allowlist=senders,
        require_auth=not args.allow_unauthenticated,
        max_replies_per_window=args.max_replies_per_hour,
        rate_limit_window_s=window_s,
        internal_domains=internal_domains,
    )
    config = GatewayConfig(
        cwd=args.cwd,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        idle_timeout_s=args.idle_minutes * 60.0,
        catchup_interval_s=args.catchup_seconds,
        max_replies_per_hour=args.max_replies_per_hour,
        rate_limit_window_s=window_s,
        ack_after_seconds=(
            float(args.ack_after_seconds) if getattr(args, "ack_after_seconds", None) is not None else None
        ),
        # ACP-direct (agy) turns stream cron progress segments mid-turn; email each
        # completed segment on the same thread instead of burying it in the final reply.
        interim_segment_quiet_seconds=(15.0 if getattr(args, "acp_direct", False) else None),
        process_backlog=args.process_backlog,
    )
    server_info = f", server={_sanitize_url_for_display(args.jmap_url)}" if args.jmap_url else ""
    print(
        f"quartz channel email listening on {inbox} "
        f"(transport={transport}{server_info}, allow={', '.join(senders)}, state={state_db}) — Ctrl-C to stop",
        file=sys.stderr,
        flush=True,
    )
    gateway = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=config,
        runtime_factory=runtime_factory,
        loop_fn=loop_fn,
    )
    try:
        asyncio.run(_run_gateway_with_signals(gateway, acp_manager=acp_manager))
    finally:
        if acp_manager is not None:
            with suppress(Exception):
                acp_manager.kill_sync()
        with suppress(Exception):
            close_shared_host_mcp_pool()


def _run_status_command(args: argparse.Namespace) -> None:
    from quartz.channels.store import ChannelStore

    db_paths: list[Path] = []
    if args.state_db != DEFAULT_STATE_DB:
        db_paths.append(Path(args.state_db))
    else:
        for entry in list_channel_entries().values():
            raw_db = entry.get("state_db")
            if isinstance(raw_db, str) and raw_db.strip():
                p = Path(raw_db).expanduser()
                if p.is_file() and p not in db_paths:
                    db_paths.append(p)
        if not db_paths:
            db_paths.append(DEFAULT_STATE_DB)

    threads = []
    for db_path in db_paths:
        store = ChannelStore(db_path)
        try:
            threads.extend(store.list_threads())
        finally:
            store.close()
    threads.sort(key=lambda r: r.updated_at, reverse=True)

    if not threads:
        print("No channel threads recorded.")
        return

    header = f"{'CHANNEL':<10} {'THREAD_ID':<36} {'SESSION_ID':<24} {'STATUS':<10} {'UPDATED_AT':<25} SUBJECT"
    print(header)
    for rec in threads:
        subject = rec.subject or ""
        session_id = rec.session_id or "-"
        print(f"{rec.channel:<10} {rec.thread_id:<36} {session_id:<24} {rec.status:<10} {rec.updated_at:<25} {subject}")


def _resolve_state_db(args: argparse.Namespace, *, for_systemd: bool = False) -> Path | None:
    """Resolve the channel state DB path consistently across `email` and `systemd`."""
    explicit = getattr(args, "state_db", None)
    if explicit is not None:
        return Path(explicit)
    if getattr(args, "acp_direct", False):
        return DEFAULT_ACP_STATE_DB
    return None if for_systemd else DEFAULT_STATE_DB


def _resolve_systemd_unit_name(args: argparse.Namespace) -> str:
    """Pick the unit file name so an --acp-direct install cannot clobber the email gateway unit."""
    explicit = (getattr(args, "unit_name", None) or "").strip()
    if explicit:
        if "/" in explicit or chr(92) in explicit or ".." in explicit or chr(10) in explicit:
            raise ValueError(f"Invalid systemd unit name: {explicit!r}")
        return explicit if explicit.endswith(".service") else f"{explicit}.service"
    if getattr(args, "acp_direct", False):
        return "quartz-channel-agy.service"
    return SYSTEMD_UNIT_NAME


def _run_systemd_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    inbox, senders = _require_inbox_and_allow(parser, args)
    transport = _resolve_transport(args, parser)
    _validate_positive_finite(parser, "--idle-minutes", args.idle_minutes)
    _validate_positive_finite(parser, "--catchup-seconds", args.catchup_seconds)
    _validate_non_negative_finite(parser, "--ack-after-seconds", getattr(args, "ack_after_seconds", None))
    if not (args.jmap_url or "").strip():
        parser.error("--jmap-url is required when --transport jmap (or set QUARTZ_JMAP_URL).")
    _validate_max_attachment_mb(parser, args.max_attachment_mb)
    acp_direct = bool(getattr(args, "acp_direct", False))
    resolved_state_db = _resolve_state_db(args, for_systemd=True)
    unit = render_systemd_unit(
        inbox=inbox,
        allowed_senders=senders,
        cwd=args.cwd,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        idle_minutes=args.idle_minutes,
        catchup_seconds=args.catchup_seconds,
        max_replies_per_hour=args.max_replies_per_hour,
        rate_limit_window_seconds=getattr(args, "rate_limit_window_seconds", None),
        ack_after_seconds=getattr(args, "ack_after_seconds", None),
        state_db=resolved_state_db,
        executable=shutil.which("quartz") or "quartz",
        transport=transport,
        jmap_url=args.jmap_url,
        jmap_username=args.jmap_username,
        password_file=args.password_file,
        max_attachment_mb=args.max_attachment_mb,
        internal_domains=_resolve_internal_domains(args, inbox),
        acp_direct=acp_direct,
    )
    if not args.install:
        print(unit, end="")
        return

    try:
        unit_name = _resolve_systemd_unit_name(args)
    except ValueError as exc:
        parser.error(str(exc))
    unit_path = Path.home() / ".config" / "systemd" / "user" / unit_name
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit, encoding="utf-8")
    eff_db = resolved_state_db or (DEFAULT_ACP_STATE_DB if acp_direct else DEFAULT_STATE_DB)
    with suppress(OSError):
        save_channel_entry(
            "agy" if acp_direct else "email",
            {
                "kind": "acp_direct" if acp_direct else "email",
                "transport": transport,
                "inbox": inbox,
                "jmap_url": (args.jmap_url or "").strip(),
                "jmap_username": (args.jmap_username or "").strip() or inbox,
                "password_file": str(args.password_file),
                "state_db": str(eff_db),
                "allow_senders": senders,
                "acp_direct": acp_direct,
                "unit_name": unit_name,
            },
            set_default=not acp_direct,
        )
    print(f"Wrote {unit_path}")
    print("Run the following commands to enable and start it:")
    print("  systemctl --user daemon-reload")
    print(f"  systemctl --user enable --now {unit_name}")


def _resolve_send_recipient(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    registry_entry: dict[str, Any] | None = None,
) -> str:
    explicit = (getattr(args, "to", None) or "").strip()
    if explicit:
        return explicit
    env_to = os.getenv("QUARTZ_CHANNEL_TO", "").strip()
    if env_to:
        return env_to
    allow_env = [s.strip() for s in os.getenv("QUARTZ_CHANNEL_ALLOW", "").split(",") if s.strip()]
    if allow_env:
        return allow_env[0]
    if registry_entry:
        reg_allows = registry_entry.get("allow_senders")
        if isinstance(reg_allows, list) and reg_allows and str(reg_allows[0]).strip():
            return str(reg_allows[0]).strip()
    parser.error("--to is required (or set QUARTZ_CHANNEL_TO or QUARTZ_CHANNEL_ALLOW).")


def _resolve_send_session_id(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str | None:
    explicit = (getattr(args, "session_id", None) or "").strip()
    if explicit:
        return explicit
    if getattr(args, "bind_current_session", False):
        env_sid = os.getenv("QUARTZ_SESSION_ID", "").strip()
        if not env_sid:
            parser.error("--bind-current-session requires QUARTZ_SESSION_ID to be set.")
        return env_sid
    return None


async def _execute_send(
    *,
    adapter: ChannelAdapter,
    state_db: Path,
    recipient: str,
    subject: str,
    text: str,
    attachments: list[Path],
    session_id: str | None,
) -> None:
    from quartz.channels.outbound import send_proactive_email
    from quartz.channels.store import ChannelStore

    store = ChannelStore(state_db)
    try:
        sent = await send_proactive_email(
            adapter=adapter,
            store=store,
            recipient=recipient,
            subject=subject,
            text=text,
            attachments=attachments,
            session_id=session_id,
        )
    finally:
        with suppress(Exception):
            await adapter.close()
        store.close()

    bound = f" session={session_id}" if session_id else ""
    print(f"Sent thread={sent.thread_id} message={sent.message_id or '-'} to={recipient}{bound}")


def _apply_registry_defaults_to_send_args(args: argparse.Namespace, entry: dict[str, Any] | None) -> None:
    if not entry:
        return
    if not (args.inbox or "").strip() and isinstance(entry.get("inbox"), str):
        args.inbox = entry["inbox"].strip()
    if not (args.jmap_url or "").strip() and isinstance(entry.get("jmap_url"), str):
        args.jmap_url = entry["jmap_url"].strip()
    if not (args.jmap_username or "").strip() and isinstance(entry.get("jmap_username"), str):
        args.jmap_username = entry["jmap_username"].strip()
    if args.password_file == DEFAULT_PASSWORD_FILE and isinstance(entry.get("password_file"), str):
        args.password_file = Path(entry["password_file"]).expanduser()
    if args.state_db == DEFAULT_STATE_DB and isinstance(entry.get("state_db"), str):
        args.state_db = Path(entry["state_db"]).expanduser()


def _run_send_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    reg_entry = get_channel_entry()
    _apply_registry_defaults_to_send_args(args, reg_entry)
    inbox = (args.inbox or "").strip()
    if not inbox:
        parser.error("--inbox is required (or set QUARTZ_CHANNEL_INBOX).")
    _resolve_transport(args, parser)
    recipient = _resolve_send_recipient(parser, args, registry_entry=reg_entry)
    session_id = _resolve_send_session_id(parser, args)
    if args.body == "-":
        body = sys.stdin.read()
    elif args.body is None:
        if sys.stdin.isatty():
            if args.attach:
                body = ""
            else:
                parser.error("Provide --body (or pipe via stdin) or at least one --attach file.")
        else:
            body = sys.stdin.read()
    else:
        body = args.body
    if not body.strip() and not args.attach:
        parser.error("Provide --body (or pipe via stdin) or at least one --attach file.")
    for att_path in args.attach:
        if not Path(att_path).expanduser().is_file():
            parser.error(f"Attachment file not found: {att_path}")

    adapter = build_channel_adapter(parser, args, inbox=inbox)
    asyncio.run(
        _execute_send(
            adapter=adapter,
            state_db=args.state_db,
            recipient=recipient,
            subject=args.subject,
            text=body,
            attachments=list(args.attach),
            session_id=session_id,
        )
    )


def _run_doctor_command(args: argparse.Namespace) -> None:
    from quartz.channels.doctor import DoctorOptions, run_channel_doctor

    options = DoctorOptions(
        transport=args.transport,
        inbox=args.inbox,
        jmap_url=args.jmap_url,
        jmap_username=args.jmap_username,
        password_file=args.password_file,
        state_db=args.state_db,
        allow_senders=tuple(s.strip().lower() for s in args.allow if s.strip()),
        verify_tls=not args.insecure_tls,
        send_test=bool(args.send_test),
        send_test_to=args.to,
        systemd_unit_path=args.unit_path,
        launchd_plist_path=args.plist_path,
        check_local_ports=not args.no_local_ports,
    )
    report = asyncio.run(run_channel_doctor(options))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_text())
    if not report.ok:
        sys.exit(1)


def _run_setup_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from quartz.channels.setup import SetupMode, run_channel_setup

    try:
        result = run_channel_setup(
            mode=cast(SetupMode | None, args.mode),
            hostname=args.hostname,
            domain=args.domain,
            user_email=args.user_email,
            inbox=args.inbox,
            extra_inboxes=tuple(args.extra_inbox),
            https_port=args.https_port,
            reset=bool(args.reset),
            yes=bool(args.yes),
            output_dir=args.output_dir,
            install_service=not args.no_install_service,
            webmail=args.webmail,
            webmail_port=args.webmail_port,
            acp_direct=bool(getattr(args, "acp_direct", False)),
        )
    except ValueError as exc:
        parser.error(str(exc))
        return

    print(f"\nQuartz channel setup complete (mode={result.mode}, inbox={result.inbox}).")


def _run_add_account_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from typing import Literal

    from quartz.channels.setup import run_channel_add_account

    try:
        run_channel_add_account(
            account=args.account,
            hostname=args.hostname,
            domain=args.domain,
            user_email=args.user_email,
            description=args.description,
            reset_password=bool(args.reset_password),
            mode=cast(Literal["stalwart-native", "stalwart-docker"] | None, args.mode),
            output_dir=args.output_dir,
        )
    except ValueError as exc:
        parser.error(str(exc))
        return


def _parse_recovery_admin_env(parser: argparse.ArgumentParser) -> tuple[str, str]:
    raw = os.getenv("STALWART_RECOVERY_ADMIN", "").strip()
    if ":" not in raw:
        parser.error("STALWART_RECOVERY_ADMIN environment variable must be set as 'username:password'.")
    user, password = raw.split(":", 1)
    if not user.strip() or not password:
        parser.error("STALWART_RECOVERY_ADMIN must have non-empty username and password.")
    return user.strip(), password


async def _execute_provision_stalwart(
    *,
    phase: str,
    spec_path: Path,
    url: str,
    admin_user: str,
    admin_pass: str,
    timeout_s: float,
    allow_update: bool = False,
) -> dict[str, object]:
    from quartz.channels.stalwart_provision import (
        add_stalwart_accounts,
        bootstrap_stalwart,
        configure_stalwart,
        load_provision_spec,
        wait_for_stalwart_jmap,
    )

    spec = load_provision_spec(spec_path)
    await wait_for_stalwart_jmap(url, admin_user, admin_pass, timeout_s=timeout_s)
    if phase == "bootstrap":
        res = await bootstrap_stalwart(url, admin_user, admin_pass, spec)
        return {"phase": "bootstrap", "username": res.get("username", "")}
    if phase == "add-accounts":
        summary = await add_stalwart_accounts(url, admin_user, admin_pass, spec, allow_update=allow_update)
        return {"phase": "add-accounts", **summary}
    summary = await configure_stalwart(url, admin_user, admin_pass, spec)
    return {"phase": "configure", **summary}


def _run_provision_stalwart_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be greater than 0.")
    admin_user, admin_pass = _parse_recovery_admin_env(parser)
    result = asyncio.run(
        _execute_provision_stalwart(
            phase=args.phase,
            spec_path=args.spec,
            url=args.url,
            admin_user=admin_user,
            admin_pass=admin_pass,
            timeout_s=args.timeout,
            allow_update=bool(getattr(args, "allow_update", False)),
        )
    )
    print(json.dumps(result))


def _handle_channel_cli(argv: list[str]) -> None:
    """Dispatch `quartz channel <subcommand>` CLI invocations."""
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "email": lambda: _run_email_command(parser, args),
        "run": lambda: _run_email_command(parser, args),
        "send": lambda: _run_send_command(parser, args),
        "status": lambda: _run_status_command(args),
        "systemd": lambda: _run_systemd_command(parser, args),
        "doctor": lambda: _run_doctor_command(args),
        "setup": lambda: _run_setup_command(parser, args),
        "add-account": lambda: _run_add_account_command(parser, args),
        "provision-stalwart": lambda: _run_provision_stalwart_command(parser, args),
    }
    handler = dispatch.get(args.subcommand)
    if handler is not None:
        handler()
