"""Tests for local `!command` shell execution and secure `SUDO_ASKPASS` bridge."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
from pathlib import Path

import pytest

from quartz.core.shell_command import (
    SudoAskpassBridge,
    command_uses_sudo,
    parse_shell_command,
    prepare_sudo_command,
    run_shell_command,
)


def test_parse_shell_command() -> None:
    assert parse_shell_command("!ls") == "ls"
    assert parse_shell_command("  !  git status  ") == "git status"
    assert parse_shell_command("!") == ""
    assert parse_shell_command("ls") is None
    assert parse_shell_command("/help") is None
    assert parse_shell_command("") is None


@pytest.mark.parametrize(
    ("cmd", "expected_rewritten", "expected_sudo"),
    [
        ("ls -la", "ls -la", False),
        ("sudo reboot", "sudo -A reboot", True),
        ("sudo -u root ls -la", "sudo -A -u root ls -la", True),
        ("FOO=1 BAR=2 sudo systemctl status", "FOO=1 BAR=2 sudo -A systemctl status", True),
        ("echo hi | sudo tee /tmp/x", "echo hi | sudo -A tee /tmp/x", True),
        ("sudo -k && sudo reboot", "sudo -A -k && sudo -A reboot", True),
        ("time sudo ls", "time sudo -A ls", True),
        ('echo "sudo reboot"', 'echo "sudo reboot"', False),
        ("echo 'a && sudo b'", "echo 'a && sudo b'", False),
        ("grep sudo /etc/hosts", "grep sudo /etc/hosts", False),
        ("sudo -n true", "sudo -n true", False),
        ("sudo -S ls", "sudo -S ls", False),
        ("sudo -A ls", "sudo -A ls", False),
        ("sudo -E -n ls", "sudo -E -n ls", False),
        ("sudo --non-interactive ls", "sudo --non-interactive ls", False),
    ],
)
def test_prepare_sudo_command(cmd: str, expected_rewritten: str, expected_sudo: bool) -> None:
    rewritten, uses = prepare_sudo_command(cmd)
    assert rewritten == expected_rewritten
    assert uses is expected_sudo
    assert command_uses_sudo(cmd) is expected_sudo


@pytest.mark.asyncio
async def test_run_shell_command_basic_and_cwd(tmp_path: Path) -> None:
    (tmp_path / "marker.txt").write_text("ok", encoding="utf-8")
    res = await run_shell_command("ls marker.txt", cwd=tmp_path)
    assert res.returncode == 0
    assert res.stdout.strip() == "marker.txt"
    assert res.stderr == ""


@pytest.mark.asyncio
async def test_run_shell_command_nonzero_and_stderr(tmp_path: Path) -> None:
    res = await run_shell_command("echo err >&2; exit 7", cwd=tmp_path)
    assert res.returncode == 7
    assert "err" in res.stderr


@pytest.mark.asyncio
async def test_run_shell_command_truncates_large_output(tmp_path: Path) -> None:
    cmd = f"{sys.executable} -c \"print('x' * 5000)\""
    res = await run_shell_command(cmd, cwd=tmp_path, max_output_bytes=200)
    assert res.returncode == 0
    assert "[output truncated]" in res.stdout
    assert len(res.stdout) < 400


@pytest.mark.asyncio
async def test_run_shell_command_cancellation_terminates_process(tmp_path: Path) -> None:
    task = asyncio.create_task(run_shell_command(f"{sys.executable} -c \"import time; time.sleep(30)\"", cwd=tmp_path))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
@pytest.mark.asyncio
async def test_sudo_askpass_bridge_permissions_and_roundtrip() -> None:
    seen_prompts: list[tuple[str, int]] = []

    async def provider(prompt: str, attempt: int) -> str | None:
        seen_prompts.append((prompt, attempt))
        return "  s3cr3t pass  "

    async with SudoAskpassBridge(provider) as script_path:
        tmpdir = os.path.dirname(script_path)
        sock_path = os.path.join(tmpdir, "askpass.sock")
        assert stat.S_IMODE(os.stat(tmpdir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(script_path).st_mode) == 0o700

        proc = await asyncio.create_subprocess_exec(
            script_path,
            "[sudo] password for alice:",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        assert proc.returncode == 0
        assert err == b""
        assert out.decode("utf-8") == "  s3cr3t pass  \n"
        assert seen_prompts == [("[sudo] password for alice:", 1)]

        # Invalid token over the socket is rejected without calling provider.
        reader, writer = await asyncio.open_unix_connection(sock_path)
        writer.write((json.dumps({"token": "wrong", "prompt": "hack"}) + "\n").encode("utf-8"))
        await writer.drain()
        reply = await reader.readline()
        writer.close()
        await writer.wait_closed()
        assert reply == b""
        assert len(seen_prompts) == 1

    # Temp dir and socket are removed on exit.
    assert not os.path.exists(tmpdir)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
@pytest.mark.asyncio
async def test_sudo_askpass_bridge_cancel_exits_nonzero() -> None:
    async def provider(_prompt: str, _attempt: int) -> str | None:
        return None

    async with SudoAskpassBridge(provider) as script_path:
        proc = await asyncio.create_subprocess_exec(
            script_path,
            "[sudo] password:",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await proc.communicate()
        assert proc.returncode != 0
        assert out == b""


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
@pytest.mark.asyncio
async def test_run_shell_command_sudo_uses_askpass_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fake `sudo` binary verifies `-A` is injected and SUDO_ASKPASS delivers the password."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        'if [ "$1" != "-A" ]; then echo "missing -A" >&2; exit 2; fi\n'
        'if [ -z "$SUDO_ASKPASS" ]; then echo "missing SUDO_ASKPASS" >&2; exit 3; fi\n'
        'PW=$("$SUDO_ASKPASS" "[sudo] password for testuser:")\n'
        'if [ $? -ne 0 ]; then echo "cancelled" >&2; exit 1; fi\n'
        'if [ "$PW" = "top-secret" ]; then echo "AUTH_OK $2"; exit 0; fi\n'
        'echo "AUTH_FAIL" >&2; exit 1\n',
        encoding="utf-8",
    )
    os.chmod(fake_sudo, 0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    calls: list[tuple[str, int]] = []

    async def provider(prompt: str, attempt: int) -> str | None:
        calls.append((prompt, attempt))
        return "top-secret"

    res = await run_shell_command("sudo reboot", cwd=tmp_path, password_provider=provider)
    assert res.returncode == 0
    assert res.stdout.strip() == "AUTH_OK reboot"
    assert calls == [("[sudo] password for testuser:", 1)]
