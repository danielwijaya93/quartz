"""Diagnostic engine for verifying Quartz email channel setups (JMAP & AgentMail)."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import os
import plistlib
import re
import shlex
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit

import httpx2

from quartz.channels.agentmail import DEFAULT_API_BASE, DEFAULT_API_KEY_FILE, AgentMailAdapter
from quartz.channels.jmap import DEFAULT_PASSWORD_FILE, JmapAdapter, JmapConfig, JmapSession
from quartz.channels.outbound import send_proactive_email
from quartz.channels.store import DEFAULT_STORE_PATH
from quartz.channels.types import ChannelAdapter

__all__ = [
    "DEFAULT_LAUNCHD_PLIST_PATH",
    "DEFAULT_SYSTEMD_UNIT_PATH",
    "LAUNCHD_LABEL",
    "SYSTEMD_UNIT_NAME",
    "CheckStatus",
    "DoctorCheck",
    "DoctorOptions",
    "DoctorProbes",
    "DoctorReport",
    "parse_launchd_plist_args",
    "parse_systemd_unit_execstart",
    "run_channel_doctor",
]

CheckStatus = Literal["pass", "warn", "fail", "skip"]

SYSTEMD_UNIT_NAME = "quartz-channel-email.service"
DEFAULT_SYSTEMD_UNIT_PATH = Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME
LAUNCHD_LABEL = "com.quartz.channel.email"
DEFAULT_LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
_SUPPORTED_TRANSPORTS = frozenset({"jmap", "agentmail"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_TLS_WARN_DAYS = 21.0
_PROBE_TIMEOUT_S = 5.0
_CONNECT_TIMEOUT_S = 3.0
_MAIL_PORTS = ((993, "IMAPS"), (465, "SMTPS"))
_SYSTEMD_ESCAPE_RE = re.compile(r"%%|\\\\")

_STATUS_BADGE: dict[CheckStatus, str] = {
    "pass": "[PASS]",
    "warn": "[WARN]",
    "fail": "[FAIL]",
    "skip": "[SKIP]",
}

_STATUS_RANK: dict[CheckStatus, int] = {
    "skip": 0,
    "pass": 1,
    "warn": 2,
    "fail": 3,
}

_UNIT_VALUE_FLAGS: dict[str, str] = {
    "--transport": "transport",
    "--inbox": "inbox",
    "--jmap-url": "jmap_url",
    "--jmap-username": "jmap_username",
}

_UNIT_PATH_FLAGS: dict[str, str] = {
    "--password-file": "password_file",
    "--api-key-file": "api_key_file",
    "--state-db": "state_db",
}


@dataclasses.dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Result of a single diagnostic check."""

    name: str
    status: CheckStatus
    summary: str
    remediation: str | None = None
    details: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "remediation": self.remediation,
            "details": dict(self.details),
        }


@dataclasses.dataclass(frozen=True, slots=True)
class DoctorOptions:
    """Options controlling :func:`run_channel_doctor`."""

    transport: str | None = None
    inbox: str | None = None
    jmap_url: str | None = None
    jmap_username: str | None = None
    password_file: Path | None = None
    api_key_file: Path | None = None
    state_db: Path | None = None
    allow_senders: tuple[str, ...] = ()
    verify_tls: bool = True
    send_test: bool = False
    send_test_to: str | None = None
    systemd_unit_path: Path | None = None
    launchd_plist_path: Path | None = None
    check_local_ports: bool = True


