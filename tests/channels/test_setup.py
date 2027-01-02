"""Tests for `quartz channel setup` wizard and script generators."""

from __future__ import annotations

import json
import plistlib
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
    generate_docker_add_account_script,
    generate_docker_bootstrap_script,
    generate_docker_compose,
    generate_native_add_account_script,
    generate_native_apply_script,
    render_launchd_plist,
    run_channel_add_account,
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
        secure_proxy=False,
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
    assert "trap cleanup EXIT" in script
    assert "trap cleanup EXIT INT TERM" not in script
    assert 'shred -u "${SPEC_FILE}"' in script
    assert "tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap" in script
    assert "/etc/cron.monthly/quartz-stalwart-cert-renew" in script
    assert "/var/backups/stalwart-" not in script  # reset=False

    # No plaintext account passwords in apply script or systemd unit!
    passwords = _collect_passwords(spec_file)
    assert len(passwords) == 3  # user, quartz, macmini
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
        secure_proxy=False,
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
    assert "${HTTPS_PORT:-8444}:${HTTPS_PORT:-8444}" in compose
    assert "./data:/var/lib/stalwart" in compose
    assert "./certs:/etc/stalwart/certs:ro" in compose
    assert "25:25" not in compose

    bootstrap = res.apply_script.read_text(encoding="utf-8")
    _assert_bash_syntax_ok(bootstrap, tmp_path, "bootstrap.sh")
    assert stat.S_IMODE(res.apply_script.stat().st_mode) == 0o700
    assert "trap cleanup EXIT" in bootstrap
    assert "trap cleanup EXIT INT TERM" not in bootstrap
    assert 'shred -u "${SPEC_FILE}"' in bootstrap
    assert 'tailscale cert --cert-file "${CERT_FILE}" --key-file "${KEY_FILE}" "${HOSTNAME}"' in bootstrap
    assert "tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap" in bootstrap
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
        secure_proxy=False,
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
    assert "launchctl bootstrap gui/$(id -u)" in res_mac.next_steps[0]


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


def test_interactive_prompts_used_when_not_yes(tmp_path: Path) -> None:
    answers = iter(
        [
            "stalwart-native",
            "corp.internal",
            "alice@corp.internal",
            "bot@corp.internal",
            "mail.tail.ts.net",
            "macmini@corp.internal",
            "",
        ]
    )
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
    assert [a["name"] for a in spec["accounts"]] == ["alice", "bot", "macmini"]


def test_remote_node_interactive_does_not_default_to_local_fqdn(tmp_path: Path) -> None:
    seen_prompts: list[str] = []
    answers = iter(["example.internal", "user@example.internal", "macmini@example.internal", "laptop.tail999.ts.net"])

    def fake_input(prompt: str) -> str:
        seen_prompts.append(prompt)
        return next(answers)

    with (
        patch("quartz.channels.setup.detect_tailscale_fqdn", return_value="macmini.tail999.ts.net"),
        patch("quartz.channels.setup.getpass.getpass", return_value="remote-pw-123"),
    ):
        res = run_channel_setup(
            mode="remote-node",
            yes=False,
            output_dir=tmp_path / "ch",
            launchd_agents_dir=tmp_path / "LaunchAgents",
            target_platform="darwin",
            input_fn=fake_input,
            output_fn=lambda _msg: None,
        )

    assert res.inbox == "macmini@example.internal"
    assert res.jmap_url == "https://laptop.tail999.ts.net"
    assert any("Inbox for this remote machine" in p for p in seen_prompts)
    assert not any("macmini.tail999.ts.net" in p for p in seen_prompts)


