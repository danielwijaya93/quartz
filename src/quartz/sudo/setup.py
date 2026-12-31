"""Automated setup, passkey enrollment, diagnostics, and uninstall for ``quartz sudo``.

Supports both Linux (``systemd``) and macOS (``launchd`` LaunchDaemons) so users
only need ``sudo "$(which quartz)" sudo setup`` on any machine in their tailnet.
"""

from __future__ import annotations

import grp
import json
import os
import plistlib
import pwd
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from quartz._platform import find_tailscale_bin, write_private_file
from quartz.sudo.protocol import (
    AUDIT_LOG,
    CONFIG_DIR,
    CONFIG_FILE,
    CREDENTIALS_FILE,
    CTRL_SOCK,
    DEFAULT_EXEC_CWD,
    DEFAULT_PORT,
    IS_MACOS,
    LOG_DIR,
    NOTIFY_FILE,
    REQ_SOCK,
    RUN_DIR,
    RUNTIME_DIR,
    WEB_RUN_DIR,
    WEB_SOCK,
    ipc_call,
)


def load_credentials(path: Path) -> list[dict[str, Any]]:
    """Load enrolled WebAuthn credentials from ``credentials.json``."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("credentials", [])
        return [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []
    return [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []


def _quartz_go_bin() -> str:
    return shutil.which("quartz-go") or "/usr/local/bin/quartz-go"


SYSTEMD_DIR = Path("/etc/systemd/system")
BROKER_UNIT = SYSTEMD_DIR / "quartz-sudo-broker.service"
WEB_UNIT = SYSTEMD_DIR / "quartz-sudo-web.service"

LAUNCHD_DAEMONS_DIR = Path("/Library/LaunchDaemons")
BROKER_LAUNCHD_LABEL = "com.quartz.sudo.broker"
WEB_LAUNCHD_LABEL = "com.quartz.sudo.web"
BROKER_PLIST = LAUNCHD_DAEMONS_DIR / f"{BROKER_LAUNCHD_LABEL}.plist"
WEB_PLIST = LAUNCHD_DAEMONS_DIR / f"{WEB_LAUNCHD_LABEL}.plist"

SUDO_REQ_BIN = Path("/usr/local/bin/sudo-req")
LINUX_WEB_USER = "sudobroker"
MACOS_WEB_USER = "_www"

_RUNTIME_MODULES = ("protocol.py",)


def _require_root(action: str) -> None:
    if os.geteuid() != 0:
        sys.stderr.write(
            f"Error: `quartz sudo {action}` must be run as root "
            f'(e.g. `quartz sudo {action}` in a terminal, or `sudo "$(which quartz)" sudo {action}`).\n'
        )
        sys.exit(1)


def _tailscale_bin() -> str:
    return find_tailscale_bin() or "tailscale"


def _detect_tailscale_dns() -> str:
    proc = subprocess.run(
        [_tailscale_bin(), "status", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    dns = str(data.get("Self", {}).get("DNSName", "")).rstrip(".")
    if not dns:
        raise RuntimeError(
            "Could not detect Tailscale MagicDNS name. Ensure Tailscale is connected and MagicDNS/HTTPS are enabled."
        )
    return dns


def _detect_target_user(explicit_user: str | None) -> tuple[str, int, str]:
    username = explicit_user or os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    pw = pwd.getpwnam(username)
    gr = grp.getgrgid(pw.pw_gid)
    return pw.pw_name, pw.pw_uid, gr.gr_name


def _parse_channel_cli_args(args: list[str]) -> dict[str, str]:
    """Extract ``--inbox``, ``--allow``, ``--password-file``, and ``--jmap-url`` from argv."""
    found: dict[str, str] = {}
    i = 0
    while i < len(args):
        tok = args[i]
        for flag, key in (
            ("--inbox", "inbox"),
            ("--allow", "allow"),
            ("--password-file", "password_file"),
            ("--jmap-url", "jmap_url"),
        ):
            if tok == flag and i + 1 < len(args):
                found.setdefault(key, args[i + 1])
                i += 1
                break
            if tok.startswith(f"{flag}="):
                found.setdefault(key, tok.split("=", 1)[1])
                break
        i += 1
    return found


def _detect_channel_from_registry(target_home: Path) -> dict[str, str]:
    reg_path = target_home / ".quartz" / "channels" / "config.json"
    if not reg_path.is_file():
        return {}
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as _exc:
        return {}
    if not isinstance(raw, dict):
        return {}
    channels = raw.get("channels")
    if not isinstance(channels, dict):
        return {}
    default_key = raw.get("default")
    candidates: list[dict[str, Any]] = []
    if isinstance(default_key, str) and isinstance(channels.get(default_key), dict):
        candidates.append(channels[default_key])
    for entry in channels.values():
        if isinstance(entry, dict) and entry not in candidates and entry.get("kind") != "webmail":
            candidates.append(entry)
    for entry in candidates:
        inbox = str(entry.get("inbox") or "").strip()
        pw_file = str(entry.get("password_file") or "").strip()
        allows = entry.get("allow_senders")
        allow_addr = str(allows[0]).strip() if isinstance(allows, list) and allows else ""
        if inbox and allow_addr and pw_file:
            found: dict[str, str] = {"inbox": inbox, "allow": allow_addr, "password_file": pw_file}
            jmap_url = str(entry.get("jmap_url") or "").strip()
            if jmap_url:
                found["jmap_url"] = jmap_url
            return found
    return {}


def _detect_existing_email_channel(target_home: Path) -> dict[str, Any] | None:
    """Auto-detect existing ``quartz channel email`` JMAP settings (config.json, launchd, or systemd)."""
    found = _detect_channel_from_registry(target_home)

    plist = target_home / "Library/LaunchAgents/com.quartz.channel.email.plist"
    unit = target_home / ".config/systemd/user/quartz-channel-email.service"

    from_plist = False
    if not found and plist.is_file():
        from_plist = True
        try:
            data = plistlib.loads(plist.read_bytes())
            prog_args = data.get("ProgramArguments")
            if isinstance(prog_args, list):
                found = _parse_channel_cli_args([str(x) for x in prog_args])
        except Exception:
            found = {}
    elif not found and unit.is_file():
        text = unit.read_text(encoding="utf-8", errors="ignore")
        for flag, key in (
            ("--inbox", "inbox"),
            ("--allow", "allow"),
            ("--password-file", "password_file"),
            ("--jmap-url", "jmap_url"),
        ):
            m = re.search(rf"{re.escape(flag)}(?:=|\s+)(\S+)", text)
            if m:
                found[key] = m.group(1).strip("\"'")

    if not (found.get("inbox") and found.get("allow") and found.get("password_file")):
        return None

    jmap_url = found.get("jmap_url") or "http://127.0.0.1:8080"
    if not from_plist and not IS_MACOS and "127.0.0.1" not in jmap_url:
        res = subprocess.run(["systemctl", "is-active", "stalwart.service"], capture_output=True, text=True)
        if res.returncode == 0:
            jmap_url = "http://127.0.0.1:8080"

    pass_path = Path(found["password_file"])
    if not pass_path.exists():
        return None
    return {
        "type": "jmap",
        "jmap_url": jmap_url,
        "from_addr": found["inbox"],
        "to_addr": found["allow"],
        "password": pass_path.read_text(encoding="utf-8").strip(),
    }


def _install_runtime_files() -> None:
    src_dir = Path(__file__).resolve().parent
    pkg_root = RUNTIME_DIR / "quartz" / "sudo"
    pkg_root.mkdir(parents=True, exist_ok=True)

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


def _ensure_daemon_python(*, is_macos: bool = IS_MACOS) -> str:
    """Return a root-owned Python 3.12+ interpreter with ``cryptography`` installed."""
    sys_py = "/usr/bin/python3"
    probe = subprocess.run(
        [sys_py, "-s", "-c", "import sys, cryptography; assert sys.version_info >= (3, 12)"],
        capture_output=True,
    )
    if probe.returncode == 0:
        return sys_py
    if not is_macos:
        raise RuntimeError(
            "System /usr/bin/python3 (3.12+) is missing `cryptography`. Install it with: sudo apt install python3-cryptography"
        )

    # On macOS, create a root-owned venv under /usr/local/lib/quartz-sudo/.venv using a
    # world-accessible Python (outside $HOME so `_www` can execute it) with `cryptography`.
    venv_dir = RUNTIME_DIR / ".venv"
    venv_py = venv_dir / "bin" / "python3"
    if not venv_py.exists():
        candidates = (
            "/opt/homebrew/bin/python3.14",
            "/opt/homebrew/bin/python3.13",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            sys.executable,
        )
        base_py = next((c for c in candidates if c and Path(c).exists()), sys_py)
        subprocess.run([base_py, "-m", "venv", str(venv_dir)], check=True)
    has_crypto = subprocess.run([str(venv_py), "-s", "-c", "import cryptography"], capture_output=True)
    if has_crypto.returncode != 0:
        uv_bin = shutil.which("uv")
        if uv_bin:
            subprocess.run([uv_bin, "pip", "install", "--python", str(venv_py), "cryptography"], check=True)
        else:
            subprocess.run([str(venv_py), "-m", "pip", "install", "cryptography"], check=True)
    subprocess.run(["chown", "-R", "0:0", str(venv_dir)], check=True)
    try:
        real_base = Path(os.path.realpath(venv_py))
        if real_base.stat().st_uid != 0:
            print(
                f"    [Note] macOS venv base interpreter ({real_base}) is owned by uid={real_base.stat().st_uid}; "
                "for strict root-only isolation, install a root-owned Python 3.12+."
            )
    except OSError:
        pass
    return str(venv_py)


def _ensure_web_user(*, is_macos: bool = IS_MACOS) -> tuple[str, int, int, str]:
    """Return ``(username, uid, gid, groupname)`` for the unprivileged web daemon."""
    if is_macos:
        pw = pwd.getpwnam(MACOS_WEB_USER)
        gr = grp.getgrgid(pw.pw_gid)
        return pw.pw_name, pw.pw_uid, pw.pw_gid, gr.gr_name

    try:
        pw = pwd.getpwnam(LINUX_WEB_USER)
    except KeyError:
        subprocess.run(
            ["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", LINUX_WEB_USER],
            check=True,
        )
        pw = pwd.getpwnam(LINUX_WEB_USER)
    gr = grp.getgrgid(pw.pw_gid)
    return pw.pw_name, pw.pw_uid, pw.pw_gid, gr.gr_name


def _install_sudo_req_wrapper(python_bin: str = "/usr/bin/python3") -> None:
    """Install a standalone root-owned ``/usr/local/bin/sudo-req`` CLI wrapper."""
    script = f"""#!{python_bin} -sB