@dataclasses.dataclass(frozen=True, slots=True)
class DoctorProbes:
    """Injectable system/network probes for deterministic testing."""

    run_command: Callable[[list[str], float], tuple[int, str, str]] | None = None
    inspect_tls_cert: Callable[[str, int, float], dict[str, Any]] | None = None
    tcp_connect: Callable[[str, int, float], bool] | None = None
    local_hostnames: Callable[[], set[str]] | None = None
    now_fn: Callable[[], float] | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated result of a `quartz channel doctor` run."""

    transport: str
    inbox: str | None
    server_url: str | None
    checks: tuple[DoctorCheck, ...]

    @property
    def ok(self) -> bool:
        """Return True iff no check failed."""
        return all(check.status != "fail" for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        counts: dict[str, int] = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
        for check in self.checks:
            counts[check.status] += 1
        return {
            "ok": self.ok,
            "transport": self.transport,
            "inbox": self.inbox,
            "server_url": self.server_url,
            "summary": counts,
            "checks": [check.to_dict() for check in self.checks],
        }

    def format_text(self) -> str:
        """Format the report as crisp, scannable CLI text."""
        header_parts = [f"transport={self.transport or 'unknown'}"]
        if self.inbox:
            header_parts.append(f"inbox={self.inbox}")
        if self.server_url:
            header_parts.append(f"server={self.server_url}")
        lines = [f"Quartz channel doctor ({', '.join(header_parts)})", ""]

        counts: dict[str, int] = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
        for check in self.checks:
            counts[check.status] += 1
            badge = _STATUS_BADGE[check.status]
            lines.append(f"{badge} {check.name}: {check.summary}")
            if check.remediation:
                lines.append(f"       Fix: {check.remediation}")

        lines.append("")
        verdict = "OK" if self.ok else "FAILED"
        lines.append(
            f"Summary: {verdict} — "
            f"{counts['pass']} passed, {counts['warn']} warnings, "
            f"{counts['fail']} failed, {counts['skip']} skipped"
        )
        return "\n".join(lines)


@dataclasses.dataclass(frozen=True, slots=True)
class _ResolvedConfig:
    transport: str
    inbox: str | None
    jmap_url: str | None
    jmap_username: str | None
    password_file: Path
    api_key_file: Path
    state_db: Path
    allow_senders: tuple[str, ...]
    unit_path: Path
    launchd_plist_path: Path
    service_kind: Literal["systemd", "launchd"]
    sources: dict[str, str]


def _unescape_systemd_value(value: str) -> str:
    return _SYSTEMD_ESCAPE_RE.sub(lambda m: "%" if m.group(0) == "%%" else "\\", value)


def _extract_execstart_line(unit_text: str) -> str | None:
    in_service = False
    joined_lines: list[str] = []
    continuation = ""
    for raw_line in unit_text.splitlines():
        if continuation:
            line = continuation + raw_line.lstrip()
            continuation = ""
        else:
            line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\") and not line.endswith("\\\\"):
            continuation = line[:-1]
            continue
        joined_lines.append(line)

    exec_start: str | None = None
    for line in joined_lines:
        if line.startswith("[") and line.endswith("]"):
            in_service = line[1:-1].strip().lower() == "service"
            continue
        if not in_service or not line.startswith("ExecStart"):
            continue
        key, sep, val = line.partition("=")
        if sep != "=" or key.strip() != "ExecStart":
            continue
        cleaned = val.strip()
        exec_start = cleaned or None
    return exec_start


def _split_flag_token(tokens: list[str], idx: int) -> tuple[str, str | None, int]:
    token = tokens[idx]
    if "=" in token:
        flag, value = token.split("=", 1)
        return flag, value, idx + 1
    if idx + 1 < len(tokens):
        return token, tokens[idx + 1], idx + 2
    return token, None, idx + 1


def _parse_channel_cli_tokens(tokens: Sequence[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    allows: list[str] = []
    token_list = list(tokens)
    idx = 0
    while idx < len(token_list):
        token = token_list[idx]
        if not token.startswith("--"):
            idx += 1
            continue
        flag, value, next_idx = _split_flag_token(token_list, idx)
        idx = next_idx
        if value is None:
            continue
        if flag in _UNIT_VALUE_FLAGS:
            key = _UNIT_VALUE_FLAGS[flag]
            parsed[key] = value.strip().lower() if key == "transport" else value.strip()
        elif flag in _UNIT_PATH_FLAGS:
            parsed[_UNIT_PATH_FLAGS[flag]] = Path(value).expanduser()
        elif flag == "--allow":
            sender = value.strip().lower()
            if sender:
                allows.append(sender)

    if allows:
        parsed["allow_senders"] = tuple(allows)
    return parsed


def parse_systemd_unit_execstart(source: str | Path) -> dict[str, Any]:
    """Parse ``ExecStart=`` from a systemd user unit file or text.

    Extracts ``transport``, ``inbox``, ``jmap_url``, ``jmap_username``,
    ``password_file``, ``api_key_file``, ``state_db``, and ``allow_senders``.
    Returns an empty dict if *source* is a missing file or has no ``ExecStart=``.
    """
    if isinstance(source, Path):
        if not source.is_file():
            return {}
        try:
            unit_text = source.read_text(encoding="utf-8")
        except OSError:
            return {}
    else:
        unit_text = source

    exec_start = _extract_execstart_line(unit_text)
    if not exec_start:
        return {}
    try:
        tokens = shlex.split(_unescape_systemd_value(exec_start))
    except ValueError:
        return {}

    return _parse_channel_cli_tokens(tokens)


def parse_launchd_plist_args(source: str | bytes | Path) -> dict[str, Any]:
    """Parse ``ProgramArguments`` from a macOS ``launchd`` plist file or XML payload."""
    raw_bytes: bytes
    if isinstance(source, Path):
        if not source.is_file():
            return {}
        try:
            raw_bytes = source.read_bytes()
        except OSError:
            return {}
    elif isinstance(source, str):
        raw_bytes = source.encode("utf-8")
    else:
        raw_bytes = source

    try:
        data = plistlib.loads(raw_bytes)
    except plistlib.InvalidFileException, ValueError, OSError:
        return {}
    if not isinstance(data, Mapping):
        return {}
    prog_args = data.get("ProgramArguments")
    if not isinstance(prog_args, list):
        return {}
    return _parse_channel_cli_tokens([str(item) for item in prog_args])


def _sanitize_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _redact_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _url_has_userinfo(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlsplit(url.strip())
    return parsed.username is not None or parsed.password is not None


def _pick_str(
    cli_val: str | None,
    unit_val: str | None,
    env_name: str,
    *,
    service_source: str = "systemd",
) -> tuple[str | None, str]:
    if cli_val and cli_val.strip():
        return cli_val.strip(), "cli"
    if unit_val and unit_val.strip():
        return unit_val.strip(), service_source
    env_val = os.getenv(env_name, "").strip()
    if env_val:
        return env_val, "env"
    return None, "missing"


def _pick_path(
    cli_val: Path | None,
    unit_val: Path | None,
    default_val: Path,
    *,
    service_source: str = "systemd",
) -> tuple[Path, str]:
    if cli_val is not None:
        return Path(cli_val).expanduser(), "cli"
    if unit_val is not None:
        return Path(unit_val).expanduser(), service_source
    return default_val.expanduser(), "default"


def _resolve_allow_senders(
    cli_allow: tuple[str, ...],
    unit_allow: tuple[str, ...],
    *,
    service_source: str = "systemd",
) -> tuple[tuple[str, ...], str]:
    cleaned_cli = tuple(s.strip().lower() for s in cli_allow if s.strip())
    if cleaned_cli:
        return cleaned_cli, "cli"
    cleaned_unit = tuple(s.strip().lower() for s in unit_allow if s.strip())
    if cleaned_unit:
        return cleaned_unit, service_source
    env_raw = os.getenv("QUARTZ_CHANNEL_ALLOW", "")
    cleaned_env = tuple(s.strip().lower() for s in env_raw.split(",") if s.strip())
    if cleaned_env:
        return cleaned_env, "env"
    return (), "missing"


def _load_service_config(options: DoctorOptions) -> tuple[dict[str, Any], Path, Path, Literal["systemd", "launchd"]]:
    unit_path = (options.systemd_unit_path or DEFAULT_SYSTEMD_UNIT_PATH).expanduser()
    plist_path = (options.launchd_plist_path or DEFAULT_LAUNCHD_PLIST_PATH).expanduser()

    if options.launchd_plist_path is not None and options.systemd_unit_path is None:
        return parse_launchd_plist_args(plist_path), unit_path, plist_path, "launchd"
    if options.systemd_unit_path is not None:
        return parse_systemd_unit_execstart(unit_path), unit_path, plist_path, "systemd"
    if sys.platform == "darwin":
        plist_data = parse_launchd_plist_args(plist_path)
        if plist_data or not unit_path.is_file():
            return plist_data, unit_path, plist_path, "launchd"
        return parse_systemd_unit_execstart(unit_path), unit_path, plist_path, "systemd"
    unit_data = parse_systemd_unit_execstart(unit_path)
    if unit_data:
        return unit_data, unit_path, plist_path, "systemd"
    plist_data = parse_launchd_plist_args(plist_path)
    if plist_data:
        return plist_data, unit_path, plist_path, "launchd"
    return {}, unit_path, plist_path, "systemd"


def _resolve_config(options: DoctorOptions) -> _ResolvedConfig:
    unit_data, unit_path, plist_path, service_kind = _load_service_config(options)

    inbox, inbox_src = _pick_str(
        options.inbox,
        unit_data.get("inbox"),
        "QUARTZ_CHANNEL_INBOX",
        service_source=service_kind,
    )
    jmap_url, url_src = _pick_str(
        options.jmap_url,
        unit_data.get("jmap_url"),
        "QUARTZ_JMAP_URL",
        service_source=service_kind,
    )
    raw_transport, transport_src = _pick_str(
        options.transport,
        unit_data.get("transport"),
        "QUARTZ_CHANNEL_TRANSPORT",
        service_source=service_kind,
    )
    if raw_transport:
        transport = raw_transport.lower()
    elif jmap_url:
        transport = "jmap"
        transport_src = "inferred"
    elif "api_key_file" in unit_data and "password_file" not in unit_data:
        transport = "agentmail"
        transport_src = "inferred"
    elif "password_file" in unit_data:
        transport = "jmap"
        transport_src = "inferred"
    else:
        transport = "agentmail"
        transport_src = "default"

    jmap_username, user_src = _pick_str(
        options.jmap_username,
        unit_data.get("jmap_username"),
        "QUARTZ_JMAP_USERNAME",
        service_source=service_kind,
    )
    if not jmap_username and inbox:
        jmap_username = inbox
        user_src = f"inbox({inbox_src})"

    password_file, pw_src = _pick_path(
        options.password_file,
        unit_data.get("password_file"),
        DEFAULT_PASSWORD_FILE,
        service_source=service_kind,
    )
    api_key_file, key_src = _pick_path(
        options.api_key_file,
        unit_data.get("api_key_file"),
        DEFAULT_API_KEY_FILE,
        service_source=service_kind,
    )
    state_db, db_src = _pick_path(
        options.state_db,
        unit_data.get("state_db"),
        DEFAULT_STORE_PATH,
        service_source=service_kind,
    )
    unit_allow = unit_data.get("allow_senders")
    allow_senders, allow_src = _resolve_allow_senders(
        options.allow_senders,
        unit_allow if isinstance(unit_allow, tuple) else (),
        service_source=service_kind,
    )

    return _ResolvedConfig(
        transport=transport,
        inbox=inbox,
        jmap_url=jmap_url,
        jmap_username=jmap_username,
        password_file=password_file,
        api_key_file=api_key_file,
        state_db=state_db,
        allow_senders=allow_senders,
        unit_path=unit_path,
        launchd_plist_path=plist_path,
        service_kind=service_kind,
        sources={
            "transport": transport_src,
            "inbox": inbox_src,
            "jmap_url": url_src,
            "jmap_username": user_src,
            "password_file": pw_src,
            "api_key_file": key_src,
            "state_db": db_src,
            "allow_senders": allow_src,
        },
    )


def _default_run_command(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _default_tcp_connect(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _default_local_hostnames() -> set[str]:
    names = set(_LOOPBACK_HOSTS)
    for getter in (socket.gethostname, socket.getfqdn):
        with suppress(OSError):
            value = getter().strip().rstrip(".").lower()
            if value:
                names.add(value)
    return names


def _extract_cert_cn(cert: Mapping[str, Any]) -> str | None:
    subject = cert.get("subject")
    if isinstance(subject, (tuple, list)):
        for rdn in subject:
            for key, value in rdn:
                if key == "commonName" and value:
                    return str(value)
    san = cert.get("subjectAltName")
    if isinstance(san, (tuple, list)):
        for kind, value in san:
            if kind == "DNS" and value:
                return str(value)
    return None


def _default_inspect_tls_cert(host: str, port: int, timeout: float) -> dict[str, Any]:
    ctx = ssl.create_default_context()
    with (
        socket.create_connection((host, port), timeout=timeout) as sock,
        ctx.wrap_socket(sock, server_hostname=host) as tls_sock,
    ):
        cert = tls_sock.getpeercert() or {}
    not_after = cert.get("notAfter")
    not_after_ts = ssl.cert_time_to_seconds(not_after) if isinstance(not_after, str) else None
    return {
        "common_name": _extract_cert_cn(cert),
        "not_after": not_after,
        "not_after_ts": not_after_ts,
    }


def _url_host_and_port(url: str | None) -> tuple[str | None, int | None, str]:
    if not url:
        return None, None, ""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower() if parsed.hostname else None
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    port = parsed.port if parsed.port is not None else default_port
    return host, port, scheme


def _worst_status(*statuses: CheckStatus) -> CheckStatus:
    worst: CheckStatus = "skip"
    for status in statuses:
        if _STATUS_RANK[status] > _STATUS_RANK[worst]:
            worst = status
    return worst


def _check_config(cfg: _ResolvedConfig) -> DoctorCheck:
    sanitized_url = _sanitize_url(cfg.jmap_url)
    details: dict[str, Any] = {
        "transport": cfg.transport,
        "inbox": cfg.inbox,
        "server_url": sanitized_url,
        "jmap_username": cfg.jmap_username if cfg.transport == "jmap" else None,
        "allow_senders": list(cfg.allow_senders),
        "sources": dict(cfg.sources),
    }

    if cfg.transport not in _SUPPORTED_TRANSPORTS:
        return DoctorCheck(
            name="config",
            status="fail",
            summary=f"Unsupported transport {cfg.transport!r}",
            remediation="Use --transport jmap or --transport agentmail.",
            details=details,
        )

    missing: list[str] = []
    if not cfg.inbox:
        missing.append("--inbox (or QUARTZ_CHANNEL_INBOX)")
    if cfg.transport == "jmap" and not cfg.jmap_url:
        missing.append("--jmap-url (or QUARTZ_JMAP_URL)")
    if missing:
        return DoctorCheck(
            name="config",
            status="fail",
            summary=f"Missing required configuration: {', '.join(missing)}",
            remediation="Pass the missing flags, set env vars, or install a systemd unit via `quartz channel systemd --install`.",
            details=details,
        )

    if cfg.transport == "jmap":
        host, _port, scheme = _url_host_and_port(cfg.jmap_url)
        if scheme not in {"http", "https"} or not host:
            return DoctorCheck(
                name="config",
                status="fail",
                summary=f"Invalid JMAP server URL: {sanitized_url!r}",
                remediation="Use an http:// or https:// URL for --jmap-url.",
                details=details,
            )

    parts = [
        f"transport={cfg.transport} ({cfg.sources['transport']})",
        f"inbox={cfg.inbox} ({cfg.sources['inbox']})",
    ]
    if cfg.transport == "jmap" and sanitized_url:
        parts.append(f"server={sanitized_url} ({cfg.sources['jmap_url']})")

    if cfg.transport == "jmap" and _url_has_userinfo(cfg.jmap_url):
        return DoctorCheck(
            name="config",
            status="warn",
            summary=f"{', '.join(parts)}; URL contains embedded credentials",
            remediation="Remove user:pass from --jmap-url and use --jmap-username with --password-file.",
            details=details,
        )

    return DoctorCheck(
        name="config",
        status="pass",
        summary=", ".join(parts),
        details=details,
    )


def _check_credentials(cfg: _ResolvedConfig) -> tuple[DoctorCheck, str | None]:
    if cfg.transport == "jmap":
        cred_path = cfg.password_file
        env_name = "QUARTZ_JMAP_PASSWORD"
        label = "JMAP password"
    elif cfg.transport == "agentmail":
        cred_path = cfg.api_key_file
        env_name = "AGENTMAIL_API_KEY"
        label = "AgentMail API key"
    else:
        return (
            DoctorCheck(
                name="credentials",
                status="skip",
                summary="Skipped because transport is unsupported",
            ),
            None,
        )

    if cred_path.is_file():
        try:
            mode = stat.S_IMODE(cred_path.stat().st_mode)
            secret = cred_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            return (
                DoctorCheck(
                    name="credentials",
                    status="fail",
                    summary=f"Unable to read {label} file {cred_path}: {exc}",
                    remediation=f"Check file ownership and permissions on {cred_path}.",
                    details={"source": "file", "path": str(cred_path)},
                ),
                None,
            )
        if not secret:
            return (
                DoctorCheck(
                    name="credentials",
                    status="fail",
                    summary=f"{label} file {cred_path} is empty",
                    remediation=f"Write the {label} into {cred_path} and run: chmod 600 {cred_path}",
                    details={"source": "file", "path": str(cred_path)},
                ),
                None,
            )
        details: dict[str, Any] = {"source": "file", "path": str(cred_path)}
        if os.name == "posix":
            details["mode"] = f"{mode:04o}"
            if mode & 0o077:
                return (
                    DoctorCheck(
                        name="credentials",
                        status="warn",
                        summary=f"{label} file {cred_path} has loose permissions ({mode:04o})",
                        remediation=f"chmod 600 {cred_path}",
                        details=details,
                    ),
                    secret,
                )
        return (
            DoctorCheck(
                name="credentials",
                status="pass",
                summary=f"{label} loaded from {cred_path}",
                details=details,
            ),
            secret,
        )

    env_val = os.getenv(env_name, "").strip()
    if env_val:
        return (
            DoctorCheck(
                name="credentials",
                status="pass",
                summary=f"{label} loaded from environment variable {env_name}",
                details={"source": "env", "env_var": env_name},
            ),
            env_val,
        )

    return (
        DoctorCheck(
            name="credentials",
            status="fail",
            summary=f"{label} not found ({cred_path} missing and {env_name} unset)",
            remediation=f"Create {cred_path} with mode 0600 (chmod 600 {cred_path}) or export {env_name}.",
            details={"path": str(cred_path), "env_var": env_name},
        ),
        None,
    )


def _extract_tailscale_self_names(status_data: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    self_node = status_data.get("Self")
    if not isinstance(self_node, Mapping):
        return names
    dns_name = str(self_node.get("DNSName") or "").strip().rstrip(".").lower()
    if dns_name:
        names.add(dns_name)
    ips = self_node.get("TailscaleIPs")
    if isinstance(ips, list):
        for ip in ips:
            val = str(ip).strip().lower()
            if val:
                names.add(val)
    return names


def _check_tailscale_serve_routes(
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
    host: str,
    port: int | None,
) -> tuple[CheckStatus, str | None, str | None, dict[str, Any]]:
    is_ts_443 = host.endswith(".ts.net") and port in (None, 443)
    if not is_ts_443:
        return "pass", None, None, {}
    try:
        rc, stdout, stderr = run_cmd(["tailscale", "serve", "status"], _PROBE_TIMEOUT_S)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return "warn", f"Could not inspect `tailscale serve status`: {exc}", None, {}
    if rc != 0:
        detail = (stderr or stdout).strip()
        return "warn", f"`tailscale serve status` returned exit {rc}: {detail}", None, {}
    has_jmap = "/jmap" in stdout
    has_well_known = "/.well-known/jmap" in stdout
    details = {"serve_has_jmap": has_jmap, "serve_has_well_known": has_well_known}
    if has_jmap and has_well_known:
        return "pass", "port 443 routes /jmap and /.well-known/jmap", None, details
    missing = [path for path, ok in (("/jmap", has_jmap), ("/.well-known/jmap", has_well_known)) if not ok]
    return (
        "warn",
        f"tailscale serve on port 443 missing route(s): {', '.join(missing)}",
        "Add tailscale serve path routes for /jmap and /.well-known/jmap, or use a dedicated Stalwart HTTPS port (e.g. :8444).",
        details,
    )


def _check_tailscale(
    cfg: _ResolvedConfig,
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
) -> tuple[DoctorCheck, set[str]]:
    host, port, _scheme = _url_host_and_port(cfg.jmap_url)
    host_str = host or ""
    is_ts_host = host_str.endswith(".ts.net")

    try:
        rc, stdout, stderr = run_cmd(["tailscale", "status", "--json"], _PROBE_TIMEOUT_S)
    except FileNotFoundError:
        if is_ts_host:
            return (
                DoctorCheck(
                    name="tailscale",
                    status="fail",
                    summary=f"Tailscale CLI not found, but JMAP host {host_str} is a .ts.net address",
                    remediation="Install Tailscale and connect this machine with `tailscale up`.",
                ),
                set(),
            )
        return (
            DoctorCheck(
                name="tailscale",
                status="skip",
                summary="Tailscale not installed (not required for non-.ts.net host)",
            ),
            set(),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (
            DoctorCheck(
                name="tailscale",
                status="fail" if is_ts_host else "warn",
                summary=f"Failed to run `tailscale status --json`: {exc}",
                remediation="Verify tailscaled is running (`tailscale status`).",
            ),
            set(),
        )

    if rc != 0:
        msg = (stderr or stdout).strip() or f"exit {rc}"
        return (
            DoctorCheck(
                name="tailscale",
                status="fail" if is_ts_host else "skip",
                summary=f"Tailscale status unavailable ({msg})",
                remediation="Start Tailscale with `tailscale up`." if is_ts_host else None,
            ),
            set(),
        )

    try:
        status_data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return (
            DoctorCheck(
                name="tailscale",
                status="fail" if is_ts_host else "warn",
                summary=f"Invalid JSON from `tailscale status --json`: {exc}",
            ),
            set(),
        )
    if not isinstance(status_data, Mapping):
        return (
            DoctorCheck(
                name="tailscale",
                status="fail" if is_ts_host else "warn",
                summary="Unexpected `tailscale status --json` payload",
            ),
            set(),
        )

    backend_state = str(status_data.get("BackendState") or "Unknown")
    self_names = _extract_tailscale_self_names(status_data)
    details: dict[str, Any] = {"backend_state": backend_state}
    if backend_state != "Running":
        return (
            DoctorCheck(
                name="tailscale",
                status="fail" if is_ts_host else "warn",
                summary=f"Tailscale backend state is {backend_state!r}",
                remediation="Connect Tailscale with `tailscale up`.",
                details=details,
            ),
            self_names,
        )

    is_local_ts_host = bool(host_str) and host_str.rstrip(".") in self_names
    if is_local_ts_host:
        route_status, route_note, route_fix, route_details = _check_tailscale_serve_routes(run_cmd, host_str, port)
        details.update(route_details)
    else:
        route_status, route_note, route_fix = (
            "pass",
            f"remote host {host_str}" if is_ts_host else None,
            None,
        )
    summary = "Tailscale connected"
    if route_note:
        summary = f"{summary}; {route_note}"
    return (
        DoctorCheck(
            name="tailscale",
            status=route_status,
            summary=summary,
            remediation=route_fix,
            details=details,
        ),
        self_names,
    )


def _find_listening_port_25(ss_output: str) -> list[str]:
    hits: list[str] = []
    for line in ss_output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        state = parts[0].upper()
        local_addr = parts[3] if state == "LISTEN" else parts[2]
        if state != "LISTEN" and parts[0].upper() not in {"TCP", "LISTEN"}:
            continue
        if local_addr.endswith(":25") and local_addr not in hits:
            hits.append(local_addr)
    return hits


def _probe_port_25(
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
    tcp_connect: Callable[[str, int, float], bool],
) -> tuple[list[str], str]:
    try:
        rc, stdout, _stderr = run_cmd(["ss", "-tln"], _PROBE_TIMEOUT_S)
        if rc == 0:
            return _find_listening_port_25(stdout), "ss"
    except FileNotFoundError, subprocess.TimeoutExpired, OSError:
        pass
    if tcp_connect("127.0.0.1", 25, _CONNECT_TIMEOUT_S):
        return ["127.0.0.1:25"], "tcp"
    return [], "tcp"


def _check_local_ports(
    cfg: _ResolvedConfig,
    options: DoctorOptions,
    local_names: set[str],
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
    tcp_connect: Callable[[str, int, float], bool],
) -> DoctorCheck:
    if not options.check_local_ports:
        return DoctorCheck(
            name="local_ports",
            status="skip",
            summary="Local port checks disabled",
        )
    host, _port, _scheme = _url_host_and_port(cfg.jmap_url)
    if not host:
        return DoctorCheck(
            name="local_ports",
            status="skip",
            summary="No JMAP host configured",
        )
    if host.rstrip(".") not in local_names:
        return DoctorCheck(
            name="local_ports",
            status="skip",
            summary=f"Remote host {host}; skipping local socket inspection",
        )

    port25_addrs, method = _probe_port_25(run_cmd, tcp_connect)
    mail_reach: dict[str, bool] = {}
    unreachable: list[str] = []
    for port, label in _MAIL_PORTS:
        ok = tcp_connect(host, port, _CONNECT_TIMEOUT_S)
        mail_reach[str(port)] = ok
        if not ok:
            unreachable.append(f"{port}/{label}")

    details: dict[str, Any] = {
        "method": method,
        "port_25_listeners": port25_addrs,
        "mail_ports": mail_reach,
    }
    notes: list[str] = []
    fixes: list[str] = []
    if port25_addrs:
        notes.append(f"Port 25 (public SMTP) is listening on {', '.join(port25_addrs)}")
        fixes.append("disable the `smtp` listener in Stalwart for private-only deployments")
    else:
        notes.append("Port 25 closed")

    if unreachable:
        notes.append(f"unreachable: {', '.join(unreachable)}")
        fixes.append(f"check Stalwart IMAPS/SMTPS listeners for {', '.join(unreachable)}")
    else:
        notes.append("ports 993/IMAPS and 465/SMTPS reachable")

    status: CheckStatus = "warn" if (port25_addrs or unreachable) else "pass"
    return DoctorCheck(
        name="local_ports",
        status=status,
        summary="; ".join(notes),
        remediation="; ".join(fixes) if fixes else None,
        details=details,
    )


def _evaluate_tls_port(
    host: str,
    port: int,
    label: str,
    inspect_tls: Callable[[str, int, float], dict[str, Any]],
    now_ts: float,
) -> tuple[CheckStatus, str, str | None, dict[str, Any]]:
    try:
        info = inspect_tls(host, port, _PROBE_TIMEOUT_S)
    except ssl.SSLCertVerificationError as exc:
        msg = str(exc)
        is_expired = "expired" in msg.lower()
        fix = (
            f"Renew the TLS certificate for {host} (e.g. `tailscale cert {host}`)."
            if is_expired
            else f"Verify certificate chain and hostname match for {host}:{port}."
        )
        return "fail", f"{port}/{label} TLS verification failed: {msg}", fix, {"error": msg}
    except (ssl.SSLError, OSError, TimeoutError) as exc:
        return (
            "warn",
            f"{port}/{label} unreachable or TLS handshake failed: {exc}",
            f"Verify {label} is listening with TLS on {host}:{port}.",
            {"error": str(exc)},
        )

    cn = info.get("common_name") or "unknown"
    days_remaining = info.get("days_remaining")
    if days_remaining is None and info.get("not_after_ts") is not None:
        days_remaining = (float(info["not_after_ts"]) - now_ts) / 86400.0
    if days_remaining is None and isinstance(info.get("not_after"), str):
        with suppress(ValueError):
            days_remaining = (ssl.cert_time_to_seconds(info["not_after"]) - now_ts) / 86400.0

    details: dict[str, Any] = {
        "common_name": cn,
        "not_after": info.get("not_after"),
        "days_remaining": round(float(days_remaining), 1) if days_remaining is not None else None,
    }
    if days_remaining is None:
        return "pass", f"{port}/{label} valid (CN={cn})", None, details
    days = float(days_remaining)
    if days < 0:
        return (
            "fail",
            f"{port}/{label} cert EXPIRED {abs(days):.0f}d ago (CN={cn})",
            f"Renew the TLS certificate for {host} (e.g. `tailscale cert {host}`) and reload Stalwart.",
            details,
        )
    if days < _TLS_WARN_DAYS:
        return (
            "warn",
            f"{port}/{label} cert expires in {days:.0f}d (CN={cn})",
            f"Renew soon (e.g. `tailscale cert {host}`) before expiry.",
            details,
        )
    return "pass", f"{port}/{label} valid (CN={cn}, {days:.0f}d left)", None, details


def _check_tls_mail_ports(
    cfg: _ResolvedConfig,
    options: DoctorOptions,
    inspect_tls: Callable[[str, int, float], dict[str, Any]],
    now_ts: float,
) -> DoctorCheck:
    if not options.verify_tls:
        return DoctorCheck(
            name="tls_mail_ports",
            status="skip",
            summary="TLS verification disabled (--insecure-tls)",
        )
    host, _port, scheme = _url_host_and_port(cfg.jmap_url)
    if not host:
        return DoctorCheck(
            name="tls_mail_ports",
            status="skip",
            summary="No JMAP host configured",
        )
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return DoctorCheck(
            name="tls_mail_ports",
            status="skip",
            summary="Local plain-HTTP dev server; skipping mail TLS checks",
        )

    statuses: list[CheckStatus] = []
    summaries: list[str] = []
    remediations: list[str] = []
    port_details: dict[str, Any] = {}
    for port, label in _MAIL_PORTS:
        st, summary, fix, detail = _evaluate_tls_port(host, port, label, inspect_tls, now_ts)
        statuses.append(st)
        summaries.append(summary)
        if fix and fix not in remediations:
            remediations.append(fix)
        port_details[str(port)] = detail

    return DoctorCheck(
        name="tls_mail_ports",
        status=_worst_status(*statuses),
        summary="; ".join(summaries),
        remediation=" ".join(remediations) if remediations else None,
        details=port_details,
    )


def _format_jmap_http_error(exc: httpx2.HTTPStatusError, secret: str | None) -> tuple[str, str]:
    status_code = exc.response.status_code
    if status_code == 401:
        return (
            "JMAP authentication failed (HTTP 401)",
            "Verify --jmap-username and the password in --password-file (or QUARTZ_JMAP_PASSWORD).",
        )
    if status_code == 403:
        return (
            "JMAP access forbidden (HTTP 403)",
            "Verify the account has JMAP mail and submission permissions in Stalwart.",
        )
    if status_code == 404:
        return (
            f"JMAP endpoint not found (HTTP 404 at {_sanitize_url(str(exc.request.url))})",
            "Verify --jmap-url points to the JMAP base/session URL and that /jmap matches the session apiUrl.",
        )
    return (
        _redact_secret(f"JMAP HTTP error {status_code} at {_sanitize_url(str(exc.request.url))}", secret),
        "Check server logs and JMAP reverse-proxy routing.",
    )


def _describe_jmap_session(cfg: _ResolvedConfig, session: JmapSession) -> DoctorCheck:
    sanitized_api = _sanitize_url(session.api_url)
    details: dict[str, Any] = {
        "account_id": session.account_id,
        "api_url": sanitized_api,
        "mailboxes_by_role": dict(session.mailboxes_by_role),
        "identity_id": session.identity_id,
        "identity_email": session.identity_email,
    }
    cfg_host, cfg_port, _ = _url_host_and_port(cfg.jmap_url)
    api_host, api_port, _ = _url_host_and_port(session.api_url)
    port_mismatch = bool(cfg_host and api_host and (cfg_host != api_host or cfg_port != api_port))
    if port_mismatch:
        details["api_origin_mismatch"] = True

    missing_required = [role for role in ("inbox",) if role not in session.mailboxes_by_role]
    missing_optional = [role for role in ("sent", "drafts") if role not in session.mailboxes_by_role]
    notes = [f"account={session.account_id}", f"apiUrl={sanitized_api}"]
    notes.append(f"mailboxes={','.join(sorted(session.mailboxes_by_role)) or 'none'}")
    if session.identity_id:
        notes.append(f"identity={session.identity_email or session.identity_id}")

    if missing_required:
        return DoctorCheck(
            name="jmap_discovery",
            status="fail",
            summary=f"Missing required mailbox role(s): {', '.join(missing_required)} ({'; '.join(notes)})",
            remediation="Ensure the JMAP account has an Inbox mailbox.",
            details=details,
        )

    warnings: list[str] = []
    if missing_optional:
        warnings.append(f"missing mailbox role(s): {', '.join(missing_optional)}")
    if not session.identity_id:
        warnings.append("no sender identity found (Identity/get)")
    if port_mismatch:
        warnings.append(f"apiUrl origin ({api_host}:{api_port}) differs from server URL ({cfg_host}:{cfg_port})")

    if warnings:
        return DoctorCheck(
            name="jmap_discovery",
            status="warn",
            summary=f"{'; '.join(notes)}; {'; '.join(warnings)}",
            remediation="Verify Stalwart identities, mailboxes, and reverse-proxy apiUrl host/port.",
            details=details,
        )
    return DoctorCheck(
        name="jmap_discovery",
        status="pass",
        summary="; ".join(notes),
        details=details,
    )


async def _check_jmap_discovery(
    cfg: _ResolvedConfig,
    options: DoctorOptions,
    secret: str | None,
    http_client: httpx2.AsyncClient | None,
) -> tuple[DoctorCheck, JmapAdapter | None]:
    if not cfg.jmap_url or not cfg.inbox or not secret:
        return (
            DoctorCheck(
                name="jmap_discovery",
                status="skip",
                summary="Skipped because config or credentials check failed",
            ),
            None,
        )
    adapter = JmapAdapter(
        JmapConfig(
            server_url=cfg.jmap_url,
            username=cfg.jmap_username or cfg.inbox,
            password=secret,
            self_address=cfg.inbox,
            verify_tls=options.verify_tls,
            send_retry_attempts=1,
        ),
        http_client=http_client,
    )
    try:
        session = await adapter.discover_session()
    except httpx2.HTTPStatusError as exc:
        summary, fix = _format_jmap_http_error(exc, secret)
        await adapter.close()
        return DoctorCheck(name="jmap_discovery", status="fail", summary=summary, remediation=fix), None
    except json.JSONDecodeError as exc:
        await adapter.close()
        return (
            DoctorCheck(
                name="jmap_discovery",
                status="fail",
                summary=f"JMAP endpoint returned non-JSON response ({exc})",
                remediation="Check that apiUrl points to Stalwart's JMAP endpoint (not another app on port 443).",
            ),
            None,
        )
    except Exception as exc:
        await adapter.close()
        return (
            DoctorCheck(
                name="jmap_discovery",
                status="fail",
                summary=_redact_secret(f"JMAP discovery failed: {exc}", secret),
                remediation="Verify --jmap-url, TLS certificates, network reachability, and credentials.",
            ),
            None,
        )

    return _describe_jmap_session(cfg, session), adapter


async def _check_agentmail_api(
    cfg: _ResolvedConfig,
    secret: str | None,
    http_client: httpx2.AsyncClient | None,
) -> tuple[DoctorCheck, AgentMailAdapter | None]:
    if not cfg.inbox or not secret:
        return (
            DoctorCheck(
                name="agentmail_api",
                status="skip",
                summary="Skipped because config or credentials check failed",
            ),
            None,
        )

    owns_client = http_client is None
    client = http_client or httpx2.AsyncClient(timeout=15.0)
    adapter = AgentMailAdapter(inbox_id=cfg.inbox, api_key=secret, http_client=client, send_retry_attempts=1)
    url = f"{DEFAULT_API_BASE}/inboxes/{quote(cfg.inbox, safe='')}/messages"
    try:
        resp = await client.get(url, params={"limit": 1}, headers={"Authorization": f"Bearer {secret}"})
        resp.raise_for_status()
        resp.json()
    except httpx2.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 403):
            summary = f"AgentMail authentication failed (HTTP {code})"
            fix = "Verify the API key in --api-key-file or AGENTMAIL_API_KEY."
        elif code == 404:
            summary = f"AgentMail inbox {cfg.inbox!r} not found (HTTP 404)"
            fix = "Verify --inbox matches an existing AgentMail inbox ID/address."
        else:
            summary = _redact_secret(f"AgentMail API returned HTTP {code}", secret)
            fix = "Check AgentMail service status and inbox configuration."
        if owns_client:
            await client.aclose()
        return DoctorCheck(name="agentmail_api", status="fail", summary=summary, remediation=fix), None
    except Exception as exc:
        if owns_client:
            await client.aclose()
        return (
            DoctorCheck(
                name="agentmail_api",
                status="fail",
                summary=_redact_secret(f"AgentMail API check failed: {exc}", secret),
                remediation="Verify network connectivity to api.agentmail.to and API key validity.",
            ),
            None,
        )

    check = DoctorCheck(
        name="agentmail_api",
        status="pass",
        summary=f"AgentMail inbox {cfg.inbox} reachable",
        details={"inbox": cfg.inbox, "api_base": DEFAULT_API_BASE},
    )
    return check, adapter


def _check_launchd_service(
    cfg: _ResolvedConfig,
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
) -> DoctorCheck:
    plist_exists = cfg.launchd_plist_path.is_file()
    try:
        rc, stdout, stderr = run_cmd(["launchctl", "list", LAUNCHD_LABEL], _PROBE_TIMEOUT_S)
    except FileNotFoundError:
        return DoctorCheck(
            name="service",
            status="skip",
            summary="launchctl not available on this platform",
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return DoctorCheck(
            name="service",
            status="warn",
            summary=f"Could not query launchd agent: {exc}",
        )

    details = {
        "plist_path": str(cfg.launchd_plist_path),
        "plist_installed": plist_exists,
        "label": LAUNCHD_LABEL,
        "rc": rc,
    }
    if rc == 0:
        return DoctorCheck(
            name="service",
            status="pass",
            summary=f"{LAUNCHD_LABEL} is loaded (launchd)",
            details=details,
        )
    if not plist_exists:
        return DoctorCheck(
            name="service",
            status="warn",
            summary=f"{LAUNCHD_LABEL} is not installed ({cfg.launchd_plist_path})",
            remediation="Install it with `quartz channel setup --mode remote-node`.",
            details=details,
        )
    err_hint = (stderr or stdout).strip().splitlines()[0] if (stderr or stdout).strip() else f"exit {rc}"
    return DoctorCheck(
        name="service",
        status="warn",
        summary=f"{LAUNCHD_LABEL} is not loaded ({err_hint})",
        remediation=f"Load it with: launchctl load -w {cfg.launchd_plist_path}",
        details=details,
    )


def _check_service(
    cfg: _ResolvedConfig,
    run_cmd: Callable[[list[str], float], tuple[int, str, str]],
    *,
    is_default_runner: bool,
) -> DoctorCheck:
    if cfg.service_kind == "launchd":
        if is_default_runner and sys.platform != "darwin":
            return DoctorCheck(
                name="service",
                status="skip",
                summary="launchd user agents are only checked on macOS",
            )
        return _check_launchd_service(cfg, run_cmd)

    if is_default_runner and sys.platform != "linux":
        return DoctorCheck(
            name="service",
            status="skip",
            summary="systemd user services are only checked on Linux",
        )
    unit_exists = cfg.unit_path.is_file()
    try:
        rc, stdout, stderr = run_cmd(["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME], _PROBE_TIMEOUT_S)
    except FileNotFoundError:
        return DoctorCheck(
            name="service",
            status="skip",
            summary="systemctl not available on this platform",
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return DoctorCheck(
            name="service",
            status="warn",
            summary=f"Could not query systemd user unit: {exc}",
        )

    state = (stdout or stderr).strip().splitlines()[0] if (stdout or stderr).strip() else "unknown"
    details = {"unit_path": str(cfg.unit_path), "unit_installed": unit_exists, "active_state": state}
    if rc == 0 and state == "active":
        return DoctorCheck(
            name="service",
            status="pass",
            summary=f"{SYSTEMD_UNIT_NAME} is active",
            details=details,
        )
    if state == "failed":
        return DoctorCheck(
            name="service",
            status="fail",
            summary=f"{SYSTEMD_UNIT_NAME} is in failed state",
            remediation=f"Inspect logs with: journalctl --user -u {SYSTEMD_UNIT_NAME} -n 50",
            details=details,
        )
    if not unit_exists:
        return DoctorCheck(
            name="service",
            status="warn",
            summary=f"{SYSTEMD_UNIT_NAME} is not installed ({cfg.unit_path})",
            remediation="Install it with `quartz channel systemd --install` (or `quartz channel setup`).",
            details=details,
        )
    return DoctorCheck(
        name="service",
        status="warn",
        summary=f"{SYSTEMD_UNIT_NAME} is {state}",
        remediation=f"Start it with: systemctl --user enable --now {SYSTEMD_UNIT_NAME}",
        details=details,
    )


def _check_state_db(cfg: _ResolvedConfig) -> DoctorCheck:
    db_path = cfg.state_db
    if not db_path.is_file():
        return DoctorCheck(
            name="state_db",
            status="skip",
            summary=f"{db_path} does not exist yet (will be created on first run)",
            details={"path": str(db_path), "exists": False},
        )
    try:
        uri = f"file:{quote(str(db_path.resolve()), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            tables = {
                str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            thread_count = int(conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]) if "threads" in tables else 0
            initialized = (
                sorted(str(row[0]) for row in conn.execute("SELECT channel FROM channel_meta").fetchall())
                if "channel_meta" in tables
                else []
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return DoctorCheck(
            name="state_db",
            status="fail",
            summary=f"Could not read state DB {db_path}: {exc}",
            remediation=f"Inspect or recreate {db_path} if corrupted.",
            details={"path": str(db_path), "exists": True},
        )

    init_label = ", ".join(initialized) if initialized else "none"
    return DoctorCheck(
        name="state_db",
        status="pass",
        summary=f"{db_path} readable ({thread_count} thread(s), initialized: {init_label})",
        details={
            "path": str(db_path),
            "exists": True,
            "thread_count": thread_count,
            "initialized_channels": initialized,
        },
    )


async def _check_send_test(
    cfg: _ResolvedConfig,
    options: DoctorOptions,
    adapter: ChannelAdapter | None,
    secret: str | None,
) -> DoctorCheck:
    recipient = (options.send_test_to or "").strip() or (cfg.allow_senders[0] if cfg.allow_senders else "")
    if not recipient:
        return DoctorCheck(
            name="send_test",
            status="fail",
            summary="No recipient configured for --send-test",
            remediation="Pass --send-test-to <email> or configure --allow / QUARTZ_CHANNEL_ALLOW.",
        )
    if adapter is None:
        return DoctorCheck(
            name="send_test",
            status="skip",
            summary="Skipped because channel API/discovery check did not succeed",
        )
    now_iso = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    try:
        sent = await send_proactive_email(
            adapter=adapter,
            store=None,
            recipient=recipient,
            subject="Quartz channel doctor health check",
            text=f"Health-check email from `quartz channel doctor` ({cfg.transport}) at {now_iso}.",
            render_html=True,
        )
    except Exception as exc:
        return DoctorCheck(
            name="send_test",
            status="fail",
            summary=_redact_secret(f"Failed to send test email to {recipient}: {exc}", secret),
            remediation="Verify outbound identity, SMTPS/API permissions, and recipient address.",
        )
    return DoctorCheck(
        name="send_test",
        status="pass",
        summary=f"Sent test email to {recipient} (thread={sent.thread_id}, message={sent.message_id or '-'})",
        details={
            "recipient": recipient,
            "thread_id": sent.thread_id,
            "message_id": sent.message_id,
        },
    )


async def _close_adapter(adapter: ChannelAdapter | None, *, owns_agentmail_client: bool) -> None:
    if adapter is None:
        return
    with suppress(Exception):
        await adapter.close()
    if owns_agentmail_client and isinstance(adapter, AgentMailAdapter):
        with suppress(Exception):
            await adapter._client.aclose()


async def run_channel_doctor(
    options: DoctorOptions,
    *,
    http_client: httpx2.AsyncClient | None = None,
    probes: DoctorProbes | None = None,
) -> DoctorReport:
    """Run all channel diagnostics and return a structured :class:`DoctorReport`."""
    active_probes = probes or DoctorProbes()
    is_default_runner = active_probes.run_command is None
    run_cmd = active_probes.run_command or _default_run_command
    inspect_tls = active_probes.inspect_tls_cert or _default_inspect_tls_cert
    tcp_connect = active_probes.tcp_connect or _default_tcp_connect
    get_local_names = active_probes.local_hostnames or _default_local_hostnames
    now_ts = (active_probes.now_fn or time.time)()

    cfg = _resolve_config(options)
    checks: list[DoctorCheck] = []

    config_check = _check_config(cfg)
    checks.append(config_check)

    cred_check, secret = _check_credentials(cfg)
    checks.append(cred_check)

    ts_check, ts_self_names = await asyncio.to_thread(_check_tailscale, cfg, run_cmd)
    checks.append(ts_check)

    adapter: ChannelAdapter | None = None
    owns_agentmail_client = False
    try:
        if cfg.transport == "jmap":
            local_names = get_local_names() | ts_self_names
            checks.append(await asyncio.to_thread(_check_local_ports, cfg, options, local_names, run_cmd, tcp_connect))
            checks.append(await asyncio.to_thread(_check_tls_mail_ports, cfg, options, inspect_tls, now_ts))
            if config_check.status == "fail":
                checks.append(
                    DoctorCheck(
                        name="jmap_discovery",
                        status="skip",
                        summary="Skipped because config check failed",
                    )
                )
            else:
                jmap_check, adapter = await _check_jmap_discovery(cfg, options, secret, http_client)
                checks.append(jmap_check)
        elif cfg.transport == "agentmail":
            if config_check.status == "fail":
                checks.append(
                    DoctorCheck(
                        name="agentmail_api",
                        status="skip",
                        summary="Skipped because config check failed",
                    )
                )
            else:
                owns_agentmail_client = http_client is None
                am_check, adapter = await _check_agentmail_api(cfg, secret, http_client)
                checks.append(am_check)

        checks.append(await asyncio.to_thread(_check_service, cfg, run_cmd, is_default_runner=is_default_runner))
        checks.append(await asyncio.to_thread(_check_state_db, cfg))

        if options.send_test:
            checks.append(await _check_send_test(cfg, options, adapter, secret))
    finally:
        await _close_adapter(adapter, owns_agentmail_client=owns_agentmail_client)

    return DoctorReport(
        transport=cfg.transport,
        inbox=cfg.inbox,
        server_url=_sanitize_url(cfg.jmap_url),
        checks=tuple(checks),
    )
