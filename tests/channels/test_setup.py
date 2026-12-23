"""Tests for `quartz channel setup` wizard and script generators."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from quartz.channels.cli import SYSTEMD_UNIT_NAME
from quartz.channels.setup import (
    LAUNCHD_PLIST_NAME,
    detect_port_443_in_use_by_tailscale_serve,
    detect_tailscale_fqdn,
    generate_docker_bootstrap_script,
    generate_docker_compose,
    generate_native_apply_script,
    render_launchd_plist,
    run_channel_setup,
)


def _assert_bash_syntax_ok(script: str, tmp_path: Path, name: str = "check.sh") -> Path:
    path = tmp_path / name
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(["bash", "-n", str(path)], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, f"bash -n failed for {name}: {proc.stderr}"
    return path


def _collect_passwords(spec_path: Path) -> list[str]:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    return [acct["password"] for acct in data["accounts"]]


def test_detect_tailscale_fqdn_and_port_443() -> None:
    fake_status = subprocess.CompletedProcess(
        args=["tailscale", "status", "--json"],
        returncode=0,
        stdout=json.dumps({"Self": {"DNSName": "laptop.tail999.ts.net."}}),
        stderr="",
    )
    with patch("shutil.which", return_value="/usr/bin/tailscale"), patch("subprocess.run", return_value=fake_status):
        assert detect_tailscale_fqdn() == "laptop.tail999.ts.net"

    busy_serve = subprocess.CompletedProcess(
        args=["tailscale", "serve", "status"],
        returncode=0,
        stdout="https://laptop.tail999.ts.net (tailnet only)\n|-- / proxy http://127.0.0.1:8787\n",
        stderr="",
    )
    with patch("shutil.which", return_value="/usr/bin/tailscale"), patch("subprocess.run", return_value=busy_serve):
        assert detect_port_443_in_use_by_tailscale_serve() is True

    empty_serve = subprocess.CompletedProcess(
        args=["tailscale", "serve", "status"],
        returncode=0,
        stdout="No serve config\n",
        stderr="",
    )
    with patch("shutil.which", return_value="/usr/bin/tailscale"), patch("subprocess.run", return_value=empty_serve):
        assert detect_port_443_in_use_by_tailscale_serve() is False


def test_native_setup_port_443_shared_no_reset(tmp_path: Path) -> None:
    out_dir = tmp_path / "channels"
    systemd_dir = tmp_path / "systemd"
    lines: list[str] = []

    res = run_channel_setup(
        mode="stalwart-native",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        extra_inboxes=("macmini@example.internal",),
        https_port=8444,
        reset=False,
        yes=True,
        output_dir=out_dir,
        systemd_unit_dir=systemd_dir,
        target_platform="linux",
        quartz_bin="/usr/local/bin/quartz",
        output_fn=lines.append,
    )

    assert res.mode == "stalwart-native"
    assert res.apply_script is not None
    assert stat.S_IMODE(res.apply_script.stat().st_mode) == 0o700

    pw_file = out_dir / "jmap.password"
    spec_file = out_dir / "stalwart-provision-spec.json"
    creds_file = out_dir / "stalwart-credentials.txt"
    unit_file = systemd_dir / SYSTEMD_UNIT_NAME
    assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(spec_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(creds_file.stat().st_mode) == 0o600
    assert unit_file.is_file()

    script = res.apply_script.read_text(encoding="utf-8")
    _assert_bash_syntax_ok(script, tmp_path, "apply-native.sh")
    assert "trap cleanup EXIT INT TERM" in script
    assert 'shred -u "${SPEC_FILE}"' in script
    assert "tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap" in script
    assert "/etc/cron.monthly/quartz-stalwart-cert-renew" in script
    assert "/var/backups/stalwart-" not in script  # reset=False

    # No plaintext account passwords in apply script or systemd unit!
    passwords = _collect_passwords(spec_file)
    assert len(passwords) == 3  # daniel, quartz, macmini
    unit_text = unit_file.read_text(encoding="utf-8")
    assert res.jmap_url == "https://laptop.tail999.ts.net"
    assert "--jmap-url https://laptop.tail999.ts.net" in unit_text
    for pw in passwords:
        assert pw not in script
        assert pw not in unit_text

    # Credentials card includes Thunderbird Android + remote node command
    creds_text = creds_file.read_text(encoding="utf-8")
    assert "Thunderbird Android" in creds_text
    assert "993" in creds_text
    assert "465" in creds_text
    assert "macmini@example.internal" in creds_text
    assert len(res.next_steps) == 3
    assert res.next_steps[0].startswith("sudo ")


def test_native_setup_reset_and_port_443_free(tmp_path: Path) -> None:
    spec_path = tmp_path / "spec.json"
    script = generate_native_apply_script(
        hostname="box.tail123.ts.net",
        spec_path=spec_path,
        https_port=443,
        reset=True,
        quartz_bin="/opt/bin/quartz",
    )
    _assert_bash_syntax_ok(script, tmp_path, "apply-reset.sh")
    assert "/var/backups/stalwart-" in script
    assert 'cp -a "${CONFIG_DIR}" "${BACKUP_DIR}/etc"' in script
    assert 'cp -a "${DATA_DIR}" "${BACKUP_DIR}/data"' in script
    assert "tailscale serve --bg --set-path /jmap" not in script


def test_docker_setup_generates_compose_without_port_25(tmp_path: Path) -> None:
    out_dir = tmp_path / "docker-ch"
    systemd_dir = tmp_path / "systemd"
    res = run_channel_setup(
        mode="stalwart-docker",
        hostname="srv.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        https_port=8444,
        yes=True,
        output_dir=out_dir,
        systemd_unit_dir=systemd_dir,
        target_platform="linux",
        quartz_bin="quartz",
        output_fn=lambda _s: None,
    )

    assert res.docker_compose_path is not None
    assert res.apply_script is not None
    compose = res.docker_compose_path.read_text(encoding="utf-8")
    assert "stalwartlabs/stalwart:latest" in compose
    assert '"127.0.0.1:8080:8080"' in compose
    assert '"993:993"' in compose
    assert '"465:465"' in compose
    assert "${HTTPS_PORT:-8444}:8444" in compose
    assert "./data:/var/lib/stalwart" in compose
    assert "./certs:/etc/stalwart/certs:ro" in compose
    assert "25:25" not in compose

    bootstrap = res.apply_script.read_text(encoding="utf-8")
    _assert_bash_syntax_ok(bootstrap, tmp_path, "bootstrap.sh")
    assert stat.S_IMODE(res.apply_script.stat().st_mode) == 0o700
    assert "trap cleanup EXIT INT TERM" in bootstrap
    assert 'shred -u "${SPEC_FILE}"' in bootstrap
    for pw in _collect_passwords(out_dir / "stalwart-provision-spec.json"):
        assert pw not in bootstrap
        assert pw not in compose


def test_direct_docker_generators_syntax(tmp_path: Path) -> None:
    compose = generate_docker_compose(hostname="h.ts.net", https_port=8444)
    assert ":25" not in compose
    script = generate_docker_bootstrap_script(hostname="h.ts.net", spec_path=tmp_path / "spec.json")
    _assert_bash_syntax_ok(script, tmp_path, "docker-boot.sh")


def test_remote_node_linux_and_macos(tmp_path: Path) -> None:
    # Linux systemd
    out_linux = tmp_path / "linux"
    sys_dir = tmp_path / "systemd"
    res_linux = run_channel_setup(
        mode="remote-node",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="macmini@example.internal",
        password="remote-secret-value",
        yes=True,
        output_dir=out_linux,
        systemd_unit_dir=sys_dir,
        target_platform="linux",
        output_fn=lambda _s: None,
    )
    pw_file = out_linux / "jmap.password"
    assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
    assert pw_file.read_text(encoding="utf-8").strip() == "remote-secret-value"
    assert res_linux.systemd_unit_path is not None
    unit_text = res_linux.systemd_unit_path.read_text(encoding="utf-8")
    assert "remote-secret-value" not in unit_text
    assert "https://laptop.tail999.ts.net" in unit_text

    # macOS launchd
    out_mac = tmp_path / "mac"
    launchd_dir = tmp_path / "LaunchAgents"
    res_mac = run_channel_setup(
        mode="remote-node",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="macmini@example.internal",
        password="mac-secret-value",
        yes=True,
        output_dir=out_mac,
        launchd_agents_dir=launchd_dir,
        target_platform="darwin",
        output_fn=lambda _s: None,
    )
    assert res_mac.launchd_plist_path == launchd_dir / LAUNCHD_PLIST_NAME
    plist_text = res_mac.launchd_plist_path.read_text(encoding="utf-8")
    assert "com.quartz.channel.email" in plist_text
    assert "macmini@example.internal" in plist_text
    assert "mac-secret-value" not in plist_text
    assert "launchctl load -w" in res_mac.next_steps[0]


def test_render_launchd_plist_escapes_xml_and_rejects_newlines(tmp_path: Path) -> None:
    plist = render_launchd_plist(
        inbox="a&b@example.internal",
        allowed_senders=("user@example.internal",),
        jmap_url="https://host.ts.net",
        password_file=tmp_path / "pw",
    )
    assert "a&amp;b@example.internal" in plist
    with pytest.raises(ValueError, match="newline"):
        render_launchd_plist(
            inbox="bad\n@example.internal",
            allowed_senders=("d@example.internal",),
            jmap_url="https://host.ts.net",
            password_file=tmp_path / "pw",
        )


def test_agentmail_setup_mode(tmp_path: Path) -> None:
    out_dir = tmp_path / "agentmail"
    sys_dir = tmp_path / "systemd"
    res = run_channel_setup(
        mode="agentmail",
        user_email="user@example.com",
        inbox="bot@agentmail.to",
        api_key="am_test_key_123",
        yes=True,
        output_dir=out_dir,
        systemd_unit_dir=sys_dir,
        target_platform="linux",
        output_fn=lambda _s: None,
    )
    key_file = out_dir / "agentmail.key"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert key_file.read_text(encoding="utf-8").strip() == "am_test_key_123"
    assert res.systemd_unit_path is not None
    unit_text = res.systemd_unit_path.read_text(encoding="utf-8")
    assert "am_test_key_123" not in unit_text
    assert "bot@agentmail.to" in unit_text


def test_interactive_prompts_used_when_not_yes(tmp_path: Path) -> None:
    answers = iter(["stalwart-native", "corp.internal", "alice@corp.internal", "bot@corp.internal", "mail.tail.ts.net"])
    with patch("quartz.channels.setup.detect_port_443_in_use_by_tailscale_serve", return_value=False):
        res = run_channel_setup(
            yes=False,
            output_dir=tmp_path / "ch",
            systemd_unit_dir=tmp_path / "sys",
            target_platform="linux",
            input_fn=lambda _prompt: next(answers),
            output_fn=lambda _msg: None,
        )
    assert res.mode == "stalwart-native"
    assert res.inbox == "bot@corp.internal"
    assert res.allowed_senders == ("alice@corp.internal",)
    spec = json.loads((tmp_path / "ch" / "stalwart-provision-spec.json").read_text(encoding="utf-8"))
    assert spec["hostname"] == "mail.tail.ts.net"
    assert spec["https_port"] == 443
