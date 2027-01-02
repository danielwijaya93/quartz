"""Systemd, launchd, Docker, and shell-script renderers for `quartz channel setup`."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from quartz.channels._common import LAUNCHD_LABEL, SYSTEMD_UNIT_NAME, reject_newlines
from quartz.channels.cli import (
    DEFAULT_ACP_STATE_DB,
    render_mailbox_proxy_systemd_unit,
    render_systemd_unit,
)
from quartz.channels.setup_webmail import (
    _WEBMAIL_DEFAULT_BASE_PATH,
    _WEBMAIL_DEFAULT_PORT,
    _format_webmail_aliases,
    _render_webmail_install_lines,
    render_webmail_systemd_unit,
)
from quartz.channels.stalwart_provision import StalwartAccountSpec

_STALWART_BIN_DEFAULT = Path("/usr/local/bin/stalwart")
ACP_SYSTEMD_UNIT_NAME = "quartz-channel-agy.service"
ACP_LAUNCHD_LABEL = "com.quartz.channel.agy"
ACP_LAUNCHD_PLIST_NAME = f"{ACP_LAUNCHD_LABEL}.plist"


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
        '    runuser -u "${SUDO_USER}" --whitelist-environment=STALWART_RECOVERY_ADMIN,STALWART_ADMIN_CREDENTIALS_FILE -- "${QUARTZ_BIN}" "$@"',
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


def _secure_proxy_slug(inbox: str) -> str:
    local = inbox.rsplit("@", 1)[0].strip().lower() or "mailbox"
    return _sanitize_file_slug(local) or "mailbox"


def _secure_service_user(slug: str) -> str:
    if slug == "quartz":
        return "quartzsvc"
    if slug == "agy":
        return "agysvc"
    return f"quartz-{slug}"


def _secure_legacy_password_name(slug: str) -> str:
    if slug == "quartz":
        return "jmap.password"
    if slug == "agy":
        return "agy-jmap.password"
    return f"{slug}-jmap.password"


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
    secure_proxy: bool = False,
    secure_context: Mapping[str, Any] | None = None,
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
            "  # Stalwart upstream does not publish a static checksum for get.stalw.art/install.sh;",
            "  # pre-install ${STALWART_BIN} from an audited release tarball to skip this download.",
            '  echo "==> Downloading official Stalwart installer (https://get.stalw.art/install.sh)..."',
            '  INSTALLER="$(mktemp)"',
            "  curl --proto '=https' --tlsv1.2 -fsSL https://get.stalw.art/install.sh -o \"${INSTALLER}\"",
            '  if [[ ! -s "${INSTALLER}" ]]; then echo "ERROR: downloaded Stalwart installer is empty" >&2; rm -f "${INSTALLER}"; exit 1; fi',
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
            "install -d -o root -g root -m 0700 /etc/stalwart-admin",
            'export STALWART_ADMIN_CREDENTIALS_FILE="$(dirname "${SPEC_FILE}")/bootstrap-admin.json"',
            'if [[ ! -f "${CONFIG_PATH}" ]]; then',
            '  echo "==> Phase 1: Bootstrapping Stalwart config.json..."',
            "  start_recovery",
            '  run_quartz_provision channel provision-stalwart --phase bootstrap --spec "${SPEC_FILE}" --url "${RECOVERY_URL}"',
            "  stop_recovery",
            "fi",
            'if [[ -f "$(dirname "${SPEC_FILE}")/bootstrap-admin.json" ]]; then',
            '  install -o root -g root -m 0600 "$(dirname "${SPEC_FILE}")/bootstrap-admin.json" /etc/stalwart-admin/bootstrap-admin.json',
            '  shred -u "$(dirname "${SPEC_FILE}")/bootstrap-admin.json"',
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
            'echo "==> Raising local Stalwart MTA rate limits (post-start)..."',
            'ADMIN_CRED=""',
            "if [[ -f /etc/stalwart-admin/bootstrap-admin.json ]]; then",
            '  ADMIN_CRED="$(python3 -c \'import json; d=json.load(open("/etc/stalwart-admin/bootstrap-admin.json")); u, p = "username", "password"; print(d[u] + ":" + d[p])\')"',
            "elif [[ -f /etc/stalwart-admin/admin.txt ]]; then",
            '  ADMIN_CRED="$(python3 -c \'kv=dict(l.split(":",1) for l in open("/etc/stalwart-admin/admin.txt") if ":" in l); u, p = "username", "password"; print(kv[u].strip() + ":" + kv[p].strip())\')"',
            "fi",
            'if [[ -n "${ADMIN_CRED}" ]]; then',
            '  export STALWART_RECOVERY_ADMIN="${ADMIN_CRED}"',
            '  run_quartz_provision channel provision-stalwart --phase raise-rate-limits --url "http://127.0.0.1:8080"',
            "  unset STALWART_RECOVERY_ADMIN ADMIN_CRED",
            "else",
            '  echo "WARN: no /etc/stalwart-admin credentials found; skipping automatic raise-rate-limits." >&2',
            "fi",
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

    if secure_proxy:
        _ctx = secure_context or {}
        _human_user = str(_ctx.get("human_user") or "root")
        _human_home = Path(str(_ctx.get("human_home") or "/root"))
        _human_uid = int(_ctx.get("human_uid") or 0)
        _user_email = str(_ctx.get("user_email") or "")
        _agent_inboxes = [str(a) for a in (_ctx.get("agent_inboxes") or [])]
        _targets: dict[str, tuple[str, str]] = {}
        if webmail:
            _user_local = (
                _user_email.rsplit("@", 1)[0].strip().lower()
                if "@" in _user_email
                else (_user_email.strip().lower() or "user")
            )
            _targets[_user_local] = ("/etc/quartz-mail/webmail.password", "quartzmail")
        _proxy_units: list[str] = []
        _worker_units: list[str] = []
        _sockets: list[str] = []
        for _addr in _agent_inboxes:
            _slug = _secure_proxy_slug(_addr)
            _svc = _secure_service_user(_slug)
            _targets[_slug] = (f"/etc/quartz-channels/{_slug}.password", _svc)
            _proxy_units.append(f"quartz-proxy-{_slug}.service")
            _worker_units.append(ACP_SYSTEMD_UNIT_NAME if _slug == "agy" else SYSTEMD_UNIT_NAME)
            _sockets.append(f"/run/quartz-mail-{_slug}/{_slug}.sock")
        _sec: list[str] = [
            "",
            'echo "==> Installing secure mailbox proxies..."',
            f"HUMAN_USER={q(_human_user)}",
            f"HUMAN_HOME={q(str(_human_home))}",
            'SPEC_DIR="$(dirname "${SPEC_FILE}")"',
            "install -d -o root -g root -m 0755 /etc/quartz-channels /etc/quartz-mail",
        ]
        for _svc_name in sorted({v[1] for v in _targets.values()}):
            _sec.append(
                f'id {_svc_name} >/dev/null 2>&1 || useradd --system --home-dir "/var/lib/{_svc_name}" --no-create-home --shell /usr/sbin/nologin {_svc_name}'
            )
            _sec.append(f'install -d -o {_svc_name} -g {_svc_name} -m 0700 "/var/lib/{_svc_name}"')
        _sec += [
            "export SPEC_FILE",
            "python3 - <<'PYEOF'",
            "import json, os, pwd, sys",
            "spec = json.load(open(os.environ['SPEC_FILE']))",
            "accts = {a['name']: a['password'] for a in spec.get('accounts', [])}",
            f"targets = {_targets!r}",
            "for name, (dest, svc) in targets.items():",
            "    pw = accts.get(name)",
            "    if not pw:",
            "        print(f'FAIL missing password for {name} in spec', file=sys.stderr); sys.exit(1)",
            "    ent = pwd.getpwnam(svc)",
            "    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)",
            "    try:",
            "        os.fchmod(fd, 0o600); os.fchown(fd, ent.pw_uid, ent.pw_gid); os.write(fd, (pw + chr(10)).encode())",
            "    finally:",
            "        os.close(fd)",
            "    print(f'installed {name} -> {dest} ({svc})')",
            "PYEOF",
        ]
        if any(_secure_proxy_slug(a) == "quartz" for a in _agent_inboxes):
            _sec.append(
                "if id sudobroker >/dev/null 2>&1; then setfacl -m u:sudobroker:r--,m::r-- /etc/quartz-channels/quartz.password || true; fi"
            )
        for _addr in _agent_inboxes:
            _slug = _secure_proxy_slug(_addr)
            _svc = _secure_service_user(_slug)
            _sock = Path(f"/run/quartz-mail-{_slug}/{_slug}.sock")
            _etc = Path(f"/etc/quartz-channels/{_slug}.password")
            _domain = _addr.rsplit("@", 1)[-1].lower() if "@" in _addr else ""
            _proxy_text = render_mailbox_proxy_systemd_unit(
                socket_path=_sock,
                password_file=_etc,
                service_user=_svc,
                allowed_uids=[_human_uid],
                inbox=_addr,
                jmap_url=f"https://{clean_host}",
                executable=quartz_bin,
                slug=_slug,
            )
            _worker_text = render_systemd_unit(
                inbox=_addr,
                allowed_senders=[_user_email.lower()] if _user_email else [],
                cwd=_human_home,
                transport="mailbox-proxy",
                proxy_socket=_sock,
                executable=quartz_bin,
                acp_direct=_slug == "agy",
                state_db=_human_home / ".quartz" / "channels" / ("agy-state.db" if _slug == "agy" else "state.db"),
                internal_domains=[_domain] if _domain else [],
            )
            _wname = ACP_SYSTEMD_UNIT_NAME if _slug == "agy" else SYSTEMD_UNIT_NAME
            _sec += [
                f"cat > /etc/systemd/system/quartz-proxy-{_slug}.service <<'UNIT'",
                _proxy_text.rstrip(),
                "UNIT",
                'mkdir -p "$HUMAN_HOME/.config/systemd/user"',
                f"cat > \"$HUMAN_HOME/.config/systemd/user/{_wname}\" <<'UNIT'",
                _worker_text.rstrip(),
                "UNIT",
                f'chown "$HUMAN_USER:$HUMAN_USER" "$HUMAN_HOME/.config/systemd/user/{_wname}"',
            ]
        if webmail:
            _wm_aliases = str(_ctx.get("webmail_aliases") or "") or _format_webmail_aliases(_agent_inboxes, _user_email)
            _wm_unit = render_webmail_systemd_unit(
                webmail_bin=webmail_bin,
                port=webmail_port,
                base_path=_WEBMAIL_DEFAULT_BASE_PATH,
                username=_user_email,
                password_file=Path("/etc/quartz-mail/webmail.password"),
                allowed_tailnet_users=[str(u) for u in (_ctx.get("webmail_allowed_tailnet_users") or [])] or None,
                aliases=_wm_aliases or None,
            )
            _wm_unit = _wm_unit.replace("WantedBy=default.target", "WantedBy=multi-user.target")
            _wm_unit = _wm_unit.replace("Type=simple\n", "Type=simple\nUser=quartzmail\nGroup=quartzmail\n", 1)
            _sec += [
                "if [ ! -e /etc/systemd/system/quartz-mail.service ]; then",
                "cat > /etc/systemd/system/quartz-mail.service <<'UNIT'",
                _wm_unit.rstrip(),
                "UNIT",
                "fi",
            ]
        _mem_idx = next(
            i for i, line_text in enumerate(lines) if 'echo "==> Configuring Stalwart memory drop-in' in line_text
        )
        _shred_idx = _mem_idx - 2
        assert 'shred -u "${SPEC_FILE}"' in lines[_shred_idx]
        lines[_shred_idx:_shred_idx] = _sec
        _start: list[str] = [
            "",
            'echo "==> Starting secure mailbox proxies and workers..."',
            "systemctl daemon-reload",
            'tailscale serve --bg --set-path=/admin http://127.0.0.1:8080/admin 2>/dev/null || echo "WARN could not install /admin route; add it manually"',
            "systemctl enable "
            + " ".join(_proxy_units)
            + (" quartz-mail.service" if webmail else "")
            + " >/dev/null 2>&1 || true",
            "systemctl restart " + " ".join(_proxy_units) + (" quartz-mail.service" if webmail else ""),
        ]
        for _sock2 in _sockets:
            _start.append(f"for _i in $(seq 1 30); do [ -S {_sock2} ] && break; sleep 1; done")
            _start.append(f'test -S {_sock2} || {{ echo "FAIL proxy socket missing: {_sock2}" >&2; exit 1; }}')
        _start += [
            "# Keep systemd --user worker services alive after logout/reboot on headless VPS hosts.",
            'loginctl enable-linger "$HUMAN_USER" >/dev/null 2>&1 || true',
            'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$(id -u "$HUMAN_USER")" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u "$HUMAN_USER")/bus" /usr/bin/systemctl --user daemon-reload',
            'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$(id -u "$HUMAN_USER")" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u "$HUMAN_USER")/bus" /usr/bin/systemctl --user enable --now '
            + " ".join(_worker_units),
            "install -d -o root -g root -m 0700 /etc/stalwart-admin",
            'cp -a "$SPEC_DIR/stalwart-credentials.txt" /etc/stalwart-admin/stalwart-credentials.txt 2>/dev/null || true',
            'for f in jmap.password webmail.password stalwart-credentials.txt bootstrap-admin.json; do [ -e "$SPEC_DIR/$f" ] && shred -u "$SPEC_DIR/$f" || true; done',
            'echo "Secure mailbox proxies started; staging credential files shredded."',
            "",
        ]
        lines.extend(_start)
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
    proxy_socket: Path | None = None,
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

    transport_name = transport.strip().lower()
    if transport_name not in ("jmap", "mailbox-proxy"):
        raise ValueError(f"Unsupported transport: {transport!r}")
    if transport_name == "mailbox-proxy":
        if proxy_socket is None:
            raise ValueError("proxy_socket is required when transport='mailbox-proxy'")
        reject_newlines("proxy_socket", str(proxy_socket))
        args = [
            executable,
            "channel",
            "email",
            "--transport",
            "mailbox-proxy",
            "--proxy-socket",
            str(proxy_socket),
            "--inbox",
            inbox,
            "--cwd",
            str(work_dir),
        ]
    else:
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


def render_mailbox_proxy_launchd_plist(
    *,
    socket_path: Path,
    password_file: Path,
    service_user: str,
    allowed_uids: Sequence[int],
    inbox: str,
    jmap_url: str,
    jmap_username: str | None = None,
    executable: str = "quartz",
    slug: str = "mailbox",
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    env_path: str | None = None,
    home: Path | None = None,
) -> str:
    """Render a macOS LaunchDaemon plist for a mailbox proxy running as ``service_user``."""
    eff_label = f"com.quartz.mailbox.proxy.{slug}"
    out_log = stdout_path or Path(f"/Library/Quartz/logs/{slug}.out.log")
    err_log = stderr_path or Path(f"/Library/Quartz/logs/{slug}.err.log")
    effective_path = env_path or _default_launchd_path(executable, home or Path.home())
    for field_name, val in (
        ("socket_path", str(socket_path)),
        ("password_file", str(password_file)),
        ("service_user", service_user),
        ("inbox", inbox),
        ("jmap_url", jmap_url),
        ("executable", executable),
        ("slug", slug),
        ("label", eff_label),
        ("env_path", effective_path),
    ):
        reject_newlines(field_name, val)
    uids = [int(u) for u in allowed_uids]
    if not uids or any(u < 0 for u in uids):
        raise ValueError("allowed_uids must contain at least one non-negative UID")
    if not jmap_url.strip():
        raise ValueError("jmap_url is required for a mailbox proxy plist")
    args = [
        executable,
        "channel",
        "mailbox-proxy",
        "--socket",
        str(socket_path),
        "--inbox",
        inbox,
        "--jmap-url",
        jmap_url,
        "--password-file",
        str(password_file),
    ]
    username = (jmap_username or "").strip()
    if username and username != inbox:
        args.extend(["--jmap-username", username])
    for uid in uids:
        args.extend(["--allowed-uid", str(uid)])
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
            "  <key>UserName</key>",
            f"  <string>{xml_escape(service_user)}</string>",
            "  <key>EnvironmentVariables</key>",
            "  <dict>",
            "    <key>PATH</key>",
            f"    <string>{xml_escape(effective_path)}</string>",
            "  </dict>",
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


def generate_secure_proxy_apply_script(
    *,
    human_user: str,
    human_home: Path,
    human_uid: int,
    user_email: str,
    agents: Sequence[Mapping[str, Any]],
    jmap_url: str,
    quartz_bin: str,
    webmail: bool = False,
    webmail_port: int = _WEBMAIL_DEFAULT_PORT,
    webmail_allowed_tailnet_users: Sequence[str] | None = None,
) -> str:
    """Render the root apply script for the secure mailbox-proxy layout (Linux/systemd).

    The generated script contains no secrets: credential files are installed
    from their existing legacy locations (or kept in place under ``/etc`` when
    already migrated) by the privileged step itself.
    """
    if not agents:
        raise ValueError("generate_secure_proxy_apply_script requires at least one agent inbox")
    human_home = Path(human_home)
    channels_dir = human_home / ".quartz" / "channels"
    lines: list[str] = [
        "#!/usr/bin/env bash",
        "# Generated by `quartz channel setup --secure-proxy`. Contains no secrets.",
        "# Run with sudo: creates service accounts, installs credentials under /etc,",
        "# installs mailbox-proxy system services plus worker user services, and",
        "# shreds the legacy home credential copies. Idempotent; safe to re-run.",
        "set -euo pipefail",
        f"HUMAN_USER={shlex.quote(human_user)}",
        f"HUMAN_HOME={shlex.quote(str(human_home))}",
        f"HUMAN_UID={int(human_uid)}",
        'TS="$(date +%Y%m%d-%H%M%S)"',
        'BACKUP="/etc/quartz-migration/secure-proxy-$TS"',
        'mkdir -p "$BACKUP"',
        "for u in /etc/systemd/system/quartz-channel-email.service /etc/systemd/system/quartz-channel-agy.service /etc/systemd/system/quartz-mail.service; do",
        '  [ -e "$u" ] && cp -a "$u" "$BACKUP/" 2>/dev/null || true',
        "done",
        'for u in "$HUMAN_HOME/.config/systemd/user/quartz-channel-email.service" "$HUMAN_HOME/.config/systemd/user/quartz-channel-agy.service"; do',
        '  [ -e "$u" ] && cp -a "$u" "$BACKUP/" 2>/dev/null || true',
        "done",
        'echo "backup: $BACKUP"',
        "",
        "ensure_user() {",
        '  local name="$1"',
        '  id "$name" >/dev/null 2>&1 || useradd --system --home-dir "/var/lib/$name" --no-create-home --shell /usr/sbin/nologin "$name"',
        '  install -d -o "$name" -g "$name" -m 0700 "/var/lib/$name"',
        "}",
        "cred_install() {",
        '  local legacy="$1" etc_path="$2" svc="$3"',
        '  if [ -e "$etc_path" ]; then',
        '    chown "$svc:$svc" "$etc_path"; chmod 0600 "$etc_path"',
        '  elif [ -e "$legacy" ]; then',
        '    install -o "$svc" -g "$svc" -m 0600 "$legacy" "$etc_path"',
        "  else",
        '    echo "FAIL: no credential at $etc_path or legacy $legacy" >&2; exit 1',
        "  fi",
        "}",
        "install -d -o root -g root -m 0755 /etc/quartz-channels /etc/quartz-mail",
    ]

    proxy_units: list[str] = []
    worker_units: list[str] = []
    sockets: list[str] = []
    legacy_files: list[str] = []
    for agent in agents:
        inbox_addr = str(agent.get("inbox") or "").strip()
        if not inbox_addr:
            raise ValueError("secure-proxy agent entry missing inbox")
        slug = _secure_proxy_slug(inbox_addr)
        svc = _secure_service_user(slug)
        acp_direct = bool(agent.get("acp_direct"))
        etc_cred = Path(f"/etc/quartz-channels/{slug}.password")
        legacy = channels_dir / _secure_legacy_password_name(slug)
        legacy_files.append(str(legacy))
        sock = Path(f"/run/quartz-mail-{slug}/{slug}.sock")
        sockets.append(str(sock))
        proxy_unit_name = f"quartz-proxy-{slug}.service"
        worker_unit_name = ACP_SYSTEMD_UNIT_NAME if acp_direct else SYSTEMD_UNIT_NAME
        proxy_units.append(proxy_unit_name)
        worker_units.append(worker_unit_name)
        domain = inbox_addr.rsplit("@", 1)[-1].lower() if "@" in inbox_addr else ""
        lines += [
            "",
            f"# --- agent mailbox {inbox_addr} (service user {svc}) ---",
            f"ensure_user {shlex.quote(svc)}",
            f"cred_install {shlex.quote(str(legacy))} {shlex.quote(str(etc_cred))} {shlex.quote(svc)}",
        ]
        if slug == "quartz":
            lines += [
                f"if id sudobroker >/dev/null 2>&1; then setfacl -m u:sudobroker:r--,m::r-- {shlex.quote(str(etc_cred))} || true; fi",
            ]
        proxy_unit = render_mailbox_proxy_systemd_unit(
            socket_path=sock,
            password_file=etc_cred,
            service_user=svc,
            allowed_uids=[int(human_uid)],
            inbox=inbox_addr,
            jmap_url=jmap_url,
            executable=quartz_bin,
            slug=slug,
        )
        worker_unit = render_systemd_unit(
            inbox=inbox_addr,
            allowed_senders=[user_email.lower()],
            cwd=human_home,
            jmap_url=jmap_url,
            password_file=etc_cred,
            proxy_socket=sock,
            transport="mailbox-proxy",
            executable=quartz_bin,
            acp_direct=acp_direct,
            state_db=channels_dir / ("agy-state.db" if acp_direct else "state.db"),
            internal_domains=[domain] if domain else [],
        )
        lines += [
            f"cat > /etc/systemd/system/{proxy_unit_name} <<'UNIT'",
            proxy_unit.rstrip(),
            "UNIT",
            'mkdir -p "$HUMAN_HOME/.config/systemd/user"',
            f"cat > \"$HUMAN_HOME/.config/systemd/user/{worker_unit_name}\" <<'UNIT'",
            worker_unit.rstrip(),
            "UNIT",
            f'chown "$HUMAN_USER:$HUMAN_USER" "$HUMAN_HOME/.config/systemd/user/{worker_unit_name}"',
        ]
        if acp_direct:
            from quartz.channels.setup_acp_skill import render_acp_skill_markdown

            skill_md = render_acp_skill_markdown(
                inbox=inbox_addr,
                recipient=user_email.lower(),
                state_db=channels_dir / "agy-state.db",
                transport="mailbox-proxy",
                proxy_socket=sock,
                unit_name=worker_unit_name,
                send_bin="quartz-go" if str(quartz_bin).endswith("quartz-go") else "quartz",
                include_sudo=False,
            )
            lines += [
                'mkdir -p "$HUMAN_HOME/.agents/skills/quartz-acp"',
                "cat > \"$HUMAN_HOME/.agents/skills/quartz-acp/SKILL.md\" <<'SKILL'",
                skill_md.rstrip(),
                "SKILL",
                'chown -R "$HUMAN_USER:$HUMAN_USER" "$HUMAN_HOME/.agents/skills/quartz-acp"',
            ]

    if webmail:
        wm_etc = Path("/etc/quartz-mail/webmail.password")
        wm_legacy = channels_dir / "webmail.password"
        legacy_files.append(str(wm_legacy))
        wm_aliases = _format_webmail_aliases([str(a.get("inbox") or "") for a in agents], user_email)
        wm_unit = render_webmail_systemd_unit(
            webmail_bin=Path("/usr/local/bin/quartz-mail"),
            port=int(webmail_port),
            base_path=_WEBMAIL_DEFAULT_BASE_PATH,
            username=user_email,
            password_file=wm_etc,
            allowed_tailnet_users=list(webmail_allowed_tailnet_users or []) or None,
            aliases=wm_aliases or None,
        )
        wm_unit = wm_unit.replace("WantedBy=default.target", "WantedBy=multi-user.target")
        wm_unit = wm_unit.replace("Type=simple\n", "Type=simple\nUser=quartzmail\nGroup=quartzmail\n", 1)
        lines += [
            "",
            "# --- quartz-mail webmail (human mailbox, dedicated service user) ---",
            "ensure_user quartzmail",
            f"cred_install {shlex.quote(str(wm_legacy))} {shlex.quote(str(wm_etc))} quartzmail",
            "if [ ! -e /etc/systemd/system/quartz-mail.service ]; then",
            "cat > /etc/systemd/system/quartz-mail.service <<'UNIT'",
            wm_unit.rstrip(),
            "UNIT",
            "fi",
        ]

    lines += [
        "",
        "echo '==> Stopping old gateway/worker units...'",
        "systemctl disable --now quartz-channel-email.service quartz-channel-agy.service 2>/dev/null || true",
        'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$HUMAN_UID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$HUMAN_UID/bus" /usr/bin/systemctl --user disable --now quartz-channel-email.service quartz-channel-agy.service 2>/dev/null || true',
        "systemctl daemon-reload",
        'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$HUMAN_UID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$HUMAN_UID/bus" /usr/bin/systemctl --user daemon-reload 2>/dev/null || true',
        "echo '==> Starting mailbox proxies...'",
    ]
    for unit in proxy_units:
        lines.append(f"systemctl enable {unit} >/dev/null 2>&1 || true")
        lines.append(f"systemctl restart {unit}")
    if webmail:
        lines.append("systemctl enable quartz-mail.service >/dev/null 2>&1 || true")
        lines.append("systemctl restart quartz-mail.service")
    for sock in sockets:
        lines += [
            f"for _ in $(seq 1 30); do [ -S {shlex.quote(sock)} ] && break; sleep 1; done",
            f'test -S {shlex.quote(sock)} || {{ echo "FAIL: proxy socket missing: {sock}" >&2; exit 1; }}',
        ]
    lines += [
        "echo '==> Starting worker services...'",
        "# Keep systemd --user worker services alive after logout/reboot on headless VPS hosts.",
        'loginctl enable-linger "$HUMAN_USER" >/dev/null 2>&1 || true',
        'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$HUMAN_UID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$HUMAN_UID/bus" /usr/bin/systemctl --user daemon-reload',
        'runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$HUMAN_UID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$HUMAN_UID/bus" /usr/bin/systemctl --user enable --now '
        + " ".join(worker_units),
        "echo '==> Shredding legacy home credential copies...'",
    ]
    for legacy in dict.fromkeys(legacy_files):
        lines.append(f"[ -e {shlex.quote(legacy)} ] && shred -u {shlex.quote(legacy)} || true")
    lines += [
        "sleep 3",
        "for u in "
        + " ".join(proxy_units)
        + (" quartz-mail.service" if webmail else "")
        + '; do echo "$u: $(systemctl is-active $u)"; done',
        "for u in "
        + " ".join(worker_units)
        + '; do echo "$u (worker): $(runuser -u "$HUMAN_USER" -- /usr/bin/env XDG_RUNTIME_DIR="/run/user/$HUMAN_UID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$HUMAN_UID/bus" /usr/bin/systemctl --user is-active $u)"; done',
        'echo "PASS secure-proxy applied. Rollback backup: $BACKUP"',
        'echo "Next: quartz channel doctor"',
        "",
    ]
    return "\n".join(lines)
