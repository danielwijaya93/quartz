"""Tests for BotStore, mention matching, and bot sandbox/prompt helpers."""

from __future__ import annotations

from pathlib import Path

from quartz.bots import (
    DEFAULT_BOT_NAME,
    BotConfig,
    BotStore,
    build_bot_sandbox_config,
    format_bot_prompt_section,
    is_bot_mention,
)
from quartz.kernel.sandbox import SandboxConfig, build_bwrap_command


def test_bot_store_initializes_defaults(tmp_path: Path) -> None:
    store = BotStore(tmp_path / "bot")
    cfg = store.load_config()
    assert cfg.name == DEFAULT_BOT_NAME
    assert store.agents_path.is_file()
    assert store.index_path.is_file()
    assert store.memory_path.is_file()
    assert store.config_path.is_file()


def test_bot_store_roundtrip_and_edits(tmp_path: Path) -> None:
    store = BotStore(tmp_path / "bot")
    saved = store.save_config(
        BotConfig(
            name="Imu",
            provider="google",
            model="gemini-2.5-flash",
            effort="medium",
            rich_ui=False,
            push_notifications=False,
            allowed_mcps=["exa"],
            allowed_skills=["skill-a"],
            session_id="sess-123",
        )
    )
    assert saved.name == "Imu"
    loaded = store.load_config()
    assert loaded.provider == "google"
    assert loaded.model == "gemini-2.5-flash"
    assert loaded.rich_ui is False
    assert loaded.push_notifications is False
    assert loaded.allowed_mcps == ["exa"]
    assert loaded.allowed_skills == ["skill-a"]
    assert loaded.session_id == "sess-123"

    store.write_agents("# Custom rules")
    store.write_index("- 2026-04-20 | [session: s1] | Watchlist setup")
    store.write_memory("- Likes concise replies")
    assert store.read_agents() == "# Custom rules"
    assert store.read_index() == "- 2026-04-20 | [session: s1] | Watchlist setup"
    assert store.read_memory() == "- Likes concise replies"


def test_is_bot_mention() -> None:
    assert is_bot_mention("@Imu check my tasks", "Imu")
    assert is_bot_mention("hey @imu!", "Imu")
    assert is_bot_mention("please help @IMU", "Imu")
    assert not is_bot_mention("email me at foo@imu.com", "Imu")
    assert not is_bot_mention("@imu_other hello", "Imu")
    assert not is_bot_mention("hello imu", "Imu")


def test_bot_prompt_and_sandbox_allow_rw(tmp_path: Path) -> None:
    home = tmp_path / "home"
    bot_dir = home / ".quartz" / "bot"
    store = BotStore(bot_dir)
    cfg = store.load_config()
    store.write_agents("Always be brief.")
    store.write_index("- 2026-04-20 | [session: s_abc] | Tailscale setup")
    store.write_memory("User timezone: SGT")

    section = format_bot_prompt_section(store, cfg)
    assert "Bot Mode (Imu)" in section
    assert "Always be brief." in section
    assert "search_history(" in section
    assert "read_session(" in section
    assert "Tailscale setup" in section
    assert str(store.index_path) in section
    assert "User timezone: SGT" in section

    sb = build_bot_sandbox_config(SandboxConfig(enabled=True), store, cfg)
    assert str(store.agents_path) in sb.allow_ro_paths
    assert str(store.memory_path) in sb.allow_ro_paths
    assert str(store.index_path) in sb.allow_rw_paths

    cmd = build_bwrap_command(
        ["python3", "-c", "pass"],
        tmp_path / "proj",
        sb,
        home=home,
        bwrap_bin="bwrap",
    )
    # INDEX.md should be bound rw (--bind), AGENTS.md & MEMORY.md ro (--ro-bind)
    joined = " ".join(cmd)
    assert f"--bind {store.index_path.resolve()} {store.index_path.resolve()}" in joined
    assert f"--ro-bind {store.agents_path.resolve()} {store.agents_path.resolve()}" in joined
    assert f"--ro-bind {store.memory_path.resolve()} {store.memory_path.resolve()}" in joined