import argparse
import json
import sys
sys.path.insert(0, "{RUNTIME_DIR}")
from quartz.sudo.protocol import REQ_SOCK, ipc_call

def main() -> None:
    parser = argparse.ArgumentParser(prog="sudo-req", description="Request biometric-approved root command execution")
    parser.add_argument("--reason", help="Human-readable reason for the command")
    parser.add_argument("--async", dest="async_mode", action="store_true", help="Return immediately with request_id")
    parser.add_argument("--status", help="Check status of an async request_id")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Absolute binary path and arguments (after --)")
    args = parser.parse_args()

    if args.status:
        try:
            res = ipc_call(REQ_SOCK, {{"action": "status", "request_id": args.status}}, timeout=15.0)
        except OSError as exc:
            sys.stderr.write(f"sudo-req error connecting to {{REQ_SOCK}}: {{exc}}\\n")
            sys.exit(1)
        print(json.dumps(res, indent=2))
        sys.exit(0 if res.get("ok") else 1)

    if not args.reason:
        parser.error("--reason is required unless --status is used")

    argv = list(args.cmd)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        parser.error("Command is required (e.g. sudo-req --reason '...' -- /usr/bin/id)")

    try:
        res = ipc_call(
            REQ_SOCK,
            {{"action": "request", "reason": args.reason, "argv": argv, "wait": not args.async_mode}},
            timeout=420.0 if not args.async_mode else 15.0,
        )
    except OSError as exc:
        sys.stderr.write(f"sudo-req error connecting to {{REQ_SOCK}}: {{exc}}\\n")
        sys.exit(1)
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
    SUDO_REQ_BIN.parent.mkdir(parents=True, exist_ok=True)
    SUDO_REQ_BIN.write_text(script, encoding="utf-8")
    os.chown(SUDO_REQ_BIN, 0, 0)
    os.chmod(SUDO_REQ_BIN, 0o755)


