"""Automated setup, passkey enrollment, diagnostics, and uninstall for ``quartz sudo``.

Mirrors ``quartz channel setup`` / ``quartz channel doctor`` so users only need
``sudo quartz sudo setup`` and never have to follow a manual installation guide.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from quartz.sudo.protocol import (
    AUDIT_LOG,
    CONFIG_DIR,
    CONFIG_FILE,
    CREDENTIALS_FILE,
    CTRL_SOCK,
    DEFAULT_PORT,
    LOG_DIR,
    NOTIFY_FILE,
    REQ_SOCK,
    RUNTIME_DIR,
    WEB_RUN_DIR,
    WEB_SOCK,
    ipc_call,
)
from quartz.sudo.webauthn import load_credentials

SYSTEMD_DIR = Path("/etc/systemd/system")
BROKER_UNIT = SYSTEMD_DIR / "quartz-sudo-broker.service"
WEB_UNIT = SYSTEMD_DIR / "quartz-sudo-web.service"
SUDO_REQ_BIN = Path("/usr/local/bin/sudo-req")
WEB_USER = "sudobroker"

_RUNTIME_MODULES = ("protocol.py", "webauthn.py", "broker.py", "web.py", "notifier.py")


def _require_root(action: str) -> None:
    if os.geteuid() != 0:
        sys.stderr.write(f"Error: `quartz sudo {action}` must be run as root (e.g. `sudo quartz sudo {action}`).\n")
        sys.exit(1)


def _detect_tailscale_dns() -> str:
    proc = subprocess.run(
        ["tailscale", "status", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    dns = str(data.get("Self", {}).get("DNSName", "")).rstrip(".")
    if not dns:
        raise RuntimeError("Could not detect Tailscale MagicDNS name. Ensure Tailscale is connected and MagicDNS/HTTPS are enabled.")
    return dns


def _detect_target_user(explicit_user: str | None) -> tuple[str, int, str]:
    username = explicit_user or os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    pw = pwd.getpwnam(username)
    gr = grp.getgrgid(pw.pw_gid)
    return pw.pw_name, pw.pw_uid, gr.gr_name


def _detect_existing_email_channel(target_home: Path) -> dict[str, Any] | None:
    """Auto-detect existing ``quartz-channel-email.service`` JMAP settings if present."""
    unit = target_home / ".config/systemd/user/quartz-channel-email.service"
    if not unit.exists():
        return None
    text = unit.read_text(encoding="utf-8", errors="ignore")
    m_inbox = re.search(r"--inbox\s+(\S+)", text)
    m_allow = re.search(r"--allow\s+(\S+)", text)
    m_pass = re.search(r"--password-file\s+(\S+)", text)
    m_url = re.search(r"--jmap-url\s+(\S+)", text)
    if not (m_inbox and m_allow and m_pass):
        return None
    # Prefer loopback Stalwart if local stalwart is active; otherwise use configured URL.
    jmap_url = "http://127.0.0.1:8080"
    if m_url and "127.0.0.1" not in m_url.group(1):
        res = subprocess.run(["systemctl", "is-active", "stalwart.service"], capture_output=True, text=True)
        if res.returncode != 0:
            jmap_url = m_url.group(1)
    pass_path = Path(m_pass.group(1))
    if not pass_path.exists():
        return None
    return {
        "type": "jmap",
        "jmap_url": jmap_url,
        "from_addr": m_inbox.group(1),
        "to_addr": m_allow.group(1),
        "password": pass_path.read_text(encoding="utf-8").strip(),
    }


def _install_runtime_files() -> None:
    src_dir = Path(__file__).resolve().parent
    pkg_root = RUNTIME_DIR / "quartz" / "sudo"
    pkg_root.mkdir(parents=True, exist_ok=True)

    # Create minimal __init__.py files so `PYTHONPATH=/usr/local/lib/quartz-sudo python3 -m quartz.sudo.broker` works.
    for init_file in (RUNTIME_DIR / "quartz" / "__init__.py", pkg_root / "__init__.py"):
        init_file.write_text('"""Quartz sudo immutable runtime."""\n', encoding="utf-8")
        os.chown(init_file, 0, 0)
        os.chmod(init_file, 0o644)

    for fname in _RUNTIME_MODULES:
        dst = pkg_root / fname
        shutil.copyfile(src_dir / fname, dst)
        os.chown(dst, 0, 0)
        os.chmod(dst, 0o644)

    for d in (RUNTIME_DIR, RUNTIME_DIR / "quartz", pkg_root):
        os.chown(d, 0, 0)
        os.chmod(d, 0o755)


def _ensure_web_user() -> tuple[int, int]:
    try:
        pw = pwd.getpwnam(WEB_USER)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        subprocess.run(
            ["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", WEB_USER],
            check=True,
        )
        pw = pwd.getpwnam(WEB_USER)
        return pw.pw_uid, pw.pw_gid


def _install_sudo_req_wrapper() -> None:
    """Install a standalone root-owned ``/usr/local/bin/sudo-req`` CLI wrapper."""
    script = f"""#!/usr/bin/python3
