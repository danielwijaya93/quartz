"""Tests for quartz.sudo CLI, setup unit rendering, and protocol validation."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from quartz.sudo import cli as sudo_cli
from quartz.sudo import setup as sudo_setup
from quartz.sudo.protocol import (
    DEFAULT_MAX_HASH_FILE_BYTES,
    DEFAULT_MAX_TOTAL_HASH_BYTES,
    ValidationError,
    snapshot_file_arguments,
)


def test_sudo_setup_private_network_registry_and_reexec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker_unit = tmp_path / "quartz-sudo-broker.service"
    web_unit = tmp_path / "quartz-sudo-web.service"
    monkeypatch.setattr(sudo_setup, "BROKER_UNIT", broker_unit)
    monkeypatch.setattr(sudo_setup, "WEB_UNIT", web_unit)
    sudo_setup._write_systemd_units("/usr/bin/python3", "sudobroker", "sudobroker")
    broker_text = broker_unit.read_text(encoding="utf-8")
    assert "PrivateNetwork=yes" in broker_text
    assert "sudo broker" in broker_text

    pw_file = tmp_path / "reg.password"
    pw_file.write_text("reg-secret\n", encoding="utf-8")
    cfg_dir = tmp_path / ".quartz" / "channels"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "version": 1,
                "default": "email",
                "channels": {
                    "email": {
                        "kind": "email",
                        "inbox": "reg@example.internal",
                        "jmap_url": "https://host.tail999.ts.net",
                        "password_file": str(pw_file),
                        "allow_senders": ["owner@example.internal"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    detected = sudo_setup._detect_existing_email_channel(tmp_path)
    assert detected is not None
    assert detected["from_addr"] == "reg@example.internal"
    assert detected["to_addr"] == "owner@example.internal"
    assert detected["password"] == "reg-secret"

    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("QUARTZ_SUDO_NO_REEXEC", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sudo_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sudo_cli.sys.stdout, "isatty", lambda: True)
    with (
        patch("shutil.which", return_value="/usr/bin/sudo"),
        patch("os.execvp", side_effect=lambda cmd, argv: exec_calls.append((cmd, list(argv)))),
    ):
        sudo_cli._maybe_reexec_with_sudo("setup", ["setup", "--port", "9443"])
        monkeypatch.setenv("QUARTZ_SUDO_NO_REEXEC", "1")
        sudo_cli._maybe_reexec_with_sudo("setup", ["setup"])
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == "sudo"
    assert "PYTHONDONTWRITEBYTECODE=1" in exec_calls[0][1]
    assert exec_calls[0][1][-3:] == ["setup", "--port", "9443"]


def test_macos_launchd_plists_and_email_autodetect(tmp_path: Path) -> None:
    broker_p = plistlib.loads(sudo_setup.render_launchd_broker_plist("/usr/local/bin/quartz-go"))
    assert broker_p["Label"] == "com.quartz.sudo.broker"
    assert broker_p["UserName"] == "root"
    assert broker_p["ProgramArguments"][:3] == ["/usr/local/bin/quartz-go", "sudo", "broker"]

    web_p = plistlib.loads(sudo_setup.render_launchd_web_plist("/usr/local/bin/quartz-go", "_www"))
    assert web_p["Label"] == "com.quartz.sudo.web"
    assert web_p["UserName"] == "_www"
    assert web_p["ProgramArguments"][:3] == ["/usr/local/bin/quartz-go", "sudo", "web"]

    pw_file = tmp_path / "jmap.password"
    pw_file.write_text("mac-jmap-secret\n", encoding="utf-8")
    la_dir = tmp_path / "Library/LaunchAgents"
    la_dir.mkdir(parents=True)
    (la_dir / "com.quartz.channel.email.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.quartz.channel.email",
                "ProgramArguments": [
                    "/usr/local/bin/quartz-go",
                    "channel",
                    "email",
                    "--transport",
                    "jmap",
                    "--inbox",
                    "macmini@example.internal",
                    "--jmap-url",
                    "https://laptop.tail999.ts.net",
                    "--password-file",
                    str(pw_file),
                    "--allow",
                    "user@example.internal",
                ],
            }
        )
    )
    detected = sudo_setup._detect_existing_email_channel(tmp_path)
    assert detected is not None
    assert detected["from_addr"] == "macmini@example.internal"
    assert detected["to_addr"] == "user@example.internal"
    assert detected["jmap_url"] == "https://laptop.tail999.ts.net"
    assert detected["password"] == "mac-jmap-secret"


def test_snapshot_file_arguments_256m_default_and_total_cap(tmp_path: Path) -> None:
    assert DEFAULT_MAX_HASH_FILE_BYTES == 256 * 1024 * 1024
    assert DEFAULT_MAX_TOTAL_HASH_BYTES == 512 * 1024 * 1024

    f1 = tmp_path / "a.bin"
    f2 = tmp_path / "b.bin"
    f1.write_bytes(b"a" * 100)
    f2.write_bytes(b"b" * 100)

    snaps = snapshot_file_arguments(["/usr/bin/install", str(f1), str(f2)], max_file_bytes=120, max_total_bytes=250)
    assert set(snaps.keys()) == {str(f1), str(f2)}

    with pytest.raises(ValidationError, match="exceeds 50 bytes"):
        snapshot_file_arguments(["/usr/bin/install", str(f1)], max_file_bytes=50)

    with pytest.raises(ValidationError, match="Total non-root file arguments exceed 150 bytes"):
        snapshot_file_arguments(["/usr/bin/install", str(f1), str(f2)], max_file_bytes=120, max_total_bytes=150)


def test_sudo_cli_restart_subcommand(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    parsed = sudo_cli._build_parser().parse_args(["restart"])
    assert parsed.action == "restart"
    assert "restart" in sudo_cli._ROOT_ACTIONS

    monkeypatch.setattr(sudo_setup, "IS_MACOS", False)
    monkeypatch.setattr(sudo_setup, "_require_root", lambda _action: None)

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(sudo_setup.subprocess, "run", side_effect=_fake_run):
        with pytest.raises(SystemExit) as exc_info:
            sudo_cli._handle_sudo_cli(["restart"])
        assert exc_info.value.code == 0

    out = capsys.readouterr().out
    assert "[OK] Restarted quartz-sudo-broker.service" in out
    assert "[OK] Restarted quartz-sudo-web.service" in out
    assert ["systemctl", "daemon-reload"] in calls
    assert ["systemctl", "restart", "quartz-sudo-broker.service"] in calls
    assert ["systemctl", "restart", "quartz-sudo-web.service"] in calls

    def _fake_missing(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "not found")

    with patch.object(sudo_setup.subprocess, "run", side_effect=_fake_missing):
        assert sudo_setup.run_restart() == 1
    assert "no quartz-sudo systemd units are installed" in capsys.readouterr().err
