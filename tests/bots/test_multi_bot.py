"""Tests for BotRegistry multi-bot storage, migration, uniqueness, and routing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quartz.bots import BotRegistry, BotScheduleStore


def test_bot_registry_migrates_legacy_bot_dir(tmp_path: Path) -> None:
    legacy = tmp_path / "bot"
    legacy.mkdir()
    (legacy / "config.json").write_text(
        json.dumps({"name": "Jarvis", "model": "gpt-5", "rich_ui": False}),
        encoding="utf-8",
    )
    (legacy / "AGENTS.md").write_text("# Custom Jarvis\n", encoding="utf-8")
    BotScheduleStore(legacy).create(
        name="Morning",
        schedule_text="daily at 9am",
        prompt="Summarize inbox",
    )

    bots_dir = tmp_path / "bots"
    reg = BotRegistry(bots_dir=bots_dir, legacy_dir=legacy)
    bots = reg.list_bots()

    assert len(bots) == 1
    store, cfg = bots[0]
    assert store.bot_id == "default"
    assert cfg.id == "default"
    assert cfg.name == "Jarvis"
    assert cfg.model == "gpt-5"
    assert cfg.rich_ui is False
    assert store.read_agents() == "# Custom Jarvis\n"
    assert len(BotScheduleStore(store.root).list_schedules()) == 1


def test_bot_registry_create_unique_names_and_delete(tmp_path: Path) -> None:
    reg = BotRegistry(bots_dir=tmp_path / "bots", legacy_dir=tmp_path / "bot")
    initial = reg.list_bots()
    assert len(initial) == 1
    assert initial[0][1].name == "Imu"

    _, research = reg.create_bot(name="Research", agents_md="# Researcher\n")
    assert research.name == "Research"
    assert research.id == "research"

    with pytest.raises(ValueError, match="already exists"):
        reg.create_bot(name="research")

    with pytest.raises(ValueError, match="already exists"):
        reg.validate_unique_name("IMU", exclude_bot_id=research.id)

    assert len(reg.list_bots()) == 2
    assert reg.delete_bot(research.id) is True
    assert reg.get_bot(research.id) is None
    # Deleted bot stays deleted and does not resurrect.
    assert len(reg.list_bots()) == 1


def test_bot_registry_find_bot_for_turn_routes_by_session_or_mention(tmp_path: Path) -> None:
    reg = BotRegistry(bots_dir=tmp_path / "bots", legacy_dir=tmp_path / "bot")
    s1, c1 = reg.list_bots()[0]
    c1.session_id = "sess-imu"
    s1.save_config(c1)

    s2, c2 = reg.create_bot(name="Reviewer")
    c2.session_id = "sess-rev"
    s2.save_config(c2)

    match_sid = reg.find_bot_for_turn("sess-rev", "hello")
    assert match_sid is not None and match_sid[1].name == "Reviewer"

    match_mention = reg.find_bot_for_turn("sess-normal", "Hey @reviewer check this")
    assert match_mention is not None and match_mention[1].name == "Reviewer"

    assert reg.find_bot_for_turn("sess-normal", "no mention here") is None
