"""Quartz Mail webmail download, systemd, and launchd unit helpers."""

from __future__ import annotations

import platform
import shlex
from collections.abc import Sequence
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from quartz.channels._common import reject_newlines

QUARTZ_MAIL_REPO = "danielwijaya93/quartz-mail"
WEBMAIL_SYSTEMD_UNIT_NAME = "quartz-mail.service"
WEBMAIL_LAUNCHD_LABEL = "com.quartz.mail"
WEBMAIL_LAUNCHD_PLIST_NAME = f"{WEBMAIL_LAUNCHD_LABEL}.plist"
_WEBMAIL_DEFAULT_PORT = 8505
_WEBMAIL_DEFAULT_BASE_PATH = "/mail"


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
        f'{pad}  curl --proto \'=https\' --tlsv1.2 -fsSL "${{WEBMAIL_URL}}" -o "${{WEBMAIL_BIN}}.tmp"',
        f'{pad}  curl --proto \'=https\' --tlsv1.2 -fsSL "${{WEBMAIL_SUMS_URL}}" -o "${{WEBMAIL_BIN}}.tmp.sha256sums"',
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


def _format_webmail_aliases(inboxes: Sequence[str], user_email: str) -> str:
    """Build a comma-separated ``short:email`` alias spec for ``quartz-mail --aliases``."""
    pairs: list[str] = []
    seen: set[str] = set()
    for addr in inboxes:
        clean = str(addr).strip().lower()
        if not clean or "@" not in clean:
            continue
        short = clean.split("@", 1)[0].strip()
        if not short or short in seen:
            continue
        seen.add(short)
        pairs.append(f"{short}:{clean}")
    clean_user = str(user_email).strip().lower()
    if clean_user and "me" not in seen:
        pairs.append(f"me:{clean_user}")
    return ",".join(pairs)


def render_webmail_systemd_unit(
    *,
    webmail_bin: Path,
    port: int,
    base_path: str,
    username: str,
    password_file: Path,
    stalwart_url: str = "http://127.0.0.1:8080",
    allowed_tailnet_users: Sequence[str] | None = None,
    aliases: str | None = None,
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
    if aliases and aliases.strip():
        reject_newlines("aliases", aliases.strip())
        exec_parts.extend(["--aliases", aliases.strip()])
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
    aliases: str | None = None,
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
    if aliases and aliases.strip():
        reject_newlines("aliases", aliases.strip())
        args.extend(["--aliases", aliases.strip()])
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