def _write_systemd_units(_python_bin: str, web_user: str, web_group: str) -> None:
    go_bin = _quartz_go_bin()
    broker_service = f"""[Unit]
Description=Quartz Privileged Sudo Broker (Root, Offline)
After=local-fs.target

[Service]
Type=simple
User=root
Group=root
ExecStart={go_bin} sudo broker --config {CONFIG_FILE}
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
User={web_user}
Group={web_group}
ExecStart={go_bin} sudo web --config {CONFIG_FILE} --notify-config {NOTIFY_FILE}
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


def render_launchd_broker_plist(quartz_go_bin: str | None = None) -> bytes:
    """Render macOS LaunchDaemon plist for ``quartz-sudo-broker`` (root)."""
    go_bin = quartz_go_bin or _quartz_go_bin()
    data: dict[str, Any] = {
        "Label": BROKER_LAUNCHD_LABEL,
        "ProgramArguments": [go_bin, "sudo", "broker", "--config", str(CONFIG_FILE)],
        "UserName": "root",
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(LOG_DIR / "broker.out.log"),
        "StandardErrorPath": str(LOG_DIR / "broker.err.log"),
    }
    return plistlib.dumps(data)


def render_launchd_web_plist(quartz_go_bin: str | None = None, web_user: str = MACOS_WEB_USER) -> bytes:
    """Render macOS LaunchDaemon plist for ``quartz-sudo-web`` (unprivileged ``_www``)."""
    go_bin = quartz_go_bin or _quartz_go_bin()
    data: dict[str, Any] = {
        "Label": WEB_LAUNCHD_LABEL,
        "ProgramArguments": [
            go_bin,
            "sudo",
            "web",
            "--config",
            str(CONFIG_FILE),
            "--notify-config",
            str(NOTIFY_FILE),
        ],
        "UserName": web_user,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(LOG_DIR / "web.out.log"),
        "StandardErrorPath": str(LOG_DIR / "web.err.log"),
    }
    return plistlib.dumps(data)


def _install_launchd_daemons(python_bin: str, web_user: str, web_uid: int, web_gid: int) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(RUN_DIR, 0, 0)
    os.chmod(RUN_DIR, 0o755)

    WEB_RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(WEB_RUN_DIR, web_uid, web_gid)
    os.chmod(WEB_RUN_DIR, 0o700)

    # Allow _www to write its own stderr/stdout logs in LOG_DIR
    for log_name in ("web.out.log", "web.err.log"):
        lp = LOG_DIR / log_name
        lp.touch(exist_ok=True)
        os.chown(lp, web_uid, web_gid)
        os.chmod(lp, 0o640)

    BROKER_PLIST.write_bytes(render_launchd_broker_plist(python_bin))
    WEB_PLIST.write_bytes(render_launchd_web_plist(python_bin, web_user))
    for p in (BROKER_PLIST, WEB_PLIST):
        os.chown(p, 0, 0)
        os.chmod(p, 0o644)

    for label, plist_path in ((BROKER_LAUNCHD_LABEL, BROKER_PLIST), (WEB_LAUNCHD_LABEL, WEB_PLIST)):
        subprocess.run(["launchctl", "bootout", f"system/{label}"], check=False, capture_output=True)
        # launchctl bootout is asynchronous on macOS; wait briefly for teardown before bootstrap.
        for _ in range(30):
            chk = subprocess.run(["launchctl", "print", f"system/{label}"], capture_output=True)
            if chk.returncode != 0:
                break
            time.sleep(0.1)
        res = subprocess.run(["launchctl", "bootstrap", "system", str(plist_path)], capture_output=True, text=True)
        if res.returncode != 0:
            time.sleep(1.0)
            subprocess.run(["launchctl", "bootstrap", "system", str(plist_path)], check=True)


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
    python_bin = _ensure_daemon_python(is_macos=IS_MACOS)
    _install_sudo_req_wrapper(python_bin)
    web_user, web_uid, web_gid, web_group = _ensure_web_user(is_macos=IS_MACOS)

    print("3/6 Writing /etc/quartz-sudo/config.json and notify.json...")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(CONFIG_DIR, 0, web_gid)
    os.chmod(CONFIG_DIR, 0o750)
    os.chown(LOG_DIR, 0, web_gid if IS_MACOS else 0)
    os.chmod(LOG_DIR, 0o750 if IS_MACOS else 0o700)

    broker_cfg = {
        "rp_id": rp_id,
        "port": port,
        "origin": origin,
        "allowed_uids": [uid],
        "req_group": groupname,
        "web_group": web_group,
        "exec_cwd": DEFAULT_EXEC_CWD,
        "req_sock": str(REQ_SOCK),
        "ctrl_sock": str(CTRL_SOCK),
        "web_sock": str(WEB_SOCK),
        "credentials_file": str(CREDENTIALS_FILE),
        "audit_log": str(AUDIT_LOG),
    }
    write_private_file(CONFIG_FILE, json.dumps(broker_cfg, indent=2) + "\n", mode=0o640, uid=0, gid=web_gid)

    notify_cfg: dict[str, Any] | None = None
    if notify_type == "webhook":
        if not webhook_url:
            raise ValueError("--webhook-url is required when --notify webhook")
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
            print(
                f"    Auto-detected email notifier: {detected['from_addr']} -> {detected['to_addr']} via {detected['jmap_url']}"
            )
        elif notify_type in ("jmap", "smtp"):
            raise ValueError(
                f"--notify {notify_type} specified but no existing quartz-channel email config was found; "
                f"configure {NOTIFY_FILE} manually or set up `quartz channel setup` first."
            )
        elif not NOTIFY_FILE.exists():
            notify_cfg = {"type": "none"}
            print("    No existing email channel detected; notifier set to 'none' (edit /etc/quartz-sudo/notify.json).")

    if notify_cfg is not None:
        write_private_file(NOTIFY_FILE, json.dumps(notify_cfg, indent=2) + "\n", mode=0o640, uid=0, gid=web_gid)

    if IS_MACOS:
        print("4/6 Installing and loading macOS LaunchDaemons...")
        _install_launchd_daemons(python_bin, web_user, web_uid, web_gid)
    else:
        print("4/6 Installing and starting systemd units...")
        _write_systemd_units(python_bin, web_user, web_group)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", "quartz-sudo-broker.service"], check=True)
        subprocess.run(["systemctl", "restart", "quartz-sudo-broker.service"], check=True)
        subprocess.run(["systemctl", "enable", "--now", "quartz-sudo-web.service"], check=True)
        subprocess.run(["systemctl", "restart", "quartz-sudo-web.service"], check=True)

    print(f"5/6 Exposing {WEB_SOCK} on {origin} via tailscale serve...")
    subprocess.run(
        [_tailscale_bin(), "serve", "--bg", f"--https={port}", f"unix:{WEB_SOCK}"],
        check=True,
    )

    ready = False
    for _ in range(50):
        try:
            if ipc_call(CTRL_SOCK, {"action": "ping"}, timeout=1.0).get("ok"):
                ready = True
                break
        except (OSError, EOFError, ValueError) as _exc:
            pass
        time.sleep(0.1)
    if not ready:
        log_hint = f"{LOG_DIR / 'broker.err.log'}" if IS_MACOS else "journalctl -u quartz-sudo-broker -n 30"
        sys.stderr.write(f"Error: quartz-sudo-broker did not become ready on {CTRL_SOCK}. Check {log_hint}\n")
        return 1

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
    go_bin = _quartz_go_bin()
    _check("quartz-go", Path(go_bin).exists(), go_bin)
    _check("sudo-req", SUDO_REQ_BIN.exists(), str(SUDO_REQ_BIN))

    if IS_MACOS:
        for label in (BROKER_LAUNCHD_LABEL, WEB_LAUNCHD_LABEL):
            res = subprocess.run(["launchctl", "print", f"system/{label}"], capture_output=True, text=True)
            running = res.returncode == 0 and "state = running" in res.stdout
            _check(label, running, "running" if running else "not running")
    else:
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

    ts = subprocess.run([_tailscale_bin(), "serve", "status"], capture_output=True, text=True)
    has_serve = str(WEB_SOCK) in ts.stdout
    _check(
        "tailscale serve",
        has_serve,
        f"unix:{WEB_SOCK} configured" if has_serve else "not found in tailscale serve status",
    )

    return 0 if ok_all else 1


def run_restart() -> int:
    """Restart the quartz-sudo broker and web approval daemons (requires root)."""
    _require_root("restart")
    if IS_MACOS:
        WEB_SOCK.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(WEB_SOCK.parent, 0o770)
        REQ_SOCK.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(REQ_SOCK.parent, 0o755)
        daemons = (
            (BROKER_LAUNCHD_LABEL, BROKER_PLIST),
            (WEB_LAUNCHD_LABEL, WEB_PLIST),
        )
        for idx, (label, plist_path) in enumerate(daemons):
            if idx == 1:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not CTRL_SOCK.exists():
                    time.sleep(0.05)
            res = subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", f"system/{label}"],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                if plist_path.exists():
                    boot = subprocess.run(
                        ["/bin/launchctl", "bootstrap", "system", str(plist_path)],
                        capture_output=True,
                        text=True,
                    )
                    if boot.returncode != 0:
                        sys.stderr.write(f"Error restarting {label}:\n{res.stderr}{boot.stderr}\n")
                        return 1
                else:
                    sys.stderr.write(f"Error restarting {label}:\n{res.stderr}\n")
                    return 1
            print(f"[OK] Restarted {label}")
        return 0

    reload_res = subprocess.run(["systemctl", "daemon-reload"], capture_output=True, text=True)
    if reload_res.returncode != 0:
        sys.stderr.write(f"Error running systemctl daemon-reload:\n{reload_res.stderr}\n")
        return 1

    units = ("quartz-sudo-broker.service", "quartz-sudo-web.service")
    restarted = 0
    for unit in units:
        cat_res = subprocess.run(["systemctl", "cat", unit], capture_output=True, text=True)
        active_res = subprocess.run(["systemctl", "is-active", "--quiet", unit], capture_output=True, text=True)
        if cat_res.returncode != 0 and active_res.returncode != 0:
            print(f"[SKIP] {unit} is not installed")
            continue
        res = subprocess.run(["systemctl", "restart", unit], capture_output=True, text=True)
        if res.returncode != 0:
            sys.stderr.write(f"Error restarting {unit}:\n{res.stderr}\n")
            return 1
        print(f"[OK] Restarted {unit}")
        restarted += 1

    if restarted == 0:
        sys.stderr.write("Error: no quartz-sudo systemd units are installed.\n")
        return 1
    return 0


def run_uninstall(*, purge: bool = False) -> int:
    _require_root("uninstall")
    if IS_MACOS:
        for label, plist_path in ((WEB_LAUNCHD_LABEL, WEB_PLIST), (BROKER_LAUNCHD_LABEL, BROKER_PLIST)):
            subprocess.run(["launchctl", "bootout", f"system/{label}"], check=False, capture_output=True)
            if plist_path.exists():
                plist_path.unlink()
    else:
        subprocess.run(["systemctl", "disable", "--now", "quartz-sudo-web.service"], check=False)
        subprocess.run(["systemctl", "disable", "--now", "quartz-sudo-broker.service"], check=False)
        for path in (WEB_UNIT, BROKER_UNIT):
            if path.exists():
                path.unlink()
        subprocess.run(["systemctl", "daemon-reload"], check=False)

    if SUDO_REQ_BIN.exists():
        SUDO_REQ_BIN.unlink()
    if RUNTIME_DIR.exists():
        shutil.rmtree(RUNTIME_DIR)
    if purge:
        for d in (CONFIG_DIR, LOG_DIR):
            if d.exists():
                shutil.rmtree(d)
    print(
        "Quartz Sudo Broker uninstalled. (If desired, remove the Tailscale serve rule with `tailscale serve status`.)"
    )
    return 0