import argparse
import sys
sys.path.insert(0, "{RUNTIME_DIR}")
from quartz.sudo.protocol import REQ_SOCK, ipc_call

def main() -> None:
    parser = argparse.ArgumentParser(prog="sudo-req", description="Request biometric-approved root command execution")
    parser.add_argument("--reason", required=True, help="Human-readable reason for the command")
    parser.add_argument("--async", dest="async_mode", action="store_true", help="Return immediately with request_id")
    parser.add_argument("--status", help="Check status of an async request_id")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Absolute binary path and arguments (after --)")
    args = parser.parse_args()

    if args.status:
        res = ipc_call(REQ_SOCK, {{"action": "status", "request_id": args.status}}, timeout=15.0)
        print(res)
        sys.exit(0 if res.get("ok") else 1)

    argv = list(args.cmd)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        parser.error("Command is required (e.g. sudo-req --reason '...' -- /usr/bin/id)")

    res = ipc_call(
        REQ_SOCK,
        {{"action": "request", "reason": args.reason, "argv": argv, "wait": not args.async_mode}},
        timeout=420.0 if not args.async_mode else 15.0,
    )
    if args.async_mode:
        if not res.get("ok"):
            sys.stderr.write(f"sudo-req error: {{res.get('error')}}\\n")
            sys.exit(1)
        print(f"pending {{res['request_id']}} {{res.get('url', '')}}")
        sys.exit(0)

    if res.get("stdout"):
        sys.stdout.write(res["stdout"])
    if res.get("stderr"):
        sys.stderr.write(res["stderr"])
    if not res.get("ok"):
        if res.get("error"):
            sys.stderr.write(f"sudo-req error: {{res['error']}}\\n")
        sys.exit(int(res.get("exit_code") or 1))
    sys.exit(int(res.get("exit_code", 0)))

if __name__ == "__main__":
    main()
"""
    SUDO_REQ_BIN.write_text(script, encoding="utf-8")
    os.chown(SUDO_REQ_BIN, 0, 0)
    os.chmod(SUDO_REQ_BIN, 0o755)


def _write_systemd_units() -> None:
    broker_service = f"""[Unit]
Description=Quartz Privileged Sudo Broker (Root, Offline)
After=local-fs.target

