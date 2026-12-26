"""Interactive and non-interactive `quartz channel setup` & `add-account` wizards."""

from __future__ import annotations

import dataclasses
import getpass
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import socket
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from quartz.channels._common import (
    DEFAULT_LAUNCHD_PLIST_PATH,
    LAUNCHD_LABEL,
    LAUNCHD_PLIST_NAME,
    SYSTEMD_UNIT_NAME,
    find_tailscale_bin,
    parse_tailscale_serve_port_443,
    reject_newlines,
    write_private_file,
)
from quartz.channels.cli import DEFAULT_ACP_STATE_DB, render_systemd_unit
from quartz.channels.config import save_channel_entry
from quartz.channels.stalwart_provision import (
    StalwartAccountSpec,
    StalwartProvisionSpec,
    write_provision_spec,
)

__all__ = [
    "LAUNCHD_LABEL",
    "LAUNCHD_PLIST_NAME",
    "QUARTZ_MAIL_REPO",
    "WEBMAIL_LAUNCHD_LABEL",
    "WEBMAIL_LAUNCHD_PLIST_NAME",
    "WEBMAIL_SYSTEMD_UNIT_NAME",
    "AddAccountResult",
    "SetupMode",
    "SetupResult",
    "detect_docker_available",
    "detect_port_443_in_use_by_tailscale_serve",
    "detect_stalwart_installed",
    "detect_tailscale_fqdn",
    "detect_tailscale_user_login",
    "detect_webmail_artifact_name",
    "generate_docker_add_account_script",
    "generate_docker_bootstrap_script",
    "generate_docker_compose",
    "generate_native_add_account_script",
    "generate_native_apply_script",
    "render_credentials_summary",
    "render_launchd_plist",
    "render_webmail_launchd_plist",
    "render_webmail_systemd_unit",
    "run_channel_add_account",
    "run_channel_setup",
]

SetupMode = Literal["stalwart-native", "stalwart-docker", "remote-node"]
_VALID_MODES: tuple[SetupMode, ...] = ("stalwart-native", "stalwart-docker", "remote-node")
_STALWART_BIN_DEFAULT = Path("/usr/local/bin/stalwart")
ACP_SYSTEMD_UNIT_NAME = "quartz-channel-agy.service"
ACP_LAUNCHD_LABEL = "com.quartz.channel.agy"
ACP_LAUNCHD_PLIST_NAME = f"{ACP_LAUNCHD_LABEL}.plist"
QUARTZ_MAIL_REPO = "danielwijaya93/quartz-mail"
WEBMAIL_SYSTEMD_UNIT_NAME = "quartz-mail.service"
WEBMAIL_LAUNCHD_LABEL = "com.quartz.mail"
WEBMAIL_LAUNCHD_PLIST_NAME = f"{WEBMAIL_LAUNCHD_LABEL}.plist"
_WEBMAIL_DEFAULT_PORT = 8505
_WEBMAIL_DEFAULT_BASE_PATH = "/mail"
_DEFAULT_OUTPUT_DIR = Path.home() / ".quartz" / "channels"
_SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
_LAUNCHD_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


@dataclasses.dataclass(frozen=True, slots=True)
class SetupResult:
    """Summary of artifacts written by :func:`run_channel_setup`."""

    mode: SetupMode
    output_dir: Path
    jmap_url: str | None
    inbox: str
    allowed_senders: tuple[str, ...]
    files_written: tuple[Path, ...]
    next_steps: tuple[str, ...]
    credentials_file: Path | None = None
    apply_script: Path | None = None
    systemd_unit_path: Path | None = None
    launchd_plist_path: Path | None = None
    docker_compose_path: Path | None = None
    webmail_service_path: Path | None = None
    webmail_url: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class AddAccountResult:
    """Summary of artifacts written by :func:`run_channel_add_account`."""

    mode: Literal["stalwart-native", "stalwart-docker"]
    address: str
    hostname: str
    domain: str
    user_email: str
    description: str
    apply_script: Path
    spec_path: Path
    credentials_file: Path
    remote_setup_command: str
    next_steps: tuple[str, ...]


