"""Interactive and non-interactive `quartz channel setup` & `add-account` wizards."""

from __future__ import annotations

import dataclasses
import getpass
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from quartz.channels._common import (
    DEFAULT_LAUNCHD_PLIST_PATH,
    LAUNCHD_LABEL,
    LAUNCHD_PLIST_NAME,
    SYSTEMD_UNIT_NAME,
    find_tailscale_bin,
    parse_tailscale_serve_port_443,
    write_private_file,
)
from quartz.channels.cli import render_systemd_unit
from quartz.channels.config import save_channel_entry
from quartz.channels.setup_units import (
    ACP_LAUNCHD_LABEL as ACP_LAUNCHD_LABEL,
)
from quartz.channels.setup_units import (
    ACP_LAUNCHD_PLIST_NAME,
    ACP_SYSTEMD_UNIT_NAME,
    _build_remote_setup_command,
    _normalize_fqdn,
    _sanitize_file_slug,
    _secure_proxy_slug,
    _secure_service_user,
    _split_account_name,
    generate_docker_add_account_script,
    generate_docker_bootstrap_script,
    generate_docker_compose,
    generate_native_add_account_script,
    generate_native_apply_script,
    generate_secure_proxy_apply_script,
    render_credentials_summary,
    render_launchd_plist,
    render_mailbox_proxy_launchd_plist,
)
from quartz.channels.setup_units import (
    _render_native_recovery_helpers as _render_native_recovery_helpers,
)
from quartz.channels.setup_webmail import (
    _WEBMAIL_DEFAULT_BASE_PATH,
    _WEBMAIL_DEFAULT_PORT,
    QUARTZ_MAIL_REPO,
    WEBMAIL_LAUNCHD_LABEL,
    WEBMAIL_LAUNCHD_PLIST_NAME,
    WEBMAIL_SYSTEMD_UNIT_NAME,
    _format_webmail_aliases,
    detect_webmail_artifact_name,
    render_webmail_launchd_plist,
    render_webmail_systemd_unit,
)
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
    "generate_secure_proxy_apply_script",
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
    proxy_socket: Path | None = None,
    plist_name_override: str | None = None,
    launchd_label: str | None = None,
    quartz_bin: str,
    systemd_unit_dir: Path,
    launchd_agents_dir: Path,
    acp_direct: bool = False,
) -> tuple[Path | None, Path | None]:
    state_db = (out_dir / "agy-state.db") if acp_direct else None
    if is_macos:
        plist_name = plist_name_override or (ACP_LAUNCHD_PLIST_NAME if acp_direct else LAUNCHD_PLIST_NAME)
        log_prefix = "agy" if acp_direct else "email"
        plist = render_launchd_plist(
            inbox=inbox,
            allowed_senders=allowed_senders,
            jmap_url=jmap_url,
            password_file=password_file,
            proxy_socket=proxy_socket,
            label=launchd_label,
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
        proxy_socket=proxy_socket,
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
    secure_proxy: bool = False,
    output_fn: Callable[[str], None],
) -> SetupResult:
    clean_host = _normalize_fqdn(hostname)
    if secure_proxy and is_macos:
        raise ValueError("secure-proxy setup currently supports Linux/systemd hosts only")
    if secure_proxy and mode == "stalwart-docker":
        raise ValueError("secure-proxy fresh setup currently supports stalwart-native only")
    norm_user_email, norm_inbox, accounts, norm_extras = _build_stalwart_accounts(
        domain=domain,
        user_email=user_email,
        inbox=inbox,
        extra_inboxes=extra_inboxes,
    )
    inbox_local, _ = _split_account_name(norm_inbox, domain, enforce_domain=True)
    inbox_slug = _secure_proxy_slug(norm_inbox)
    inbox_sock = Path(f"/run/quartz-mail-{inbox_slug}/{inbox_slug}.sock")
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
            secure_proxy=secure_proxy,
            secure_context=(
                {
                    "human_user": getpass.getuser(),
                    "human_home": Path.home(),
                    "human_uid": os.getuid(),
                    "user_email": norm_user_email,
                    "agent_inboxes": [norm_inbox] + [e for e in norm_extras if _secure_proxy_slug(e) == "agy"],
                    "webmail_aliases": _format_webmail_aliases([norm_inbox, *norm_extras], norm_user_email),
                    "webmail_allowed_tailnet_users": [detect_tailscale_user_login()]
                    if detect_tailscale_user_login()
                    else [],
                }
                if secure_proxy
                else None
            ),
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
        transport=("mailbox-proxy" if secure_proxy else "jmap"),
        proxy_socket=inbox_sock if secure_proxy else None,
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
            "transport": "mailbox-proxy" if secure_proxy else "jmap",
            "inbox": norm_inbox,
            "jmap_url": jmap_url,
            "jmap_username": norm_inbox,
            "password_file": str(Path(f"/etc/quartz-channels/{inbox_slug}.password")) if secure_proxy else str(pw_file),
            "proxy_socket": str(inbox_sock) if secure_proxy else None,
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
                "password_file": str(Path("/etc/quartz-mail/webmail.password"))
                if secure_proxy
                else str(webmail_pw_file),
            },
            path=out_dir / "config.json",
        )

    webmail_service_path: Path | None = None
    detected_tailnet_user = detect_tailscale_user_login()
    allowed_tailnet_users = [detected_tailnet_user] if detected_tailnet_user else None
    webmail_aliases = _format_webmail_aliases([norm_inbox, *norm_extras], norm_user_email)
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
                aliases=webmail_aliases or None,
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
                aliases=webmail_aliases or None,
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
    secure_proxy: bool = False,
    output_fn: Callable[[str], None],
) -> SetupResult:
    _, norm_inbox = _split_account_name(inbox, domain)
    _, norm_user = _split_account_name(user_email, domain)
    if secure_proxy and not is_macos:
        raise ValueError("secure remote-node setup currently supports macOS hosts only")
    slug = _secure_proxy_slug(norm_inbox) if secure_proxy else ""
    svc_user = _secure_service_user(slug) if secure_proxy else ""
    sock_path = Path(f"/tmp/quartz-mail-{slug}/{slug}.sock") if secure_proxy else None
    etc_cred = Path(f"/Library/Quartz/channels/{slug}.password") if secure_proxy else None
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
        transport=("mailbox-proxy" if secure_proxy else "jmap"),
        proxy_socket=sock_path if secure_proxy else None,
        plist_name_override=(f"com.quartz.channel.{slug}.plist" if secure_proxy else None),
        launchd_label=(f"com.quartz.channel.{slug}" if secure_proxy else None),
        quartz_bin=quartz_bin,
        systemd_unit_dir=systemd_unit_dir,
        launchd_agents_dir=launchd_agents_dir,
        acp_direct=acp_direct,
    )
    reg_path = save_channel_entry(
        "agy" if acp_direct else (slug if secure_proxy else "email"),
        {
            "kind": "acp_direct" if acp_direct else "email",
            "transport": "mailbox-proxy" if secure_proxy else "jmap",
            "inbox": norm_inbox,
            "jmap_url": jmap_url,
            "jmap_username": norm_inbox,
            "password_file": str(etc_cred) if (secure_proxy and etc_cred is not None) else str(pw_file),
            "proxy_socket": str(sock_path) if (secure_proxy and sock_path is not None) else None,
            "state_db": str((out_dir / "agy-state.db") if acp_direct else (out_dir / "state.db")),
            "allow_senders": [norm_user.lower()],
            "acp_direct": acp_direct,
            "unit_name": unit_name,
            "plist_name": plist_name,
        },
        path=out_dir / "config.json",
        set_default=(not acp_direct) and (not secure_proxy or slug in ("quartz", "macmini")),
    )
    files.append(reg_path)
    apply_script_path: Path | None = None
    if secure_proxy and sock_path is not None and etc_cred is not None:
        from quartz.channels.secure_repair import generate_macos_remote_secure_apply_script

        _proxy_plist_text = render_mailbox_proxy_launchd_plist(
            socket_path=sock_path,
            password_file=etc_cred,
            service_user=svc_user,
            allowed_uids=[os.getuid()],
            inbox=norm_inbox,
            jmap_url=jmap_url,
            executable=quartz_bin,
            slug=slug,
            home=Path.home(),
        )
        _mac_script = generate_macos_remote_secure_apply_script(
            human_user=getpass.getuser(),
            human_home=Path.home(),
            human_uid=os.getuid(),
            slug=slug,
            service_user=svc_user,
            etc_cred=etc_cred,
            staging_pw=pw_file,
            socket_path=sock_path,
            proxy_plist_text=_proxy_plist_text,
            worker_label=f"com.quartz.channel.{slug}",
            worker_plist_path=plist_path or (launchd_agents_dir / f"com.quartz.channel.{slug}.plist"),
            quartz_bin=quartz_bin,
        )
        apply_script_path = write_private_file(out_dir / f"apply-secure-remote-{slug}.sh", _mac_script, mode=0o700)
        files.append(apply_script_path)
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
        if secure_proxy and apply_script_path is not None:
            next_steps = (
                f"sudo {apply_script_path}",
                next_steps[1],
                f"{quartz_bin} channel doctor --plist-path {plist_path}",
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
        # Replace any previous Added Account block for this address instead of
        # accumulating stale passwords on repeated add-account runs.
        _lines = existing.splitlines()
        _kept: list[str] = []
        _i = 0
        while _i < len(_lines):
            if _lines[_i].startswith(f"Added Account: {address} ") or _lines[_i] == f"Added Account: {address}":
                if _kept and set(_kept[-1].strip()) == {"-"}:
                    _kept.pop()
                _i += 1
                while _i < len(_lines) and not _lines[_i].startswith("Remote Node Setup Command:"):
                    _i += 1
                _i += 1  # skip the remote command line
                if _i < len(_lines) and _lines[_i] == "":
                    _i += 1
                continue
            _kept.append(_lines[_i])
            _i += 1
        existing = "\n".join(_kept)
        if existing:
            existing = existing.rstrip("\n") + "\n\n"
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
    default_extra_inboxes: Sequence[str] = (),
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
    secure_proxy: bool | None = None,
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
        default_mode: SetupMode = "remote-node" if is_macos else "stalwart-native"
        raw_mode = _prompt_value(
            f"Setup mode ({'/'.join(_VALID_MODES)})",
            default_mode,
            yes=yes,
            input_fn=input_fn,
        ).lower()
        if raw_mode not in _VALID_MODES:
            raise ValueError(f"Unsupported setup mode {raw_mode!r}. Choose from: {', '.join(_VALID_MODES)}")
        chosen_mode = raw_mode  # type: ignore[assignment]

    if secure_proxy is None:
        eff_secure_proxy = (chosen_mode == "stalwart-native" and not is_macos) or (
            chosen_mode == "remote-node" and is_macos
        )
    else:
        eff_secure_proxy = bool(secure_proxy)

    inferred_domain = _infer_domain_from_addresses(inbox, user_email)
    if domain is not None and domain.strip():
        eff_domain = domain.strip()
    elif inferred_domain is not None:
        eff_domain = inferred_domain
    else:
        eff_domain = _prompt_value(
            "Mail domain (use .internal or any IANA TLD like .network/.dev/.bot)",
            "example.internal",
            yes=yes,
            input_fn=input_fn,
        )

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
            secure_proxy=eff_secure_proxy,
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
        auto_extras = [
            item if "@" in item else f"{item}@{eff_domain}" for item in default_extra_inboxes if str(item).strip()
        ]
        for addr in auto_extras:
            output_fn(f"Including local ACP inbox: {addr}")
        raw_extras = _prompt_value(
            f"Remote machine inboxes (comma-separated, e.g. macmini@{eff_domain}, termux@{eff_domain} — optional)",
            "",
            yes=False,
            input_fn=input_fn,
        )
        remote_extras = [item.strip() for item in raw_extras.split(",") if item.strip()]
        eff_extras = list(dict.fromkeys([*auto_extras, *remote_extras]))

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
            "Install optional quartz-mail webmail at /mail (Y/n)",
            "y",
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
        secure_proxy=eff_secure_proxy,
        output_fn=output_fn,
    )