def test_channel_add_account_native_and_docker(tmp_path: Path) -> None:
    out_dir = tmp_path / "channels"
    systemd_dir = tmp_path / "systemd"

    # First run initial setup so stalwart-credentials.txt exists with host metadata
    run_channel_setup(
        mode="stalwart-native",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        https_port=8444,
        yes=True,
        secure_proxy=False,
        output_dir=out_dir,
        systemd_unit_dir=systemd_dir,
        target_platform="linux",
        quartz_bin="/usr/local/bin/quartz",
        output_fn=lambda _s: None,
    )
    orig_creds = (out_dir / "stalwart-credentials.txt").read_text(encoding="utf-8")

    # Add macmini without passing hostname/domain/user_email — auto-detected from existing setup!
    printed: list[str] = []
    added = run_channel_add_account(
        account="macmini",
        output_dir=out_dir,
        systemd_unit_dir=systemd_dir,
        quartz_bin="/usr/local/bin/quartz",
        output_fn=printed.append,
    )
    assert added.mode == "stalwart-native"
    assert added.address == "macmini@example.internal"
    assert added.hostname == "laptop.tail999.ts.net"
    assert added.domain == "example.internal"
    assert added.user_email == "user@example.internal"
    assert stat.S_IMODE(added.apply_script.stat().st_mode) == 0o700
    assert stat.S_IMODE(added.spec_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(added.credentials_file.stat().st_mode) == 0o600

    script = added.apply_script.read_text(encoding="utf-8")
    _assert_bash_syntax_ok(script, tmp_path, "add-account-native.sh")
    assert "--phase add-accounts" in script
    assert "trap cleanup EXIT" in script
    assert "trap cleanup EXIT INT TERM" not in script
    assert 'systemctl start "${SERVICE_NAME}"' in script

    spec_data = json.loads(added.spec_path.read_text(encoding="utf-8"))
    pw = spec_data["accounts"][0]["password"]
    assert pw not in script
    assert all(pw not in line for line in printed)

    updated_creds = added.credentials_file.read_text(encoding="utf-8")
    assert orig_creds in updated_creds
    assert "macmini@example.internal" in updated_creds
    assert pw in updated_creds
    assert "--domain example.internal" in added.remote_setup_command

    # Docker script syntax & auto-detection when docker-compose.yml exists
    docker_dir = tmp_path / "docker-ch"
    docker_dir.mkdir()
    (docker_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    added_docker = run_channel_add_account(
        account="debian@example.internal",
        hostname="srv.tail.ts.net",
        user_email="user@example.internal",
        reset_password=True,
        output_dir=docker_dir,
        systemd_unit_dir=tmp_path / "empty-sys",
        quartz_bin="/usr/local/bin/quartz",
        output_fn=lambda _s: None,
    )
    assert added_docker.mode == "stalwart-docker"
    docker_script = added_docker.apply_script.read_text(encoding="utf-8")
    _assert_bash_syntax_ok(docker_script, tmp_path, "add-account-docker.sh")
    assert "--phase add-accounts --allow-update" in docker_script
    assert generate_native_add_account_script(spec_path=tmp_path / "s.json")
    assert generate_docker_add_account_script(spec_path=tmp_path / "s.json")


def test_launchd_plist_includes_path_and_custom_logs(tmp_path: Path) -> None:
    out_dir = tmp_path / "custom-ch"
    launchd_dir = tmp_path / "LaunchAgents"

    res = run_channel_setup(
        mode="remote-node",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="macmini@example.internal",
        password="mac-secret-value",
        yes=True,
        secure_proxy=False,
        output_dir=out_dir,
        launchd_agents_dir=launchd_dir,
        target_platform="darwin",
        quartz_bin="/Users/me/.local/bin/quartz",
        output_fn=lambda _s: None,
    )
    assert res.launchd_plist_path is not None
    plist_data = plistlib.loads(res.launchd_plist_path.read_bytes())
    env_path = plist_data["EnvironmentVariables"]["PATH"]
    assert "/opt/homebrew/bin" in env_path
    assert "/Users/me/.local/bin" in env_path
    assert plist_data["StandardOutPath"] == str(out_dir / "email.out.log")
    assert plist_data["StandardErrorPath"] == str(out_dir / "email.err.log")


def test_docker_compose_port_443_and_bootstrap_reset(tmp_path: Path) -> None:
    compose_443 = generate_docker_compose(hostname="https://srv.tail.ts.net", https_port=443)
    assert "${HTTPS_PORT:-443}:${HTTPS_PORT:-443}" in compose_443
    assert ":8444" not in compose_443
    assert "https://" not in compose_443

    boot_443 = generate_docker_bootstrap_script(
        hostname="https://srv.tail.ts.net",
        spec_path=tmp_path / "spec.json",
        https_port=443,
        reset=True,
    )
    _assert_bash_syntax_ok(boot_443, tmp_path, "boot-443.sh")
    assert 'chmod 700 "${BACKUP_DIR}"' in boot_443
    assert 'tailscale cert --cert-file "${CERT_FILE}" --key-file "${KEY_FILE}" "${HOSTNAME}"' in boot_443
    assert 'docker compose -f "${SCRIPT_DIR}/docker-compose.yml" stop stalwart' in boot_443
    assert "tailscale serve --bg --set-path /jmap" not in boot_443


def test_native_scripts_secret_hygiene_traps_cron_and_validation(tmp_path: Path) -> None:
    apply_script = generate_native_apply_script(
        hostname="https://laptop.tail999.ts.net/",
        spec_path=tmp_path / "spec.json",
        quartz_bin="/home/me/.local/bin/quartz",
        reset=True,
    )
    _assert_bash_syntax_ok(apply_script, tmp_path, "hygiene-apply.sh")
    # Never leak STALWART_RECOVERY_ADMIN in argv to `env`
    assert "-- env" not in apply_script
    assert "--whitelist-environment=" in apply_script
    # Drop privileges when running user-controlled QUARTZ_BIN
    assert "run_quartz_provision()" in apply_script
    assert 'runuser -u "${SUDO_USER}"' in apply_script
    # Guard symlink on SPEC_FILE & single EXIT trap & chmod 700 backup dir & optional /etc/cron.monthly
    assert '! -L "${SPEC_FILE}"' in apply_script
    assert "trap cleanup EXIT" in apply_script
    assert "trap 'exit 130' INT" in apply_script
    assert "trap cleanup EXIT INT TERM" not in apply_script
    assert 'chmod 700 "${BACKUP_DIR}"' in apply_script
    assert "if [[ -d /etc/cron.monthly ]]; then" in apply_script
    assert "HOSTNAME=laptop.tail999.ts.net" in apply_script

    # Domain mismatch must fail clearly instead of silently splitting domains
    with pytest.raises(ValueError, match="does not match configured mail domain"):
        run_channel_setup(
            mode="stalwart-native",
            hostname="laptop.tail999.ts.net",
            domain="example.internal",
            user_email="user@example.internal",
            inbox="quartz@other.internal",
            yes=True,
            output_dir=tmp_path / "bad-dom",
            systemd_unit_dir=tmp_path / "sys",
            output_fn=lambda _s: None,
        )

    # Non-443 tailscale serve ports (e.g. :9000) must NOT falsely flag port 443 busy
    other_port_serve = subprocess.CompletedProcess(
        args=["tailscale", "serve", "status"],
        returncode=0,
        stdout="https://laptop.tail999.ts.net:9000 (tailnet only)\n|-- / proxy http://127.0.0.1:9000\n",
        stderr="",
    )
    with (
        patch("quartz.channels.setup.find_tailscale_bin", return_value="/usr/bin/tailscale"),
        patch("subprocess.run", return_value=other_port_serve),
    ):
        assert detect_port_443_in_use_by_tailscale_serve() is False


def test_webmail_option_native_docker_and_artifact_detection(tmp_path: Path) -> None:
    from quartz.channels.setup import (
        QUARTZ_MAIL_REPO,
        WEBMAIL_LAUNCHD_PLIST_NAME,
        WEBMAIL_SYSTEMD_UNIT_NAME,
        detect_webmail_artifact_name,
    )

    assert detect_webmail_artifact_name("Linux", "x86_64") == "quartz-mail-linux-x64"
    assert detect_webmail_artifact_name("Linux", "aarch64") == "quartz-mail-linux-arm64"
    assert detect_webmail_artifact_name("Darwin", "arm64") == "quartz-mail-darwin-arm64"
    with pytest.raises(ValueError, match="No prebuilt quartz-mail binary"):
        detect_webmail_artifact_name("Windows", "AMD64")

    # 1. Native Linux with --webmail
    out_native = tmp_path / "native"
    sys_dir = tmp_path / "systemd"
    res = run_channel_setup(
        mode="stalwart-native",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        https_port=8444,
        yes=True,
        webmail=True,
        webmail_port=8505,
        output_dir=out_native,
        systemd_unit_dir=sys_dir,
        target_platform="Linux",
        output_fn=lambda _s: None,
    )
    assert res.webmail_url == "https://laptop.tail999.ts.net/mail/"
    assert res.webmail_service_path == sys_dir / WEBMAIL_SYSTEMD_UNIT_NAME
    assert (out_native / "webmail.password").is_file()
    assert (out_native / "webmail.password").stat().st_mode & 0o777 == 0o600

    apply_text = (out_native / "apply-stalwart.sh").read_text()
    _assert_bash_syntax_ok(apply_text, tmp_path, "webmail-apply.sh")
    assert f"https://github.com/{QUARTZ_MAIL_REPO}/releases/latest/download/" in apply_text
    assert "SHA256SUMS.txt" in apply_text
    assert "EXPECTED_SHA256" in apply_text
    assert "checksum mismatch" in apply_text
    assert "tailscale serve --bg --set-path /mail http://127.0.0.1:8505/mail" in apply_text

    unit_text = res.webmail_service_path.read_text()
    assert "--username user@example.internal" in unit_text
    assert "--port 8505" in unit_text
    assert "--base-path /mail" in unit_text

    creds_text = (out_native / "stalwart-credentials.txt").read_text()
    assert "Quartz Mail Webmail" in creds_text
    assert "https://laptop.tail999.ts.net/mail/" in creds_text

    # 2. Docker macOS with --webmail
    out_mac = tmp_path / "mac"
    launchd_dir = tmp_path / "LaunchAgents"
    res_mac = run_channel_setup(
        mode="stalwart-docker",
        hostname="macmini.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        https_port=8444,
        yes=True,
        webmail=True,
        webmail_port=8510,
        output_dir=out_mac,
        launchd_agents_dir=launchd_dir,
        target_platform="Darwin",
        output_fn=lambda _s: None,
    )
    assert res_mac.webmail_service_path == launchd_dir / WEBMAIL_LAUNCHD_PLIST_NAME
    plist_text = res_mac.webmail_service_path.read_text()
    assert "<string>com.quartz.mail</string>" in plist_text
    assert "<string>8510</string>" in plist_text
    boot_text = (out_mac / "bootstrap.sh").read_text()
    _assert_bash_syntax_ok(boot_text, tmp_path, "webmail-boot.sh")
    assert "tailscale serve --bg --set-path /mail http://127.0.0.1:8510/mail" in boot_text


def test_native_apply_script_memory_dropin_strips_service_suffix(tmp_path: Path) -> None:
    script = generate_native_apply_script(
        hostname="box.tail123.ts.net",
        spec_path=tmp_path / "spec.json",
        service_name="stalwart.service",
    )
    _assert_bash_syntax_ok(script, tmp_path, "dropin.sh")
    assert "/etc/systemd/system/${SERVICE_NAME%.service}.service.d" in script
    assert "/etc/systemd/system/${SERVICE_NAME}.service.d" not in script

    # Verify bash parameter expansion produces stalwart.service.d (NOT stalwart.service.service.d)
    proc = subprocess.run(
        [
            "bash",
            "-c",
            'SERVICE_NAME=stalwart.service; printf "%s" "/etc/systemd/system/${SERVICE_NAME%.service}.service.d/memory.conf"',
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout == "/etc/systemd/system/stalwart.service.d/memory.conf"


def test_setup_writes_channel_config_registry_and_acp_direct(tmp_path: Path) -> None:
    from quartz.channels.config import load_channel_registry

    out_dir = tmp_path / "channels"
    sys_dir = tmp_path / "systemd"
    launchd_dir = tmp_path / "LaunchAgents"

    # 1. Standard email + webmail writes config.json with both entries
    run_channel_setup(
        mode="stalwart-native",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="quartz@example.internal",
        https_port=8444,
        yes=True,
        webmail=True,
        output_dir=out_dir,
        systemd_unit_dir=sys_dir,
        target_platform="linux",
        output_fn=lambda _s: None,
    )
    # 2. Second --acp-direct remote setup on macOS writes agy entry + agy plist without clobbering default email
    res_agy = run_channel_setup(
        mode="remote-node",
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        inbox="agy@example.internal",
        password="agy-secret-value",
        yes=True,
        acp_direct=True,
        output_dir=out_dir,
        launchd_agents_dir=launchd_dir,
        target_platform="darwin",
        output_fn=lambda _s: None,
    )
    assert res_agy.launchd_plist_path == launchd_dir / "com.quartz.channel.agy.plist"
    plist_data = plistlib.loads(res_agy.launchd_plist_path.read_bytes())
    assert plist_data["Label"] == "com.quartz.channel.agy"
    assert "--acp-direct" in plist_data["ProgramArguments"]

    reg = load_channel_registry(out_dir / "config.json")
    assert reg["default"] == "email"
    assert "email" in reg["channels"]
    assert "agy" in reg["channels"]
    assert "webmail" in reg["channels"]
    assert reg["channels"]["agy"]["acp_direct"] is True
    assert reg["channels"]["agy"]["inbox"] == "agy@example.internal"
    assert reg["channels"]["email"]["inbox"] == "quartz@example.internal"


def test_raise_rate_limits_runs_after_stalwart_normal_start(tmp_path: Path) -> None:
    from quartz.channels.secure_repair import generate_admin_repair_rotate_script

    apply_script = generate_native_apply_script(
        hostname="box.tail123.ts.net",
        spec_path=tmp_path / "spec.json",
        service_name="stalwart.service",
    )
    _assert_bash_syntax_ok(apply_script, tmp_path, "apply-post-start.sh")
    start_idx = apply_script.index('systemctl enable --now "${SERVICE_NAME}"')
    raise_idx = apply_script.index("--phase raise-rate-limits")
    assert raise_idx > start_idx, "raise-rate-limits must run after stalwart.service starts in normal mode"
    assert '--phase raise-rate-limits --url "http://127.0.0.1:8080"' in apply_script

    repair_script = generate_admin_repair_rotate_script(
        hostname="box.tail123.ts.net",
        domain="example.internal",
        user_email="user@example.internal",
        agent_inboxes=["quartz@example.internal"],
        human_user="alice",
        human_home=tmp_path,
        quartz_bin="/usr/local/bin/quartz",
    )
    _assert_bash_syntax_ok(repair_script, tmp_path, "repair-post-start.sh")
    r_start_idx = repair_script.index('systemctl start "$SERVICE_NAME"')
    r_raise_idx = repair_script.index("--phase raise-rate-limits")
    assert r_raise_idx > r_start_idx, "repair script must run raise-rate-limits after stalwart.service starts"
    assert '--phase raise-rate-limits --url "http://127.0.0.1:8080"' in repair_script