[Service]
Type=simple
User=root
Group=root
Environment=PYTHONPATH={RUNTIME_DIR}
ExecStart=/usr/bin/python3 -m quartz.sudo.broker --config {CONFIG_FILE}
RuntimeDirectory=quartz-sudo
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
PrivateNetwork=yes
PrivateTmp=yes
ProtectHome=read-only
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
    web_service = f"""[Unit]
Description=Quartz Sudo WebAuthn Approval UI & Wake-up Notifier
After=quartz-sudo-broker.service network-online.target
Requires=quartz-sudo-broker.service

[Service]
Type=simple
User={WEB_USER}
Group={WEB_USER}
Environment=PYTHONPATH={RUNTIME_DIR}
ExecStart=/usr/bin/python3 -m quartz.sudo.web --config {CONFIG_FILE} --notify-config {NOTIFY_FILE}
RuntimeDirectory={WEB_RUN_DIR.name}
RuntimeDirectoryMode=0700
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
    BROKER_UNIT.write_text(broker_service, encoding="utf-8")
    WEB_UNIT.write_text(web_service, encoding="utf-8")
    os.chmod(BROKER_UNIT, 0o644)
    os.chmod(WEB_UNIT, 0o644)


def _print_qr_or_url(url: str) -> None:
    print(f"\n  Open on your phone (Tailscale connected):\n  {url}\n")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", url], check=False)


def run_enroll(*, label: str = "Phone Passkey", ttl_s: int = 180) -> int:
    _require_root("enroll")
    res = ipc_call(CTRL_SOCK, {"action": "begin_enroll", "label": label, "ttl_s": ttl_s}, timeout=10.0)
    if not res.get("ok"):
        sys.stderr.write(f"Error starting enrollment: {res.get('error')}\n")
        return 1
    url = str(res["url"])
    token = str(res["token"])
    print(f"Passkey enrollment active for {ttl_s}s (single-use):")
    _print_qr_or_url(url)
    print("Waiting for phone biometric registration...")
    done = ipc_call(CTRL_SOCK, {"action": "wait_enroll", "token": token, "timeout_s": ttl_s + 5}, timeout=ttl_s + 15)
    if done.get("ok"):
        print(f"Passkey enrolled! credential_id={done.get('credential_id')} alg={done.get('alg')}")
        return 0
    sys.stderr.write(f"Enrollment did not complete: {done.get('error')}\n")
    return 1


def run_setup(
    *,
    port: int = DEFAULT_PORT,
    user: str | None = None,
    notify_type: str | None = None,
    to_addr: str | None = None,
    from_addr: str | None = None,
    jmap_url: str | None = None,
    webhook_url: str | None = None,
    skip_enroll: bool = False,
) -> int:
    _require_root("setup")

    print("1/6 Detecting Tailscale hostname and caller user...")
    rp_id = _detect_tailscale_dns()
    origin = f"https://{rp_id}:{port}"
    username, uid, groupname = _detect_target_user(user)
    target_home = Path(pwd.getpwnam(username).pw_dir)
    print(f"    Origin: {origin}")
    print(f"    Allowed user: {username} (uid={uid}, group={groupname})")

    print("2/6 Installing immutable root-owned runtime to /usr/local/lib/quartz-sudo/...")
    _install_runtime_files()
    _install_sudo_req_wrapper()
    _web_uid, web_gid = _ensure_web_user()

    print("3/6 Writing /etc/quartz-sudo/config.json and notify.json...")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(CONFIG_DIR, 0, web_gid)
    os.chmod(CONFIG_DIR, 0o750)
    os.chown(LOG_DIR, 0, 0)
    os.chmod(LOG_DIR, 0o700)

    broker_cfg = {
        "rp_id": rp_id,
        "port": port,
        "origin": origin,
        "allowed_uids": [uid],
        "req_group": groupname,
        "web_group": WEB_USER,
        "req_sock": str(REQ_SOCK),
        "ctrl_sock": str(CTRL_SOCK),
        "web_sock": str(WEB_SOCK),
        "credentials_file": str(CREDENTIALS_FILE),
        "audit_log": str(AUDIT_LOG),
    }
    CONFIG_FILE.write_text(json.dumps(broker_cfg, indent=2) + "\n", encoding="utf-8")
    os.chown(CONFIG_FILE, 0, web_gid)
    os.chmod(CONFIG_FILE, 0o640)

    notify_cfg: dict[str, Any] | None = None
    if notify_type == "webhook" and webhook_url:
        notify_cfg = {"type": "webhook", "webhook_url": webhook_url}
    elif notify_type == "none":
        notify_cfg = {"type": "none"}
    else:
        detected = _detect_existing_email_channel(target_home)
        if detected:
            if to_addr:
                detected["to_addr"] = to_addr
            if from_addr:
                detected["from_addr"] = from_addr
            if jmap_url:
                detected["jmap_url"] = jmap_url
            notify_cfg = detected
            print(f"    Auto-detected email notifier: {detected['from_addr']} -> {detected['to_addr']} via {detected['jmap_url']}")
        elif not NOTIFY_FILE.exists():
            notify_cfg = {"type": "none"}
            print("    No existing email channel detected; notifier set to 'none' (edit /etc/quartz-sudo/notify.json).")

    if notify_cfg is not None:
        NOTIFY_FILE.write_text(json.dumps(notify_cfg, indent=2) + "\n", encoding="utf-8")
        os.chown(NOTIFY_FILE, 0, web_gid)
        os.chmod(NOTIFY_FILE, 0o640)

    print("4/6 Installing and starting systemd units...")
    _write_systemd_units()
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "quartz-sudo-broker.service"], check=True)
    subprocess.run(["systemctl", "restart", "quartz-sudo-broker.service"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "quartz-sudo-web.service"], check=True)
    subprocess.run(["systemctl", "restart", "quartz-sudo-web.service"], check=True)

    print(f"5/6 Exposing {WEB_SOCK} on {origin} via tailscale serve...")
    subprocess.run(
        ["tailscale", "serve", "--bg", f"--https={port}", f"unix:{WEB_SOCK}"],
        check=True,
    )

    if skip_enroll:
        print("6/6 Skipping passkey enrollment (--skip-enroll). Run `sudo quartz sudo enroll` when ready.")
        return 0

    existing_creds = load_credentials(CREDENTIALS_FILE) if CREDENTIALS_FILE.exists() else []
    if existing_creds:
        print(f"6/6 {len(existing_creds)} passkey(s) already enrolled. Setup complete!")
        return 0

    print("6/6 Enrolling phone passkey (biometrics)...")
    return run_enroll()


def run_doctor() -> int:
    ok_all = True

    def _check(name: str, passed: bool, detail: str) -> None:
        nonlocal ok_all
        mark = "OK" if passed else "FAIL"
        print(f"  [{mark}] {name}: {detail}")
        if not passed:
            ok_all = False

    print("Quartz Sudo Broker Doctor:")
    _check("runtime", (RUNTIME_DIR / "quartz/sudo/broker.py").exists(), str(RUNTIME_DIR))
    _check("sudo-req", SUDO_REQ_BIN.exists(), str(SUDO_REQ_BIN))

    for unit in ("quartz-sudo-broker.service", "quartz-sudo-web.service"):
        res = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
        _check(unit, res.returncode == 0, res.stdout.strip() or res.stderr.strip())

    try:
        pong = ipc_call(REQ_SOCK, {"action": "ping"}, timeout=5.0)
        _check("req.sock", bool(pong.get("ok")), str(REQ_SOCK))
    except Exception as exc:
        _check("req.sock", False, str(exc))

    if os.geteuid() == 0:
        try:
            creds = load_credentials(CREDENTIALS_FILE)
            _check("passkeys", len(creds) > 0, f"{len(creds)} enrolled in {CREDENTIALS_FILE}")
        except Exception as exc:
            _check("passkeys", False, str(exc))
    else:
        print("  [INFO] passkeys: run with `sudo quartz sudo doctor` to inspect root-only credentials.json")

    ts = subprocess.run(["tailscale", "serve", "status"], capture_output=True, text=True)
    has_serve = str(WEB_SOCK) in ts.stdout
    _check("tailscale serve", has_serve, f"unix:{WEB_SOCK} configured" if has_serve else "not found in tailscale serve status")

    return 0 if ok_all else 1


def run_uninstall(*, purge: bool = False) -> int:
    _require_root("uninstall")
    subprocess.run(["systemctl", "disable", "--now", "quartz-sudo-web.service"], check=False)
    subprocess.run(["systemctl", "disable", "--now", "quartz-sudo-broker.service"], check=False)
    for path in (WEB_UNIT, BROKER_UNIT, SUDO_REQ_BIN):
        if path.exists():
            path.unlink()
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    if RUNTIME_DIR.exists():
        shutil.rmtree(RUNTIME_DIR)
    if purge:
        for d in (CONFIG_DIR, LOG_DIR):
            if d.exists():
                shutil.rmtree(d)
    print("Quartz Sudo Broker uninstalled. (If desired, remove the Tailscale serve rule with `tailscale serve status`.)")
    return 0