def detect_tailscale_fqdn() -> str | None:
    """Return this host's MagicDNS FQDN from ``tailscale status --json``, or ``None``."""
    ts_bin = find_tailscale_bin()
    if ts_bin is None:
        return None
    try:
        proc = subprocess.run(
            [ts_bin, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    self_info = data.get("Self") if isinstance(data, dict) else None
    dns_name = self_info.get("DNSName") if isinstance(self_info, dict) else None
    if not isinstance(dns_name, str):
        return None
    cleaned = dns_name.strip().rstrip(".")
    return cleaned or None


def detect_tailscale_user_login() -> str | None:
    """Return this node's owner's Tailscale login from ``tailscale status --json``, or ``None``.

    Used to pin the quartz-mail BFF to the operator's own tailnet identity
    (``Tailscale-User-Login`` header injected by Tailscale Serve) instead
    of accepting any tailnet device as the mailbox owner.
    """
    ts_bin = find_tailscale_bin()
    if ts_bin is None:
        return None
    try:
        proc = subprocess.run(
            [ts_bin, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    self_info = data.get("Self")
    users = data.get("User")
    if not isinstance(self_info, dict) or not isinstance(users, dict):
        return None
    user_id = self_info.get("UserID")
    entry = users.get(str(user_id)) if user_id is not None else None
    if not isinstance(entry, dict):
        return None
    login = entry.get("LoginName")
    if not isinstance(login, str):
        return None
    cleaned = login.strip().lower()
    if not cleaned or any(ch.isspace() or ch == "," for ch in cleaned):
        return None
    return cleaned


def detect_port_443_in_use_by_tailscale_serve() -> bool:
    """Return True if ``tailscale serve status`` indicates HTTPS port 443 is already bound."""
    ts_bin = find_tailscale_bin()
    if ts_bin is None:
        return False
    try:
        proc = subprocess.run(
            [ts_bin, "serve", "status"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError, subprocess.SubprocessError:
        return False
    if proc.returncode != 0:
        return False
    port_443_busy, _has_jmap, _has_wk = parse_tailscale_serve_port_443(proc.stdout)
    return port_443_busy


def detect_docker_available() -> bool:
    """Return True when the ``docker`` CLI is found on PATH."""
    return shutil.which("docker") is not None


def detect_stalwart_installed(binary: Path = _STALWART_BIN_DEFAULT) -> bool:
    """Return True when the Stalwart binary exists at *binary*."""
    return binary.is_file()


def detect_webmail_artifact_name(
    system: str | None = None,
    machine: str | None = None,
) -> str:
    """Return the GitHub Release binary name for ``quartz-mail`` on the target OS/arch."""
    sys_name = (system or platform.system()).strip().lower()
    arch = (machine or platform.machine()).strip().lower()
    if sys_name == "linux":
        if arch in ("x86_64", "amd64"):
            return "quartz-mail-linux-x64"
        if arch in ("aarch64", "arm64"):
            return "quartz-mail-linux-arm64"
    elif sys_name == "darwin" and arch in ("arm64", "aarch64"):
        return "quartz-mail-darwin-arm64"
    raise ValueError(
        f"No prebuilt quartz-mail binary for {sys_name}/{arch}. Supported: linux/x86_64, linux/arm64, darwin/arm64."
    )


def _render_webmail_install_lines(
    *,
    webmail_bin: Path,
    port: int,
    base_path: str,
    configure_tailscale_serve: bool,
    reset: bool,
    indented: bool = False,
) -> list[str]:
    """Render shell steps to download the standalone ``quartz-mail`` binary and expose ``/mail``."""
    q = shlex.quote
    pad = "  " if indented else ""
    clean_base = "/" + base_path.strip("/")
    lines = [
        f'{pad}echo "==> Installing optional quartz-mail webmail binary..."',
        f"{pad}WEBMAIL_BIN={q(str(webmail_bin))}",
        f'{pad}mkdir -p "$(dirname "${{WEBMAIL_BIN}}")"',
        f'{pad}WEBMAIL_OS="$(uname -s | tr "[:upper:]" "[:lower:]")"',
        f'{pad}WEBMAIL_ARCH="$(uname -m)"',
        f'{pad}case "${{WEBMAIL_OS}}/${{WEBMAIL_ARCH}}" in',
        f'{pad}  linux/x86_64|linux/amd64) WEBMAIL_ARTIFACT="quartz-mail-linux-x64" ;;',
        f'{pad}  linux/aarch64|linux/arm64) WEBMAIL_ARTIFACT="quartz-mail-linux-arm64" ;;',
        f'{pad}  darwin/arm64|darwin/aarch64) WEBMAIL_ARTIFACT="quartz-mail-darwin-arm64" ;;',
        f'{pad}  *) echo "ERROR: unsupported OS/arch for quartz-mail: ${{WEBMAIL_OS}}/${{WEBMAIL_ARCH}}" >&2; exit 1 ;;',
        f"{pad}esac",
        f'{pad}if [[ {"true" if reset else "false"} == "true" || ! -x "${{WEBMAIL_BIN}}" ]]; then',
        f'{pad}  WEBMAIL_URL="https://github.com/{QUARTZ_MAIL_REPO}/releases/latest/download/${{WEBMAIL_ARTIFACT}}"',
        f'{pad}  WEBMAIL_SUMS_URL="https://github.com/{QUARTZ_MAIL_REPO}/releases/latest/download/SHA256SUMS.txt"',
        f'{pad}  curl -fsSL "${{WEBMAIL_URL}}" -o "${{WEBMAIL_BIN}}.tmp"',
        f'{pad}  curl -fsSL "${{WEBMAIL_SUMS_URL}}" -o "${{WEBMAIL_BIN}}.tmp.sha256sums"',
        f'{pad}  EXPECTED_SHA256="$(grep " ${{WEBMAIL_ARTIFACT}}$" "${{WEBMAIL_BIN}}.tmp.sha256sums" | head -n 1 | cut -d" " -f1)"',
        f'{pad}  if [[ -z "${{EXPECTED_SHA256}}" ]]; then echo "ERROR: no SHA256SUMS entry for ${{WEBMAIL_ARTIFACT}}" >&2; exit 1; fi',
        f"{pad}  if command -v sha256sum >/dev/null 2>&1; then",
        f'{pad}    ACTUAL_SHA256="$(sha256sum "${{WEBMAIL_BIN}}.tmp" | cut -d" " -f1)"',
        f"{pad}  else",
        f'{pad}    ACTUAL_SHA256="$(shasum -a 256 "${{WEBMAIL_BIN}}.tmp" | cut -d" " -f1)"',
        f"{pad}  fi",
        f'{pad}  if [[ "${{ACTUAL_SHA256}}" != "${{EXPECTED_SHA256}}" ]]; then echo "ERROR: checksum mismatch for ${{WEBMAIL_ARTIFACT}} (expected ${{EXPECTED_SHA256}}, got ${{ACTUAL_SHA256}})" >&2; exit 1; fi',
        f'{pad}  rm -f "${{WEBMAIL_BIN}}.tmp.sha256sums"',
        f'{pad}  chmod 0755 "${{WEBMAIL_BIN}}.tmp"',
        f'{pad}  mv "${{WEBMAIL_BIN}}.tmp" "${{WEBMAIL_BIN}}"',
        f"{pad}fi",
    ]
    if configure_tailscale_serve:
        lines.append(
            f"{pad}tailscale serve --bg --set-path {q(clean_base)} {q(f'http://127.0.0.1:{port}{clean_base}')}"
        )
    lines.append("")
    return lines


def render_webmail_systemd_unit(
    *,
    webmail_bin: Path,
    port: int,
    base_path: str,
    username: str,
    password_file: Path,
    stalwart_url: str = "http://127.0.0.1:8080",
    allowed_tailnet_users: Sequence[str] | None = None,
) -> str:
    """Render a systemd user service unit for the standalone ``quartz-mail`` binary."""
    for field_name, val in (
        ("webmail_bin", str(webmail_bin)),
        ("base_path", base_path),
        ("username", username),
        ("password_file", str(password_file)),
        ("stalwart_url", stalwart_url),
    ):
        reject_newlines(field_name, val)

    exec_parts = [
        str(webmail_bin),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--base-path",
        base_path,
        "--stalwart-url",
        stalwart_url,
        "--username",
        username,
        "--password-file",
        str(password_file),
    ]
    tailnet_users = [str(u).strip() for u in allowed_tailnet_users or [] if str(u).strip()]
    for user in tailnet_users:
        reject_newlines("allowed_tailnet_users", user)
    if tailnet_users:
        exec_parts.extend(["--allowed-tailnet-users", ",".join(tailnet_users)])
    exec_start = " ".join(shlex.quote(p) for p in exec_parts)
    return "\n".join(
        [
            "[Unit]",
            "Description=Quartz Mail — Modern JMAP Webmail",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"ExecStart={exec_start}",
            "Restart=always",
            "RestartSec=3",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def render_webmail_launchd_plist(
    *,
    webmail_bin: Path,
    port: int,
    base_path: str,
    username: str,
    password_file: Path,
    log_dir: Path,
    stalwart_url: str = "http://127.0.0.1:8080",
    allowed_tailnet_users: Sequence[str] | None = None,
) -> str:
    """Render a macOS launchd plist for the standalone ``quartz-mail`` binary."""
    args = [
        str(webmail_bin),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--base-path",
        base_path,
        "--stalwart-url",
        stalwart_url,
        "--username",
        username,
        "--password-file",
        str(password_file),
    ]
    tailnet_users = [str(u).strip() for u in allowed_tailnet_users or [] if str(u).strip()]
    for user in tailnet_users:
        reject_newlines("allowed_tailnet_users", user)
    if tailnet_users:
        args.extend(["--allowed-tailnet-users", ",".join(tailnet_users)])
    arg_lines = "\n".join(f"        <string>{xml_escape(a)}</string>" for a in args)
    stdout_log = xml_escape(str(log_dir / "quartz-mail.log"))
    stderr_log = xml_escape(str(log_dir / "quartz-mail.err.log"))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{xml_escape(WEBMAIL_LAUNCHD_LABEL)}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"{arg_lines}\n"
        "    </array>\n"
        "    <key>RunAtLoad</key>\n"
        "    <true/>\n"
        "    <key>KeepAlive</key>\n"
        "    <true/>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{stdout_log}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{stderr_log}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _normalize_fqdn(raw: str) -> str:
    """Normalize a hostname or URL into a bare FQDN (no scheme, port, or path)."""
    cleaned = reject_newlines("hostname", raw.strip()).rstrip("/")
    if not cleaned:
        raise ValueError("hostname must be non-empty")
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").strip().rstrip(".")
        if not host:
            raise ValueError(f"Invalid hostname: {raw!r}")
        return host
    host = cleaned.split("/", 1)[0].split(":", 1)[0].strip().rstrip(".")
    if not host:
        raise ValueError(f"Invalid hostname: {raw!r}")
    return host


def _split_account_name(
    address_or_name: str,
    domain: str,
    *,
    enforce_domain: bool = False,
) -> tuple[str, str]:
    raw = address_or_name.strip()
    if not raw:
        raise ValueError("Account name/address must be non-empty")
    if "@" in raw:
        local, acct_domain = raw.split("@", 1)
        local = local.strip()
        acct_domain = acct_domain.strip() or domain
        if enforce_domain and acct_domain.lower() != domain.lower():
            raise ValueError(
                f"Account {address_or_name!r} uses domain {acct_domain!r}, "
                f"which does not match configured mail domain {domain!r}"
            )
    else:
        local = raw
        acct_domain = domain
    if not local:
        raise ValueError(f"Invalid account address: {address_or_name!r}")
    return local, f"{local}@{acct_domain}"


def _sanitize_file_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip().lower()).strip(".-")
    return slug or "account"


def _default_remote_inbox_local() -> str:
    raw = socket.gethostname().split(".", 1)[0].strip().lower()
    cleaned = re.sub(r"[^a-z0-9-]+", "-", raw).strip("-")
    if not cleaned or cleaned in {"localhost", "quartz"}:
        return "remote"
    return cleaned


def _infer_domain_from_addresses(*addresses: str | None) -> str | None:
    for addr in addresses:
        if not addr or "@" not in addr:
            continue
        _, dom = addr.strip().split("@", 1)
        dom = dom.strip()
        if dom:
            return dom
    return None


def _resolve_quartz_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    found = shutil.which("quartz")
    if found:
        return str(Path(found).expanduser())
    candidate = Path.home() / ".local" / "bin" / "quartz"
    if candidate.is_file():
        return str(candidate)
    return "quartz"


def _build_remote_setup_command(*, hostname: str, domain: str, inbox: str, user_email: str) -> str:
    return (
        "quartz channel setup --mode remote-node "
        f"--hostname {shlex.quote(hostname)} "
        f"--domain {shlex.quote(domain)} "
        f"--inbox {shlex.quote(inbox)} "
        f"--user-email {shlex.quote(user_email)}"
    )


def _render_native_recovery_helpers(*, log_prefix: str, restart_service_on_cleanup: bool) -> list[str]:
    """Shared safe root prelude for native Stalwart recovery scripts.

    - Keeps recovery admin secrets out of argv (`/proc/<pid>/cmdline`).
    - Drops root privileges when executing user-owned `QUARTZ_BIN`.
    - Guards `SPEC_FILE` against symlinks and only shreds on exit 0.
    - Uses single `trap cleanup EXIT` + explicit INT/TERM exits so cleanup never double-runs.
    """
    lines = [
        'RECOVERY_PID=""',
        "CLEANUP_DONE=0",
        "SERVICE_WAS_STOPPED=0",
        f'RECOVERY_LOG="$(mktemp -t {log_prefix}.XXXXXX.log)"',
        "",
        "stop_recovery() {",
        '  if [[ -n "${RECOVERY_PID}" ]]; then',
        '    pkill -TERM -P "${RECOVERY_PID}" 2>/dev/null || true',
        '    kill -TERM "${RECOVERY_PID}" 2>/dev/null || true',
        '    wait "${RECOVERY_PID}" 2>/dev/null || true',
        "    sleep 0.5",
        '    RECOVERY_PID=""',
        "  fi",
        "}",
        "",
        "start_recovery() {",
        "  export STALWART_RECOVERY_MODE=true",
        '  export STALWART_RECOVERY_ADMIN="admin:${RECOVERY_PW}"',
        "  export STALWART_RECOVERY_MODE_BIND=127.0.0.1",
        '  export STALWART_RECOVERY_MODE_PORT="${RECOVERY_PORT}"',
        '  runuser -u "${STALWART_USER}" \\',
        "    --whitelist-environment=STALWART_RECOVERY_MODE,STALWART_RECOVERY_ADMIN,STALWART_RECOVERY_MODE_BIND,STALWART_RECOVERY_MODE_PORT \\",
        '    -- "${STALWART_BIN}" --config "${CONFIG_PATH}" >"${RECOVERY_LOG}" 2>&1 &',
        "  RECOVERY_PID=$!",
        "}",
        "",
        "run_quartz_provision() {",
        '  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then',
        '    runuser -u "${SUDO_USER}" --whitelist-environment=STALWART_RECOVERY_ADMIN -- "${QUARTZ_BIN}" "$@"',
        "  else",
        '    "${QUARTZ_BIN}" "$@"',
        "  fi",
        "}",
        "",
        "cleanup() {",
        "  local rc=$?",
        '  if [[ "${CLEANUP_DONE}" -eq 1 ]]; then return; fi',
        "  CLEANUP_DONE=1",
        "  stop_recovery",
        '  if [[ "${rc}" -eq 0 && -f "${SPEC_FILE}" && ! -L "${SPEC_FILE}" ]]; then',
        '    shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
        '  elif [[ "${rc}" -ne 0 && -f "${SPEC_FILE}" ]]; then',
        '    echo "Spec file preserved for retry at: ${SPEC_FILE} (delete when no longer needed)" >&2',
        "  fi",
    ]
    if restart_service_on_cleanup:
        lines.extend(
            [
                '  if [[ "${SERVICE_WAS_STOPPED}" -eq 1 ]]; then',
                '    systemctl start "${SERVICE_NAME}" >/dev/null 2>&1 || true',
                "  fi",
            ]
        )
    lines.extend(
        [
            '  if [[ "${rc}" -eq 0 && -f "${RECOVERY_LOG}" ]]; then',
            '    rm -f "${RECOVERY_LOG}"',
            '  elif [[ -f "${RECOVERY_LOG}" ]]; then',
            '    echo "Recovery log preserved at: ${RECOVERY_LOG}" >&2',
            "  fi",
            "}",
            "trap cleanup EXIT",
            "trap 'exit 130' INT",
            "trap 'exit 143' TERM",
            "",
            'if [[ ! -f "${SPEC_FILE}" || -L "${SPEC_FILE}" ]]; then',
            '  echo "ERROR: provision spec file missing or is a symlink: ${SPEC_FILE}" >&2',
            "  exit 1",
            "fi",
            "",
        ]
    )
    return lines


def _render_docker_recovery_helpers(*, container_name: str, restart_compose_on_cleanup: bool) -> list[str]:
    """Shared safe prelude for Docker Stalwart recovery scripts."""
    lines = [
        f'CONTAINER_NAME="{container_name}"',
        "CLEANUP_DONE=0",
        "COMPOSE_WAS_STOPPED=0",
        "",
        "cleanup() {",
        "  local rc=$?",
        '  if [[ "${CLEANUP_DONE}" -eq 1 ]]; then return; fi',
        "  CLEANUP_DONE=1",
        '  docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true',
        '  if [[ "${rc}" -eq 0 && -f "${SPEC_FILE}" && ! -L "${SPEC_FILE}" ]]; then',
        '    shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
        '  elif [[ "${rc}" -ne 0 && -f "${SPEC_FILE}" ]]; then',
        '    echo "Spec file preserved for retry at: ${SPEC_FILE} (delete when no longer needed)" >&2',
        "  fi",
    ]
    if restart_compose_on_cleanup:
        lines.extend(
            [
                '  if [[ "${COMPOSE_WAS_STOPPED}" -eq 1 ]]; then',
                '    docker compose -f "${SCRIPT_DIR}/docker-compose.yml" up -d >/dev/null 2>&1 || true',
                "  fi",
            ]
        )
    lines.extend(
        [
            "}",
            "trap cleanup EXIT",
            "trap 'exit 130' INT",
            "trap 'exit 143' TERM",
            "",
            'if [[ ! -f "${SPEC_FILE}" || -L "${SPEC_FILE}" ]]; then',
            '  echo "ERROR: provision spec file missing or is a symlink: ${SPEC_FILE}" >&2',
            "  exit 1",
            "fi",
            "",
            "run_recovery_container() {",
            '  docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true',
            "  docker run -d --rm \\",
            '    --name "${CONTAINER_NAME}" \\',
            "    -e STALWART_RECOVERY_MODE=true \\",
            "    -e STALWART_RECOVERY_ADMIN \\",
            "    -e STALWART_RECOVERY_MODE_BIND=0.0.0.0 \\",
            '    -e STALWART_RECOVERY_MODE_PORT="${RECOVERY_PORT}" \\',
            '    -p "127.0.0.1:${RECOVERY_PORT}:${RECOVERY_PORT}" \\',
            '    -v "${SCRIPT_DIR}/data:/var/lib/stalwart" \\',
            '    -v "${SCRIPT_DIR}/etc:/etc/stalwart" \\',
            '    -v "${SCRIPT_DIR}/logs:/var/log/stalwart" \\',
            '    -v "${SCRIPT_DIR}/certs:/etc/stalwart/certs:ro" \\',
            '    "${IMAGE}" >/dev/null',
            "}",
            "",
        ]
    )
    return lines


def generate_native_apply_script(
    *,
    hostname: str,
    spec_path: Path,
    quartz_bin: str = "quartz",
    https_port: int = 8444,
    reset: bool = False,
    config_path: Path = Path("/etc/stalwart/config.json"),
    data_dir: Path = Path("/var/lib/stalwart"),
    log_dir: Path = Path("/var/log/stalwart"),
    cert_dir: Path = Path("/etc/stalwart/certs"),
    service_name: str = "stalwart.service",
    stalwart_bin: Path = _STALWART_BIN_DEFAULT,
    stalwart_user: str = "stalwart",
    recovery_port: int = 18080,
    install_cert_renewal_cron: bool = True,
    configure_tailscale_serve: bool | None = None,
    webmail: bool = False,
    webmail_port: int = _WEBMAIL_DEFAULT_PORT,
    webmail_bin: Path = Path("/usr/local/bin/quartz-mail"),
) -> str:
    """Generate an idempotent root bash script to install, TLS-enable, and provision native Stalwart."""
    clean_host = _normalize_fqdn(hostname)
    use_ts_serve = (https_port != 443) if configure_tailscale_serve is None else configure_tailscale_serve
    cert_file = cert_dir / f"{clean_host}.crt"
    key_file = cert_dir / f"{clean_host}.key"
    config_dir = config_path.parent
    cron_path = Path("/etc/cron.monthly/quartz-stalwart-cert-renew")

    q = shlex.quote
    lines: list[str] = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        'if [[ "${EUID}" -ne 0 ]]; then',
        '  echo "ERROR: run this script with sudo: sudo $0" >&2',
        "  exit 1",
        "fi",
        "",
        f"HOSTNAME={q(clean_host)}",
        f"SPEC_FILE={q(str(spec_path))}",
        f"QUARTZ_BIN={q(quartz_bin)}",
        f"CONFIG_PATH={q(str(config_path))}",
        f"CONFIG_DIR={q(str(config_dir))}",
        f"DATA_DIR={q(str(data_dir))}",
        f"LOG_DIR={q(str(log_dir))}",
        f"CERT_DIR={q(str(cert_dir))}",
        f"CERT_FILE={q(str(cert_file))}",
        f"KEY_FILE={q(str(key_file))}",
        f"SERVICE_NAME={q(service_name)}",
        f"STALWART_BIN={q(str(stalwart_bin))}",
        f"STALWART_USER={q(stalwart_user)}",
        f"RECOVERY_PORT={q(str(recovery_port))}",
        f"HTTPS_PORT={q(str(https_port))}",
        f"RECOVERY_URL={q(f'http://127.0.0.1:{recovery_port}')}",
        "",
    ]
    lines.extend(_render_native_recovery_helpers(log_prefix="stalwart-recovery", restart_service_on_cleanup=False))
    lines.extend(
        [
            'if [[ ! -x "${STALWART_BIN}" ]]; then',
            '  echo "==> Installing Stalwart..."',
            '  INSTALLER="$(mktemp)"',
            "  curl --proto '=https' --tlsv1.2 -sSf https://get.stalw.art/install.sh -o \"${INSTALLER}\"",
            '  sh "${INSTALLER}"',
            '  rm -f "${INSTALLER}"',
            "fi",
            "",
            'echo "==> Stopping ${SERVICE_NAME} before provisioning..."',
            'systemctl stop "${SERVICE_NAME}" >/dev/null 2>&1 || true',
            "",
        ]
    )

    if reset:
        lines.extend(
            [
                'BACKUP_DIR="/var/backups/stalwart-$(date -u +%Y%m%dT%H%M%SZ)"',
                'echo "==> Reset requested: backing up existing state to ${BACKUP_DIR}..."',
                'mkdir -p "${BACKUP_DIR}" && chmod 700 "${BACKUP_DIR}"',
                'if [[ -d "${CONFIG_DIR}" ]]; then cp -a "${CONFIG_DIR}" "${BACKUP_DIR}/etc"; fi',
                'if [[ -d "${DATA_DIR}" ]]; then cp -a "${DATA_DIR}" "${BACKUP_DIR}/data"; fi',
                'rm -f "${CONFIG_PATH}"',
                'if [[ -d "${DATA_DIR}" ]]; then find "${DATA_DIR}" -mindepth 1 -maxdepth 1 -exec rm -rf {} +; fi',
                "",
            ]
        )

    lines.extend(
        [
            'echo "==> Preparing directories and issuing Tailscale TLS certificate..."',
            'mkdir -p "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}" "${CERT_DIR}"',
            'tailscale cert --cert-file "${CERT_FILE}" --key-file "${KEY_FILE}" "${HOSTNAME}"',
            'chown -R "${STALWART_USER}:${STALWART_USER}" "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}" "${CERT_DIR}"',
            'chmod 600 "${KEY_FILE}"',
            "",
            "RECOVERY_PW=\"$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')\"",
            'export STALWART_RECOVERY_ADMIN="admin:${RECOVERY_PW}"',
            "",
            'if [[ ! -f "${CONFIG_PATH}" ]]; then',
            '  echo "==> Phase 1: Bootstrapping Stalwart config.json..."',
            "  start_recovery",
            '  run_quartz_provision channel provision-stalwart --phase bootstrap --spec "${SPEC_FILE}" --url "${RECOVERY_URL}"',
            "  stop_recovery",
            "fi",
            "",
            'echo "==> Phase 2: Applying TLS cert, private listeners, and accounts..."',
            "start_recovery",
            'run_quartz_provision channel provision-stalwart --phase configure --spec "${SPEC_FILE}" --url "${RECOVERY_URL}"',
            "stop_recovery",
            "unset STALWART_RECOVERY_ADMIN RECOVERY_PW",
            'chown -R "${STALWART_USER}:${STALWART_USER}" "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}"',
            'shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
            "",
            'echo "==> Configuring Stalwart memory drop-in and starting ${SERVICE_NAME}..."',
            'mkdir -p "/etc/systemd/system/${SERVICE_NAME%.service}.service.d"',
            'printf "[Service]\\nEnvironment=MALLOC_ARENA_MAX=2\\n" > "/etc/systemd/system/${SERVICE_NAME%.service}.service.d/memory.conf"',
            'chmod 0644 "/etc/systemd/system/${SERVICE_NAME%.service}.service.d/memory.conf"',
            "systemctl daemon-reload >/dev/null 2>&1 || true",
            'systemctl enable --now "${SERVICE_NAME}"',
            "",
        ]
    )

    if use_ts_serve:
        lines.extend(
            [
                'echo "==> Configuring tailscale serve /jmap proxy (keeping port 443 shared)..."',
                'tailscale serve --https="${HTTPS_PORT}" off >/dev/null 2>&1 || true',
                "tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap",
                "tailscale serve --bg --set-path /.well-known/jmap http://127.0.0.1:8080/.well-known/jmap",
                "",
            ]
        )

    if webmail:
        lines.extend(
            _render_webmail_install_lines(
                webmail_bin=webmail_bin,
                port=webmail_port,
                base_path=_WEBMAIL_DEFAULT_BASE_PATH,
                configure_tailscale_serve=use_ts_serve,
                reset=reset,
            )
        )

    if install_cert_renewal_cron:
        lines.extend(
            [
                "if [[ -d /etc/cron.monthly ]]; then",
                f'  echo "==> Installing monthly certificate renewal hook at {cron_path}..."',
                f"  cat > {q(str(cron_path))} <<'EOF'",
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                f"tailscale cert --cert-file {q(str(cert_file))} --key-file {q(str(key_file))} {q(clean_host)}",
                f"chown {q(f'{stalwart_user}:{stalwart_user}')} {q(str(cert_file))} {q(str(key_file))}",
                f"chmod 600 {q(str(key_file))}",
                f"systemctl restart {q(service_name)}",
                "EOF",
                f"  chmod 0755 {q(str(cron_path))}",
                "else",
                '  echo "NOTE: /etc/cron.monthly not found; schedule monthly `tailscale cert` renewal manually." >&2',
                "fi",
                "",
            ]
        )

    lines.append('echo "Stalwart setup complete."')
    lines.append("")
    return "\n".join(lines)


def generate_native_add_account_script(
    *,
    spec_path: Path,
    quartz_bin: str = "quartz",
    allow_update: bool = False,
    config_path: Path = Path("/etc/stalwart/config.json"),
    service_name: str = "stalwart.service",
    stalwart_bin: Path = _STALWART_BIN_DEFAULT,
    stalwart_user: str = "stalwart",
    recovery_port: int = 18080,
) -> str:
    """Generate a surgical root bash script to add/update Stalwart account(s) without touching listeners or certs."""
    q = shlex.quote
    update_flag = " --allow-update" if allow_update else ""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        'if [[ "${EUID}" -ne 0 ]]; then',
        '  echo "ERROR: run this script with sudo: sudo $0" >&2',
        "  exit 1",
        "fi",
        "",
        f"SPEC_FILE={q(str(spec_path))}",
        f"QUARTZ_BIN={q(quartz_bin)}",
        f"CONFIG_PATH={q(str(config_path))}",
        f"SERVICE_NAME={q(service_name)}",
        f"STALWART_BIN={q(str(stalwart_bin))}",
        f"STALWART_USER={q(stalwart_user)}",
        f"RECOVERY_PORT={q(str(recovery_port))}",
        f"RECOVERY_URL={q(f'http://127.0.0.1:{recovery_port}')}",
        "",
    ]
    lines.extend(_render_native_recovery_helpers(log_prefix="stalwart-add-account", restart_service_on_cleanup=True))
    lines.extend(
        [
            'if [[ ! -f "${CONFIG_PATH}" ]]; then',
            "  echo \"ERROR: Stalwart config not found at ${CONFIG_PATH}. Run 'quartz channel setup' first.\" >&2",
            "  exit 1",
            "fi",
            "",
            'echo "==> Pausing ${SERVICE_NAME} to add Stalwart account..."',
            'systemctl stop "${SERVICE_NAME}" >/dev/null 2>&1 || true',
            "SERVICE_WAS_STOPPED=1",
            "",
            "RECOVERY_PW=\"$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')\"",
            'export STALWART_RECOVERY_ADMIN="admin:${RECOVERY_PW}"',
            "start_recovery",
            f'run_quartz_provision channel provision-stalwart --phase add-accounts{update_flag} --spec "${{SPEC_FILE}}" --url "${{RECOVERY_URL}}"',
            "stop_recovery",
            "unset STALWART_RECOVERY_ADMIN RECOVERY_PW",
            'shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
            "",
            'echo "==> Restarting ${SERVICE_NAME}..."',
            'systemctl start "${SERVICE_NAME}"',
            "SERVICE_WAS_STOPPED=0",
            'echo "Stalwart account added."',
            "",
        ]
    )
    return "\n".join(lines)


def generate_docker_add_account_script(
    *,
    spec_path: Path,
    quartz_bin: str = "quartz",
    allow_update: bool = False,
    recovery_port: int = 18080,
    image: str = "stalwartlabs/stalwart:latest",
) -> str:
    """Generate a bash script to add/update Stalwart account(s) on a Docker Compose Stalwart host."""
    reject_newlines("image", image)
    q = shlex.quote
    update_flag = " --allow-update" if allow_update else ""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        f"SPEC_FILE={q(str(spec_path))}",
        f"QUARTZ_BIN={q(quartz_bin)}",
        f"IMAGE={q(image)}",
        f"RECOVERY_PORT={q(str(recovery_port))}",
        f"RECOVERY_URL={q(f'http://127.0.0.1:{recovery_port}')}",
        "",
    ]
    lines.extend(
        _render_docker_recovery_helpers(
            container_name="quartz-stalwart-add-account",
            restart_compose_on_cleanup=True,
        )
    )
    lines.extend(
        [
            'if [[ ! -f "${SCRIPT_DIR}/etc/config.json" ]]; then',
            "  echo \"ERROR: Docker Stalwart config not found at ${SCRIPT_DIR}/etc/config.json. Run 'quartz channel setup' first.\" >&2",
            "  exit 1",
            "fi",
            "",
            'echo "==> Pausing Docker Stalwart container to add account..."',
            'docker compose -f "${SCRIPT_DIR}/docker-compose.yml" stop stalwart >/dev/null 2>&1 || true',
            "COMPOSE_WAS_STOPPED=1",
            "",
            "RECOVERY_PW=\"$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')\"",
            'export STALWART_RECOVERY_ADMIN="admin:${RECOVERY_PW}"',
            "run_recovery_container",
            f'"${{QUARTZ_BIN}}" channel provision-stalwart --phase add-accounts{update_flag} --spec "${{SPEC_FILE}}" --url "${{RECOVERY_URL}}"',
            'docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true',
            "unset STALWART_RECOVERY_ADMIN RECOVERY_PW",
            'shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
            "",
            'echo "==> Restarting Docker Stalwart container..."',
            'docker compose -f "${SCRIPT_DIR}/docker-compose.yml" up -d',
            "COMPOSE_WAS_STOPPED=0",
            'echo "Stalwart account added."',
            "",
        ]
    )
    return "\n".join(lines)


def generate_docker_compose(
    *,
    hostname: str,
    https_port: int = 8444,
    image: str = "stalwartlabs/stalwart:latest",
) -> str:
    """Generate a private-only Docker Compose file for Stalwart (no port 25 exposed)."""
    clean_host = _normalize_fqdn(hostname)
    reject_newlines("image", image)
    return "\n".join(
        [
            f"# Private Stalwart Mail Server for {clean_host} (port 25 intentionally NOT exposed)",
            "services:",
            "  stalwart:",
            f"    image: {image}",
            "    container_name: quartz-stalwart",
            "    restart: unless-stopped",
            "    environment:",
            "      - MALLOC_ARENA_MAX=2",
            "    ports:",
            '      - "127.0.0.1:8080:8080"',
            '      - "993:993"',
            '      - "465:465"',
            f'      - "${{HTTPS_PORT:-{https_port}}}:${{HTTPS_PORT:-{https_port}}}"',
            "    volumes:",
            "      - ./data:/var/lib/stalwart",
            "      - ./etc:/etc/stalwart",
            "      - ./logs:/var/log/stalwart",
            "      - ./certs:/etc/stalwart/certs:ro",
            "",
        ]
    )


def generate_docker_bootstrap_script(
    *,
    hostname: str,
    spec_path: Path,
    quartz_bin: str = "quartz",
    https_port: int = 8444,
    reset: bool = False,
    recovery_port: int = 18080,
    image: str = "stalwartlabs/stalwart:latest",
    configure_tailscale_serve: bool | None = None,
    webmail: bool = False,
    webmail_port: int = _WEBMAIL_DEFAULT_PORT,
    webmail_bin: Path | None = None,
) -> str:
    """Generate a bash script to issue certs, bootstrap, and configure a Dockerized Stalwart server."""
    clean_host = _normalize_fqdn(hostname)
    reject_newlines("image", image)
    use_ts_serve = (https_port != 443) if configure_tailscale_serve is None else configure_tailscale_serve
    q = shlex.quote
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        f"HOSTNAME={q(clean_host)}",
        f"SPEC_FILE={q(str(spec_path))}",
        f"QUARTZ_BIN={q(quartz_bin)}",
        f"IMAGE={q(image)}",
        f"HTTPS_PORT={q(str(https_port))}",
        f"RECOVERY_PORT={q(str(recovery_port))}",
        f"RECOVERY_URL={q(f'http://127.0.0.1:{recovery_port}')}",
        'CERT_FILE="${SCRIPT_DIR}/certs/${HOSTNAME}.crt"',
        'KEY_FILE="${SCRIPT_DIR}/certs/${HOSTNAME}.key"',
        "",
    ]
    lines.extend(
        _render_docker_recovery_helpers(
            container_name="quartz-stalwart-bootstrap",
            restart_compose_on_cleanup=False,
        )
    )
    lines.extend(
        [
            'if [[ -f "${SCRIPT_DIR}/docker-compose.yml" ]]; then',
            '  docker compose -f "${SCRIPT_DIR}/docker-compose.yml" stop stalwart >/dev/null 2>&1 || true',
            "fi",
            'mkdir -p "${SCRIPT_DIR}/data" "${SCRIPT_DIR}/etc" "${SCRIPT_DIR}/logs" "${SCRIPT_DIR}/certs"',
            "",
        ]
    )
    if reset:
        lines.extend(
            [
                'BACKUP_DIR="${SCRIPT_DIR}/backups/stalwart-$(date -u +%Y%m%dT%H%M%SZ)"',
                'echo "==> Reset requested: backing up existing Docker Stalwart state to ${BACKUP_DIR}..."',
                'mkdir -p "${BACKUP_DIR}" && chmod 700 "${BACKUP_DIR}"',
                'if [[ -d "${SCRIPT_DIR}/etc" ]]; then cp -a "${SCRIPT_DIR}/etc" "${BACKUP_DIR}/etc"; fi',
                'if [[ -d "${SCRIPT_DIR}/data" ]]; then cp -a "${SCRIPT_DIR}/data" "${BACKUP_DIR}/data"; fi',
                'rm -f "${SCRIPT_DIR}/etc/config.json"',
                'find "${SCRIPT_DIR}/data" -mindepth 1 -maxdepth 1 -exec rm -rf {} +',
                "",
            ]
        )

    lines.extend(
        [
            'echo "==> Issuing Tailscale TLS certificate into ${SCRIPT_DIR}/certs/..."',
            "if command -v tailscale >/dev/null 2>&1; then",
            '  tailscale cert --cert-file "${CERT_FILE}" --key-file "${KEY_FILE}" "${HOSTNAME}"',
            '  chmod 600 "${KEY_FILE}"',
            'elif [[ ! -f "${CERT_FILE}" || ! -f "${KEY_FILE}" ]]; then',
            '  echo "ERROR: tailscale CLI not found and TLS certs missing at ${CERT_FILE}" >&2',
            "  exit 1",
            "fi",
            "",
            "RECOVERY_PW=\"$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')\"",
            'export STALWART_RECOVERY_ADMIN="admin:${RECOVERY_PW}"',
            "",
            'if [[ ! -f "${SCRIPT_DIR}/etc/config.json" ]]; then',
            '  echo "==> Phase 1: Bootstrapping Docker Stalwart config.json..."',
            "  run_recovery_container",
            '  "${QUARTZ_BIN}" channel provision-stalwart --phase bootstrap --spec "${SPEC_FILE}" --url "${RECOVERY_URL}"',
            '  docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true',
            "fi",
            "",
            'echo "==> Phase 2: Configuring Docker Stalwart listeners and accounts..."',
            "run_recovery_container",
            '"${QUARTZ_BIN}" channel provision-stalwart --phase configure --spec "${SPEC_FILE}" --url "${RECOVERY_URL}"',
            'docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true',
            "unset STALWART_RECOVERY_ADMIN RECOVERY_PW",
            'shred -u "${SPEC_FILE}" 2>/dev/null || rm -f "${SPEC_FILE}"',
            "",
            'echo "==> Starting docker compose stack..."',
            'HTTPS_PORT="${HTTPS_PORT}" docker compose -f "${SCRIPT_DIR}/docker-compose.yml" up -d',
            "",
        ]
    )
    if use_ts_serve:
        lines.extend(
            [
                "if command -v tailscale >/dev/null 2>&1; then",
                '  echo "==> Configuring tailscale serve /jmap proxy (keeping port 443 shared)..."',
                '  tailscale serve --https="${HTTPS_PORT}" off >/dev/null 2>&1 || true',
                "  tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap",
                "  tailscale serve --bg --set-path /.well-known/jmap http://127.0.0.1:8080/.well-known/jmap",
                "fi",
                "",
            ]
        )
    if webmail:
        eff_bin = webmail_bin or (Path.home() / ".local" / "bin" / "quartz-mail")
        lines.extend(
            _render_webmail_install_lines(
                webmail_bin=eff_bin,
                port=webmail_port,
                base_path=_WEBMAIL_DEFAULT_BASE_PATH,
                configure_tailscale_serve=use_ts_serve,
                reset=reset,
            )
        )
    lines.extend(['echo "Docker Stalwart setup complete."', ""])
    return "\n".join(lines)


def _default_launchd_path(executable: str, home: Path) -> str:
    """Build a reliable PATH for macOS launchd agents (Homebrew, ~/.local/bin, system)."""
    candidates: list[str] = []
    exe_path = Path(executable).expanduser()
    if exe_path.is_absolute():
        candidates.append(str(exe_path.parent))
    candidates.extend(
        [
            str(home / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )
    deduped: list[str] = []
    seen: set[str] = set()
    for entry in candidates:
        if entry and entry not in seen:
            seen.add(entry)
            deduped.append(entry)
    return ":".join(deduped)


def render_launchd_plist(
    *,
    inbox: str,
    allowed_senders: Sequence[str],
    jmap_url: str | None = None,
    password_file: Path | None = None,
    transport: str = "jmap",
    cwd: Path | None = None,
    executable: str = "quartz",
    label: str | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    env_path: str | None = None,
    acp_direct: bool = False,
    state_db: Path | None = None,
) -> str:
    """Render a macOS ``launchd`` plist for `quartz channel email` with PATH and no embedded secrets."""
    home = Path.home()
    work_dir = cwd if cwd is not None else home
    eff_label = label if label is not None else (ACP_LAUNCHD_LABEL if acp_direct else LAUNCHD_LABEL)
    default_log_prefix = "agy" if acp_direct else "email"
    out_log = (
        stdout_path if stdout_path is not None else home / ".quartz" / "channels" / f"{default_log_prefix}.out.log"
    )
    err_log = (
        stderr_path if stderr_path is not None else home / ".quartz" / "channels" / f"{default_log_prefix}.err.log"
    )
    effective_path = env_path if env_path is not None else _default_launchd_path(executable, home)

    reject_newlines("inbox", inbox)
    reject_newlines("executable", executable)
    reject_newlines("label", eff_label)
    reject_newlines("env_path", effective_path)
    for sender in allowed_senders:
        reject_newlines("allowed_senders", sender)

    if transport.strip().lower() != "jmap":
        raise ValueError(f"Unsupported transport: {transport!r}")
    url = (jmap_url or "").strip()
    if not url:
        raise ValueError("jmap_url is required when transport='jmap'")
    reject_newlines("jmap_url", url)
    pw_path = password_file if password_file is not None else home / ".quartz" / "channels" / "jmap.password"
    args = [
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
        str(pw_path),
        "--cwd",
        str(work_dir),
    ]
    if acp_direct:
        args.append("--acp-direct")
    eff_state_db = state_db if state_db is not None else (DEFAULT_ACP_STATE_DB if acp_direct else None)
    if eff_state_db is not None:
        reject_newlines("state_db", str(eff_state_db))
        args.extend(["--state-db", str(eff_state_db)])

    for sender in allowed_senders:
        args.extend(["--allow", sender])

    arg_lines = "\n".join(f"    <string>{xml_escape(a)}</string>" for a in args)
    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"',
            '  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
            '<plist version="1.0">',
            "<dict>",
            "  <key>Label</key>",
            f"  <string>{xml_escape(eff_label)}</string>",
            "  <key>ProgramArguments</key>",
            "  <array>",
            arg_lines,
            "  </array>",
            "  <key>EnvironmentVariables</key>",
            "  <dict>",
            "    <key>PATH</key>",
            f"    <string>{xml_escape(effective_path)}</string>",
            "  </dict>",
            "  <key>WorkingDirectory</key>",
            f"  <string>{xml_escape(str(work_dir))}</string>",
            "  <key>RunAtLoad</key>",
            "  <true/>",
            "  <key>KeepAlive</key>",
            "  <true/>",
            "  <key>StandardOutPath</key>",
            f"  <string>{xml_escape(str(out_log))}</string>",
            "  <key>StandardErrorPath</key>",
            f"  <string>{xml_escape(str(err_log))}</string>",
            "</dict>",
            "</plist>",
            "",
        ]
    )


def render_credentials_summary(
    *,
    hostname: str,
    domain: str,
    user_email: str,
    https_port: int,
    accounts: Sequence[StalwartAccountSpec],
    extra_inboxes: Sequence[str] = (),
    webmail_url: str | None = None,
    webmail_port: int = _WEBMAIL_DEFAULT_PORT,
) -> str:
    """Render the ``0600`` credentials summary with Thunderbird Android and remote-node cards."""
    remote_jmap_url = f"https://{hostname}"
    lines = [
        "================================================================",
        "Quartz Private Stalwart Credentials (KEEP FILE MODE 0600)",
        "================================================================",
        f"Hostname : {hostname}",
        f"Domain   : {domain}",
        f"JMAP URL : {remote_jmap_url}",
        "",
        "Accounts:",
    ]
    for acct in accounts:
        lines.append(f"  - {acct.name}@{domain}  ({acct.description or 'account'})")
        lines.append(f"    password: {acct.password}")

    if webmail_url:
        lines.extend(
            [
                "",
                "----------------------------------------------------------------",
                "Quartz Mail Webmail (Optional Browser Client)",
                "----------------------------------------------------------------",
                f"Tailnet URL : {webmail_url}",
                f"Local URL   : http://127.0.0.1:{webmail_port}{_WEBMAIL_DEFAULT_BASE_PATH}/",
                f"Account     : {user_email}",
            ]
        )

    lines.extend(
        [
            "",
            "----------------------------------------------------------------",
            "Thunderbird Android Manual Setup Card",
            "----------------------------------------------------------------",
            f"Email address : {user_email}",
            "Incoming IMAP :",
            f"  Server      : {hostname}",
            "  Port        : 993",
            "  Security    : SSL/TLS",
            "  Auth        : Normal password",
            f"  Username    : {user_email}",
            "Outgoing SMTP :",
            f"  Server      : {hostname}",
            "  Port        : 465",
            "  Security    : SSL/TLS",
            "  Auth        : Normal password",
            f"  Username    : {user_email}",
            "Tip: Enable Push (IMAP IDLE) and set Thunderbird + Tailscale",
            "     Android battery usage to Unrestricted.",
            "",
            "----------------------------------------------------------------",
            "Remote Node Setup Command (e.g. Mac Mini)",
            "----------------------------------------------------------------",
        ]
    )
    sample_remote = extra_inboxes[0] if extra_inboxes else f"macmini@{domain}"
    lines.append(
        _build_remote_setup_command(
            hostname=hostname,
            domain=domain,
            inbox=sample_remote,
            user_email=user_email,
        )
    )
    if https_port != 443:
        lines.append(
            f"# Note: port 443 is shared via tailscale serve (/jmap); Stalwart native HTTPS listens on :{https_port}."
        )
    lines.append("")
    return "\n".join(lines)


def _prompt_value(
    prompt: str,
    default: str,
    *,
    yes: bool,
    input_fn: Callable[[str], str],
) -> str:
    if yes:
        return default
    suffix = f" [{default}]" if default else ""
    reply = input_fn(f"{prompt}{suffix}: ").strip()
    return reply or default


def _build_stalwart_accounts(
    *,
    domain: str,
    user_email: str,
    inbox: str,
    extra_inboxes: Sequence[str],
) -> tuple[str, str, list[StalwartAccountSpec], list[str]]:
    user_local, norm_user_email = _split_account_name(user_email, domain, enforce_domain=True)
    inbox_local, norm_inbox = _split_account_name(inbox, domain, enforce_domain=True)

    seen: set[str] = set()
    accounts: list[StalwartAccountSpec] = []
    norm_extras: list[str] = []

    def add_account(local: str, description: str) -> None:
        key = local.lower()
        if key in seen:
            return
        seen.add(key)
        accounts.append(
            StalwartAccountSpec(
                name=local,
                password=secrets.token_urlsafe(18),
                description=description,
            )
        )

    add_account(user_local, "Personal inbox")
    add_account(inbox_local, "Local Quartz daemon")
    for raw_extra in extra_inboxes:
        if not raw_extra.strip():
            continue
        extra_local, extra_addr = _split_account_name(raw_extra, domain, enforce_domain=True)
        add_account(extra_local, "Remote Quartz daemon")
        norm_extras.append(extra_addr)

    return norm_user_email, norm_inbox, accounts, norm_extras


def _install_service_files(
    *,
    is_macos: bool,
    install_service: bool,
    inbox: str,
    allowed_senders: list[str],
    jmap_url: str | None,
    password_file: Path,
    out_dir: Path,
    transport: str,
    quartz_bin: str,
    systemd_unit_dir: Path,
    launchd_agents_dir: Path,
    acp_direct: bool = False,
) -> tuple[Path | None, Path | None]:
    state_db = (out_dir / "agy-state.db") if acp_direct else None
    if is_macos:
        plist_name = ACP_LAUNCHD_PLIST_NAME if acp_direct else LAUNCHD_PLIST_NAME
        log_prefix = "agy" if acp_direct else "email"
        plist = render_launchd_plist(
            inbox=inbox,
            allowed_senders=allowed_senders,
            jmap_url=jmap_url,
            password_file=password_file,
            transport=transport,
            executable=quartz_bin,
            stdout_path=out_dir / f"{log_prefix}.out.log",
            stderr_path=out_dir / f"{log_prefix}.err.log",
            acp_direct=acp_direct,
            state_db=state_db,
        )
        target = launchd_agents_dir / plist_name
        if install_service:
            write_private_file(target, plist, mode=0o644)
        return None, target

    unit_name = ACP_SYSTEMD_UNIT_NAME if acp_direct else SYSTEMD_UNIT_NAME
    unit = render_systemd_unit(
        inbox=inbox,
        allowed_senders=allowed_senders,
        executable=quartz_bin,
        transport=transport,
        jmap_url=jmap_url,
        password_file=password_file,
        acp_direct=acp_direct,
        state_db=state_db,
    )
    target = systemd_unit_dir / unit_name
    if install_service:
        write_private_file(target, unit, mode=0o644)
    return target, None


def _service_start_step(
    *,
    is_macos: bool,
    plist_path: Path | None,
    launchd_agents_dir: Path,
    unit_name: str = SYSTEMD_UNIT_NAME,
    plist_name: str = LAUNCHD_PLIST_NAME,
) -> str:
    if is_macos:
        return f"launchctl bootstrap gui/$(id -u) {plist_path or (launchd_agents_dir / plist_name)}"
    return f"systemctl --user daemon-reload && systemctl --user enable --now {unit_name}"


def _setup_stalwart_server(
    *,
    mode: Literal["stalwart-native", "stalwart-docker"],
    out_dir: Path,
    hostname: str,
    domain: str,
    user_email: str,
    inbox: str,
    extra_inboxes: Sequence[str],
    https_port: int,
    reset: bool,
    quartz_bin: str,
    install_service: bool,
    is_macos: bool,
    systemd_unit_dir: Path,
    launchd_agents_dir: Path,
    configure_tailscale_serve: bool | None,
    webmail: bool,
    webmail_port: int,
    acp_direct: bool = False,
    output_fn: Callable[[str], None],
) -> SetupResult:
    clean_host = _normalize_fqdn(hostname)
    norm_user_email, norm_inbox, accounts, norm_extras = _build_stalwart_accounts(
        domain=domain,
        user_email=user_email,
        inbox=inbox,
        extra_inboxes=extra_inboxes,
    )
    inbox_local, _ = _split_account_name(norm_inbox, domain, enforce_domain=True)
    local_password = next(a.password for a in accounts if a.name.lower() == inbox_local.lower())
    user_local, _ = _split_account_name(norm_user_email, domain, enforce_domain=True)
    user_password = next(a.password for a in accounts if a.name.lower() == user_local.lower())

    files: list[Path] = []
    pw_file = write_private_file(out_dir / "jmap.password", f"{local_password}\n", mode=0o600)
    files.append(pw_file)

    webmail_pw_file: Path | None = None
    webmail_url: str | None = None
    webmail_bin = (
        Path("/usr/local/bin/quartz-mail")
        if mode == "stalwart-native"
        else (Path.home() / ".local" / "bin" / "quartz-mail")
    )
    if webmail:
        webmail_pw_file = write_private_file(out_dir / "webmail.password", f"{user_password}\n", mode=0o600)
        files.append(webmail_pw_file)
        webmail_url = f"https://{clean_host}{_WEBMAIL_DEFAULT_BASE_PATH}/"

    cert_path = f"/etc/stalwart/certs/{clean_host}.crt"
    key_path = f"/etc/stalwart/certs/{clean_host}.key"
    spec = StalwartProvisionSpec(
        hostname=clean_host,
        domain=domain,
        cert_path=cert_path,
        key_path=key_path,
        https_port=https_port,
        accounts=tuple(accounts),
    )
    spec_path = write_provision_spec(spec, out_dir / "stalwart-provision-spec.json")
    files.append(spec_path)

    creds_text = render_credentials_summary(
        hostname=clean_host,
        domain=domain,
        user_email=norm_user_email,
        https_port=https_port,
        accounts=accounts,
        extra_inboxes=norm_extras,
        webmail_url=webmail_url,
        webmail_port=webmail_port,
    )
    creds_path = write_private_file(out_dir / "stalwart-credentials.txt", creds_text, mode=0o600)
    files.append(creds_path)

    apply_script: Path | None = None
    docker_compose_path: Path | None = None
    if mode == "stalwart-native":
        script_text = generate_native_apply_script(
            hostname=clean_host,
            spec_path=spec_path,
            quartz_bin=quartz_bin,
            https_port=https_port,
            reset=reset,
            configure_tailscale_serve=configure_tailscale_serve,
            webmail=webmail,
            webmail_port=webmail_port,
            webmail_bin=webmail_bin,
        )
        apply_script = write_private_file(out_dir / "apply-stalwart.sh", script_text, mode=0o700)
        files.append(apply_script)
        first_step = f"sudo {apply_script}"
    else:
        compose_text = generate_docker_compose(hostname=clean_host, https_port=https_port)
        docker_compose_path = write_private_file(out_dir / "docker-compose.yml", compose_text, mode=0o644)
        files.append(docker_compose_path)
        bootstrap_text = generate_docker_bootstrap_script(
            hostname=clean_host,
            spec_path=spec_path,
            quartz_bin=quartz_bin,
            https_port=https_port,
            reset=reset,
            configure_tailscale_serve=configure_tailscale_serve,
            webmail=webmail,
            webmail_port=webmail_port,
            webmail_bin=webmail_bin,
        )
        apply_script = write_private_file(out_dir / "bootstrap.sh", bootstrap_text, mode=0o700)
        files.append(apply_script)
        first_step = str(apply_script)

    jmap_url = f"https://{clean_host}"
    unit_name = ACP_SYSTEMD_UNIT_NAME if acp_direct else SYSTEMD_UNIT_NAME
    plist_name = ACP_LAUNCHD_PLIST_NAME if acp_direct else LAUNCHD_PLIST_NAME
    unit_path, plist_path = _install_service_files(
        is_macos=is_macos,
        install_service=install_service,
        inbox=norm_inbox,
        allowed_senders=[norm_user_email.lower()],
        jmap_url=jmap_url,
        password_file=pw_file,
        out_dir=out_dir,
        transport="jmap",
        quartz_bin=quartz_bin,
        systemd_unit_dir=systemd_unit_dir,
        launchd_agents_dir=launchd_agents_dir,
        acp_direct=acp_direct,
    )
    if unit_path is not None and install_service:
        files.append(unit_path)
    if plist_path is not None and install_service:
        files.append(plist_path)

    reg_path = save_channel_entry(
        "agy" if acp_direct else "email",
        {
            "kind": "acp_direct" if acp_direct else "email",
            "transport": "jmap",
            "inbox": norm_inbox,
            "jmap_url": jmap_url,
            "jmap_username": norm_inbox,
            "password_file": str(pw_file),
            "state_db": str((out_dir / "agy-state.db") if acp_direct else (out_dir / "state.db")),
            "allow_senders": [norm_user_email.lower()],
            "acp_direct": acp_direct,
            "unit_name": unit_name,
            "plist_name": plist_name,
        },
        path=out_dir / "config.json",
        set_default=not acp_direct,
    )
    files.append(reg_path)
    if webmail and webmail_pw_file is not None and webmail_url is not None:
        save_channel_entry(
            "webmail",
            {
                "kind": "webmail",
                "url": webmail_url,
                "port": webmail_port,
                "username": norm_user_email,
                "password_file": str(webmail_pw_file),
            },
            path=out_dir / "config.json",
        )

    webmail_service_path: Path | None = None
    detected_tailnet_user = detect_tailscale_user_login()
    allowed_tailnet_users = [detected_tailnet_user] if detected_tailnet_user else None
    if webmail and webmail_pw_file is not None and install_service:
        if is_macos:
            wm_plist = render_webmail_launchd_plist(
                webmail_bin=webmail_bin,
                port=webmail_port,
                base_path=_WEBMAIL_DEFAULT_BASE_PATH,
                username=norm_user_email,
                password_file=webmail_pw_file,
                log_dir=out_dir,
                allowed_tailnet_users=allowed_tailnet_users,
            )
            webmail_service_path = write_private_file(
                launchd_agents_dir / WEBMAIL_LAUNCHD_PLIST_NAME,
                wm_plist,
                mode=0o644,
            )
        else:
            wm_unit = render_webmail_systemd_unit(
                webmail_bin=webmail_bin,
                port=webmail_port,
                base_path=_WEBMAIL_DEFAULT_BASE_PATH,
                username=norm_user_email,
                password_file=webmail_pw_file,
                allowed_tailnet_users=allowed_tailnet_users,
            )
            webmail_service_path = write_private_file(
                systemd_unit_dir / WEBMAIL_SYSTEMD_UNIT_NAME,
                wm_unit,
                mode=0o644,
            )
        files.append(webmail_service_path)

    steps_list = [
        first_step,
        _service_start_step(
            is_macos=is_macos,
            plist_path=plist_path,
            launchd_agents_dir=launchd_agents_dir,
            unit_name=unit_name,
            plist_name=plist_name,
        ),
    ]
    if webmail:
        if is_macos:
            wm_plist_target = webmail_service_path or (launchd_agents_dir / WEBMAIL_LAUNCHD_PLIST_NAME)
            steps_list.append(f"launchctl bootstrap gui/$(id -u) {wm_plist_target}")
        else:
            steps_list.append(
                f"systemctl --user daemon-reload && systemctl --user enable --now {WEBMAIL_SYSTEMD_UNIT_NAME}"
            )
        if webmail_url:
            steps_list.append(f"Open Quartz Mail at {webmail_url}")
    steps_list.append("quartz channel doctor --send-test")
    next_steps = tuple(steps_list)

    output_fn(f"Wrote setup files to {out_dir}")
    output_fn(f"Credentials (0600): {creds_path}")
    output_fn("Next steps:")
    for idx, step in enumerate(next_steps, 1):
        output_fn(f"  {idx}. {step}")

    return SetupResult(
        mode=mode,
        output_dir=out_dir,
        jmap_url=jmap_url,
        inbox=norm_inbox,
        allowed_senders=(norm_user_email.lower(),),
        files_written=tuple(files),
        next_steps=next_steps,
        credentials_file=creds_path,
        apply_script=apply_script,
        systemd_unit_path=unit_path if install_service else None,
        launchd_plist_path=plist_path if install_service else None,
        docker_compose_path=docker_compose_path,
        webmail_service_path=webmail_service_path,
        webmail_url=webmail_url,
    )


def _setup_remote_node(
    *,
    out_dir: Path,
    hostname: str,
    domain: str,
    user_email: str,
    inbox: str,
    password: str | None,
    yes: bool,
    quartz_bin: str,
    install_service: bool,
    is_macos: bool,
    systemd_unit_dir: Path,
    launchd_agents_dir: Path,
    acp_direct: bool = False,
    output_fn: Callable[[str], None],
) -> SetupResult:
    _, norm_inbox = _split_account_name(inbox, domain)
    _, norm_user = _split_account_name(user_email, domain)
    jmap_url = hostname if hostname.startswith(("http://", "https://")) else f"https://{hostname}"

    secret = password or os.getenv("QUARTZ_JMAP_PASSWORD") or ""
    if not secret and not yes:
        output_fn(
            f"Need an account/password first? Run 'quartz channel add-account {norm_inbox}' on your Stalwart host."
        )
        secret = getpass.getpass(f"JMAP password for {norm_inbox}: ").strip()
    if not secret:
        raise ValueError(
            "Remote-node setup requires a JMAP password (via password param, QUARTZ_JMAP_PASSWORD, or prompt)."
        )

    files: list[Path] = []
    pw_name = "agy-jmap.password" if acp_direct else "jmap.password"
    pw_file = write_private_file(out_dir / pw_name, f"{secret}\n", mode=0o600)
    files.append(pw_file)

    unit_name = ACP_SYSTEMD_UNIT_NAME if acp_direct else SYSTEMD_UNIT_NAME
    plist_name = ACP_LAUNCHD_PLIST_NAME if acp_direct else LAUNCHD_PLIST_NAME
    unit_path, plist_path = _install_service_files(
        is_macos=is_macos,
        install_service=install_service,
        inbox=norm_inbox,
        allowed_senders=[norm_user.lower()],
        jmap_url=jmap_url,
        password_file=pw_file,
        out_dir=out_dir,
        transport="jmap",
        quartz_bin=quartz_bin,
        systemd_unit_dir=systemd_unit_dir,
        launchd_agents_dir=launchd_agents_dir,
        acp_direct=acp_direct,
    )
    reg_path = save_channel_entry(
        "agy" if acp_direct else "email",
        {
            "kind": "acp_direct" if acp_direct else "email",
            "transport": "jmap",
            "inbox": norm_inbox,
            "jmap_url": jmap_url,
            "jmap_username": norm_inbox,
            "password_file": str(pw_file),
            "state_db": str((out_dir / "agy-state.db") if acp_direct else (out_dir / "state.db")),
            "allow_senders": [norm_user.lower()],
            "acp_direct": acp_direct,
            "unit_name": unit_name,
            "plist_name": plist_name,
        },
        path=out_dir / "config.json",
        set_default=not acp_direct,
    )
    files.append(reg_path)
    log_prefix = "agy" if acp_direct else "email"
    if is_macos:
        if plist_path is not None and install_service:
            files.append(plist_path)
        next_steps = (
            _service_start_step(
                is_macos=True,
                plist_path=plist_path,
                launchd_agents_dir=launchd_agents_dir,
                unit_name=unit_name,
                plist_name=plist_name,
            ),
            f"tail -n 20 {out_dir / f'{log_prefix}.err.log'}",
            "quartz channel doctor --send-test",
        )
    else:
        if unit_path is not None and install_service:
            files.append(unit_path)
        next_steps = (
            _service_start_step(
                is_macos=False,
                plist_path=None,
                launchd_agents_dir=launchd_agents_dir,
                unit_name=unit_name,
                plist_name=plist_name,
            ),
            f"journalctl --user -u {unit_name} -n 20 --no-pager",
            "quartz channel doctor --send-test",
        )

    output_fn(f"Configured remote-node JMAP client in {out_dir}")
    output_fn("Next steps:")
    for idx, step in enumerate(next_steps, 1):
        output_fn(f"  {idx}. {step}")

    return SetupResult(
        mode="remote-node",
        output_dir=out_dir,
        jmap_url=jmap_url,
        inbox=norm_inbox,
        allowed_senders=(norm_user.lower(),),
        files_written=tuple(files),
        next_steps=next_steps,
        systemd_unit_path=unit_path if install_service else None,
        launchd_plist_path=plist_path if install_service else None,
    )


def _detect_existing_host_metadata(
    out_dir: Path,
    systemd_unit_dir: Path,
    launchd_agents_dir: Path | None = None,
) -> dict[str, str]:
    """Read non-secret host metadata (hostname, domain, user_email) from existing local setup files."""
    meta: dict[str, str] = {}
    creds_path = out_dir / "stalwart-credentials.txt"
    if creds_path.is_file():
        try:
            for raw_line in creds_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line.startswith("Hostname") and ":" in line:
                    meta.setdefault("hostname", line.split(":", 1)[1].strip())
                elif line.startswith("Domain") and ":" in line:
                    meta.setdefault("domain", line.split(":", 1)[1].strip())
                elif line.startswith("Email address") and ":" in line:
                    meta.setdefault("user_email", line.split(":", 1)[1].strip())
        except OSError:
            pass

    from quartz.channels.doctor import parse_launchd_plist_args, parse_systemd_unit_execstart

    service_data = parse_systemd_unit_execstart(systemd_unit_dir / SYSTEMD_UNIT_NAME)
    if not service_data:
        plist_path = (launchd_agents_dir / LAUNCHD_PLIST_NAME) if launchd_agents_dir else DEFAULT_LAUNCHD_PLIST_PATH
        service_data = parse_launchd_plist_args(plist_path)

    if "hostname" not in meta and isinstance(service_data.get("jmap_url"), str):
        host = urlsplit(service_data["jmap_url"]).hostname
        if host:
            meta["hostname"] = host
    if "domain" not in meta and isinstance(service_data.get("inbox"), str):
        inferred = _infer_domain_from_addresses(service_data["inbox"])
        if inferred:
            meta["domain"] = inferred
    if "user_email" not in meta:
        allows = service_data.get("allow_senders")
        if isinstance(allows, tuple) and allows:
            meta["user_email"] = str(allows[0])
    return meta


def _append_account_credentials(
    creds_path: Path,
    *,
    account: StalwartAccountSpec,
    domain: str,
    remote_setup_command: str,
) -> Path:
    address = f"{account.name}@{domain}"
    block = "\n".join(
        [
            "----------------------------------------------------------------",
            f"Added Account: {address} ({account.description or 'Remote Quartz daemon'})",
            "----------------------------------------------------------------",
            f"  - {address}  ({account.description or 'Remote Quartz daemon'})",
            f"    password: {account.password}",
            "",
            "Remote Node Setup Command:",
            remote_setup_command,
            "",
        ]
    )
    existing = ""
    if creds_path.is_file():
        existing = creds_path.read_text(encoding="utf-8")
        if existing and not existing.endswith("\n"):
            existing += "\n"
        if existing:
            existing += "\n"
    return write_private_file(creds_path, existing + block, mode=0o600)


def run_channel_add_account(
    *,
    account: str,
    hostname: str | None = None,
    domain: str | None = None,
    user_email: str | None = None,
    description: str = "Remote Quartz daemon",
    password: str | None = None,
    reset_password: bool = False,
    mode: Literal["stalwart-native", "stalwart-docker"] | None = None,
    output_dir: Path | None = None,
    systemd_unit_dir: Path | None = None,
    launchd_agents_dir: Path | None = None,
    quartz_bin: str | None = None,
    output_fn: Callable[[str], None] = print,
) -> AddAccountResult:
    """Create a surgical Stalwart add-account script and append credentials to stalwart-credentials.txt."""
    out_dir = (output_dir or _DEFAULT_OUTPUT_DIR).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    eff_systemd_dir = (systemd_unit_dir or _SYSTEMD_USER_DIR).expanduser()
    eff_launchd_dir = (launchd_agents_dir or _LAUNCHD_AGENTS_DIR).expanduser()
    effective_quartz_bin = _resolve_quartz_bin(quartz_bin)

    detected = _detect_existing_host_metadata(out_dir, eff_systemd_dir, eff_launchd_dir)
    explicit_domain = domain.strip() if domain else ""
    eff_domain = (
        explicit_domain or _infer_domain_from_addresses(account) or detected.get("domain") or "example.internal"
    )
    local_name, norm_address = _split_account_name(account, eff_domain, enforce_domain=bool(explicit_domain))
    _, norm_domain = norm_address.split("@", 1)

    raw_hostname = (hostname.strip() if hostname else "") or detected.get("hostname") or detect_tailscale_fqdn() or ""
    if not raw_hostname:
        raise ValueError("Could not detect Stalwart server FQDN. Pass --hostname <host.tailnet.ts.net>.")
    eff_hostname = _normalize_fqdn(raw_hostname)

    eff_user_email = (user_email.strip() if user_email else "") or detected.get("user_email") or f"user@{norm_domain}"
    _, norm_user_email = _split_account_name(eff_user_email, norm_domain)

    eff_mode: Literal["stalwart-native", "stalwart-docker"]
    if mode is not None:
        eff_mode = mode
    elif (out_dir / "docker-compose.yml").is_file():
        eff_mode = "stalwart-docker"
    else:
        eff_mode = "stalwart-native"

    acct_password = password if password is not None else secrets.token_urlsafe(18)
    acct_spec = StalwartAccountSpec(
        name=local_name,
        password=acct_password,
        description=description.strip() or "Remote Quartz daemon",
    )
    slug = _sanitize_file_slug(local_name)
    spec = StalwartProvisionSpec(
        hostname=eff_hostname,
        domain=norm_domain,
        accounts=(acct_spec,),
    )
    spec_path = write_provision_spec(spec, out_dir / f"add-account-{slug}-spec.json")

    if eff_mode == "stalwart-native":
        script_text = generate_native_add_account_script(
            spec_path=spec_path,
            quartz_bin=effective_quartz_bin,
            allow_update=reset_password,
        )
        apply_script = write_private_file(out_dir / f"add-account-{slug}.sh", script_text, mode=0o700)
        run_step = f"sudo {apply_script}"
    else:
        script_text = generate_docker_add_account_script(
            spec_path=spec_path,
            quartz_bin=effective_quartz_bin,
            allow_update=reset_password,
        )
        apply_script = write_private_file(out_dir / f"add-account-{slug}.sh", script_text, mode=0o700)
        run_step = str(apply_script)

    remote_cmd = _build_remote_setup_command(
        hostname=eff_hostname,
        domain=norm_domain,
        inbox=norm_address,
        user_email=norm_user_email,
    )
    creds_path = _append_account_credentials(
        out_dir / "stalwart-credentials.txt",
        account=acct_spec,
        domain=norm_domain,
        remote_setup_command=remote_cmd,
    )

    next_steps = (
        run_step,
        f"Copy the password for {norm_address} from {creds_path}",
        f"On the remote machine, run: {remote_cmd}",
    )
    output_fn(f"Prepared Stalwart account {norm_address} (mode={eff_mode})")
    output_fn(f"Credentials updated (0600): {creds_path}")
    output_fn("Next steps:")
    for idx, step in enumerate(next_steps, 1):
        output_fn(f"  {idx}. {step}")

    return AddAccountResult(
        mode=eff_mode,
        address=norm_address,
        hostname=eff_hostname,
        domain=norm_domain,
        user_email=norm_user_email,
        description=acct_spec.description,
        apply_script=apply_script,
        spec_path=spec_path,
        credentials_file=creds_path,
        remote_setup_command=remote_cmd,
        next_steps=next_steps,
    )


def run_channel_setup(
    *,
    mode: SetupMode | None = None,
    hostname: str | None = None,
    domain: str | None = None,
    user_email: str | None = None,
    inbox: str | None = None,
    extra_inboxes: Sequence[str] = (),
    https_port: int | None = None,
    reset: bool = False,
    yes: bool = False,
    output_dir: Path | None = None,
    password: str | None = None,
    quartz_bin: str | None = None,
    install_service: bool = True,
    systemd_unit_dir: Path | None = None,
    launchd_agents_dir: Path | None = None,
    target_platform: str | None = None,
    configure_tailscale_serve: bool | None = None,
    webmail: bool | None = None,
    webmail_port: int = _WEBMAIL_DEFAULT_PORT,
    acp_direct: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> SetupResult:
    """Run interactive or non-interactive channel setup and write private config artifacts."""
    out_dir = (output_dir or _DEFAULT_OUTPUT_DIR).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_quartz_bin = _resolve_quartz_bin(quartz_bin)
    eff_systemd_dir = (systemd_unit_dir or _SYSTEMD_USER_DIR).expanduser()
    eff_launchd_dir = (launchd_agents_dir or _LAUNCHD_AGENTS_DIR).expanduser()
    is_macos = (target_platform or platform.system()).lower() == "darwin"

    chosen_mode: SetupMode
    if mode is not None:
        if mode not in _VALID_MODES:
            raise ValueError(f"Unsupported setup mode {mode!r}. Choose from: {', '.join(_VALID_MODES)}")
        chosen_mode = mode
    else:
        default_mode: SetupMode = "stalwart-native" if detect_stalwart_installed() else "stalwart-docker"
        raw_mode = _prompt_value(
            f"Setup mode ({'/'.join(_VALID_MODES)})",
            default_mode,
            yes=yes,
            input_fn=input_fn,
        ).lower()
        if raw_mode not in _VALID_MODES:
            raise ValueError(f"Unsupported setup mode {raw_mode!r}. Choose from: {', '.join(_VALID_MODES)}")
        chosen_mode = raw_mode  # type: ignore[assignment]

    inferred_domain = _infer_domain_from_addresses(inbox, user_email)
    if domain is not None and domain.strip():
        eff_domain = domain.strip()
    elif inferred_domain is not None:
        eff_domain = inferred_domain
    else:
        eff_domain = _prompt_value("Mail domain", "example.internal", yes=yes, input_fn=input_fn)

    eff_user = user_email or _prompt_value(
        "Allowed sender email",
        f"user@{eff_domain}",
        yes=yes,
        input_fn=input_fn,
    )
    if chosen_mode == "remote-node":
        inbox_prompt = "Inbox for this remote machine"
        inbox_default = f"{_default_remote_inbox_local()}@{eff_domain}"
    else:
        inbox_prompt = "Local Quartz inbox"
        inbox_default = f"quartz@{eff_domain}"
    eff_inbox = inbox or _prompt_value(
        inbox_prompt,
        inbox_default,
        yes=yes,
        input_fn=input_fn,
    )

    if chosen_mode == "remote-node":
        eff_hostname = (
            hostname.strip()
            if hostname
            else _prompt_value(
                "Primary Stalwart server FQDN (e.g. host.tailnet.ts.net)",
                "",
                yes=yes,
                input_fn=input_fn,
            ).strip()
        )
        if not eff_hostname:
            raise ValueError(
                "Primary Stalwart server FQDN is required for remote-node setup (pass --hostname <host.tailnet.ts.net>)."
            )
        return _setup_remote_node(
            out_dir=out_dir,
            hostname=eff_hostname,
            domain=eff_domain,
            user_email=eff_user,
            inbox=eff_inbox,
            password=password,
            yes=yes,
            quartz_bin=effective_quartz_bin,
            install_service=install_service,
            is_macos=is_macos,
            systemd_unit_dir=eff_systemd_dir,
            launchd_agents_dir=eff_launchd_dir,
            acp_direct=acp_direct,
            output_fn=output_fn,
        )

    detected_fqdn = detect_tailscale_fqdn() or "mail.local.ts.net"
    raw_hostname = hostname or _prompt_value(
        "Stalwart server FQDN",
        detected_fqdn,
        yes=yes,
        input_fn=input_fn,
    )
    eff_hostname = _normalize_fqdn(raw_hostname)

    eff_extras = list(extra_inboxes)
    if not eff_extras and not yes:
        raw_extras = _prompt_value(
            "Extra remote machine inboxes (comma-separated, optional)",
            "",
            yes=False,
            input_fn=input_fn,
        )
        eff_extras = [item.strip() for item in raw_extras.split(",") if item.strip()]

    if https_port is not None:
        eff_https_port = https_port
    else:
        port_443_busy = detect_port_443_in_use_by_tailscale_serve()
        eff_https_port = 8444 if port_443_busy else 443

    if webmail is not None:
        eff_webmail = webmail
    elif yes:
        eff_webmail = False
    else:
        ans = _prompt_value(
            "Install optional quartz-mail webmail at /mail (y/N)",
            "n",
            yes=False,
            input_fn=input_fn,
        ).lower()
        eff_webmail = ans in ("y", "yes")

    return _setup_stalwart_server(
        mode=chosen_mode,
        out_dir=out_dir,
        hostname=eff_hostname,
        domain=eff_domain,
        user_email=eff_user,
        inbox=eff_inbox,
        extra_inboxes=eff_extras,
        https_port=eff_https_port,
        reset=reset,
        quartz_bin=effective_quartz_bin,
        install_service=install_service,
        is_macos=is_macos,
        systemd_unit_dir=eff_systemd_dir,
        launchd_agents_dir=eff_launchd_dir,
        configure_tailscale_serve=configure_tailscale_serve,
        webmail=eff_webmail,
        webmail_port=webmail_port,
        acp_direct=acp_direct,
        output_fn=output_fn,
    )
