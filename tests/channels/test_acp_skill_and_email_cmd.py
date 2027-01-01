"""Tests for ACP-direct skill generation (`setup_acp_skill.py`), `/email`, and prompt hint."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quartz.channels.setup_acp_skill import install_acp_skill, render_acp_skill_markdown
from quartz.core.commands import COMMAND_REGISTRY
from quartz.core.prompt import _has_email_channel_configured, build_system_prompt
from quartz.tui.command_modals import _terminal_email


def test_render_acp_skill_mailbox_proxy_and_conditional_sudo() -> None:
    md_no_sudo = render_acp_skill_markdown(
        inbox="agy@example.com",
        recipient="me@example.com",
        state_db=Path("/tmp/agy-state.db"),
        transport="mailbox-proxy",
        proxy_socket=Path("/run/quartz-mail-agy/agy.sock"),
        unit_name="quartz-channel-agy.service",
        send_bin="quartz-go",
        include_sudo=False,
    )
    assert "name: quartz-acp" in md_no_sudo
    assert "agy@example.com" in md_no_sudo
    assert "me@example.com" in md_no_sudo
    assert "--transport mailbox-proxy" in md_no_sudo
    assert "--proxy-socket /run/quartz-mail-agy/agy.sock" in md_no_sudo
    assert '--session-id "<current-conversation-id>"' in md_no_sudo
    assert "--attach /path/to/file" in md_no_sudo
    assert "quartz sudo req" not in md_no_sudo

    md_sudo = render_acp_skill_markdown(
        inbox="agy@example.com",
        recipient="me@example.com",
        state_db=Path("/tmp/agy-state.db"),
        transport="jmap",
        jmap_url="https://host.example.ts.net",
        password_file=Path("/tmp/jmap.password"),
        include_sudo=True,
    )
    assert "--transport jmap" in md_sudo
    assert "--jmap-url https://host.example.ts.net" in md_sudo
    assert "--password-file /tmp/jmap.password" in md_sudo
    assert "sudo req --reason" in md_sudo


def test_install_acp_skill_writes_only_target_skill(tmp_path: Path) -> None:
    other = tmp_path / "other-skill" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("keep me\n", encoding="utf-8")

    skill_path = install_acp_skill(
        inbox="agy@example.com",
        recipient="me@example.com",
        state_db=tmp_path / "agy-state.db",
        transport="mailbox-proxy",
        proxy_socket=tmp_path / "agy.sock",
        include_sudo=False,
        skill_dir=tmp_path / "quartz-acp",
    )
    assert skill_path == tmp_path / "quartz-acp" / "SKILL.md"
    assert skill_path.is_file()
    assert other.read_text(encoding="utf-8") == "keep me\n"


def test_prompt_email_handoff_hint_is_conditional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / ".quartz" / "channels"
    cfg_file = cfg_dir / "config.json"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert _has_email_channel_configured() is False
    prompt_without = build_system_prompt(cwd=tmp_path, skills_dir=tmp_path / "no-skills")
    assert "Email handoff (on request)" not in prompt_without

    cfg_dir.mkdir(parents=True)
    cfg_file.write_text(
        json.dumps(
            {
                "version": 1,
                "default": "email",
                "channels": {
                    "email": {
                        "kind": "email",
                        "inbox": "quartz@example.com",
                        "acp_direct": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert _has_email_channel_configured() is True
    prompt_with = build_system_prompt(cwd=tmp_path, skills_dir=tmp_path / "no-skills")
    assert "Email handoff (on request)" in prompt_with
    assert "--bind-current-session" in prompt_with

    # Channel mode already has its own section and should not get the terminal handoff hint.
    prompt_channel = build_system_prompt(cwd=tmp_path, skills_dir=tmp_path / "no-skills", channel=True)
    assert "Email handoff (on request)" not in prompt_channel


@pytest.mark.asyncio
async def test_email_slash_command_registered_and_handles_failure() -> None:
    cmd = COMMAND_REGISTRY.get("/email")
    assert cmd is not None
    assert cmd.immediate is False
    assert cmd.handler is None

    rt = MagicMock()
    rt.active_session.id = "sess-123"
    rt.active_session.name = "Debug"
    fake_proc = MagicMock(returncode=2)
    fake_proc.communicate = AsyncMock(return_value=(b"", b"--inbox is required"))
    printed: list[str] = []
    with (
        patch("shutil.which", return_value="/usr/local/bin/quartz"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)),
        patch("quartz.tui.command_modals.console_print", side_effect=printed.append),
    ):
        await _terminal_email(rt, "")
    assert any("Failed to send handoff email" in line and "--inbox is required" in line for line in printed)


@pytest.mark.asyncio
async def test_email_slash_command_sends_and_binds_session() -> None:
    rt = MagicMock()
    rt.active_session.id = "sess-abc"
    rt.active_session.name = "Feature work"
    fake_proc = MagicMock(returncode=0)
    fake_proc.communicate = AsyncMock(
        return_value=(b"Sent thread=thr-1 message=m1 to=me@example.com session=sess-abc\n", b"")
    )
    printed: list[str] = []
    with (
        patch("shutil.which", return_value="/usr/local/bin/quartz"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as exec_mock,
        patch("quartz.tui.command_modals.console_print", side_effect=printed.append),
    ):
        await _terminal_email(rt, "Custom topic")

    exec_mock.assert_awaited_once()
    argv = exec_mock.call_args.args
    assert argv[:4] == ("/usr/local/bin/quartz", "channel", "send", "--subject")
    assert "Custom topic" in argv
    assert "--session-id" in argv and "sess-abc" in argv
    assert any("thr-1" in line and "sess-abc" in line for line in printed)
