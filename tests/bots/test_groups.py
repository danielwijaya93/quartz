"""Tests for BotProfile and BotGroupStore."""

from pathlib import Path

import pytest

from quartz.bots import (
    BotGroupStore,
    BotIdentity,
    BotProfile,
    BotSpec,
    BotStore,
    BotValidationError,
)


def _make_bot(store: BotStore, bot_id: str, name: str) -> BotSpec:
    return store.create_bot(
        BotSpec(
            id=bot_id,
            name=name,
            identity=BotIdentity(goal=f"Help with {name}"),
            profile=BotProfile(avatar="sparkles", color="#10b981", bio=f"{name} bio"),
        )
    )


def test_bot_profile_defaults_and_roundtrip(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    created = _make_bot(store, "mina", "Mina")
    loaded = store.get_bot("mina")
    assert loaded is not None
    assert loaded.profile.avatar == "sparkles"
    assert loaded.profile.color == "#10b981"
    assert loaded.profile.bio == "Mina bio"
    assert created.to_dict()["profile"]["avatar"] == "sparkles"

    legacy = BotSpec.from_dict({"id": "legacy", "name": "Legacy", "identity": {"goal": "Run"}})
    assert legacy.profile == BotProfile(avatar="bot", color="#6366f1", bio="")


def test_group_crud_and_validation(tmp_path: Path) -> None:
    bot_store = BotStore(tmp_path)
    _make_bot(bot_store, "mina", "Mina")
    _make_bot(bot_store, "devon", "Devon")
    _make_bot(bot_store, "alex", "Alex")

    groups = BotGroupStore(bot_store.db)
    with pytest.raises(BotValidationError):
        groups.create_group("Solo", ["mina"])
    with pytest.raises(BotValidationError):
        groups.create_group("Dup", ["mina", "mina"])
    with pytest.raises(BotValidationError):
        groups.create_group("Ghost", ["mina", "unknown-bot"])

    grp = groups.create_group("Launch Team", ["mina", "devon"])
    assert grp.name == "Launch Team"
    assert grp.bot_ids == ["mina", "devon"]
    assert grp.max_bot_turns == 4

    updated = groups.update_group(grp.group_id, name="Core Team", bot_ids=["mina", "alex"], paused=True)
    assert updated.name == "Core Team"
    assert updated.bot_ids == ["mina", "alex"]
    assert updated.paused is True

    assert len(groups.list_groups()) == 1
    assert groups.delete_group(grp.group_id) is True
    assert groups.get_group(grp.group_id) is None


def test_group_messages_and_turn_counters(tmp_path: Path) -> None:
    bot_store = BotStore(tmp_path)
    _make_bot(bot_store, "mina", "Mina")
    _make_bot(bot_store, "devon", "Devon")
    groups = BotGroupStore(bot_store.db)
    grp = groups.create_group("Room", ["mina", "devon"])

    m1 = groups.add_message(grp.group_id, "user", "user", "Plan release")
    m2 = groups.add_message(grp.group_id, "bot", "mina", "Drafted plan @devon", mentions=["devon"])
    m3 = groups.add_message(grp.group_id, "bot", "devon", "Checked repo", reply_to_id=m2.id)

    grp_after_bots = groups.get_group(grp.group_id)
    assert grp_after_bots is not None
    assert grp_after_bots.consecutive_bot_turns == 2
    assert groups.get_last_seen_message_id(grp.group_id, "mina") == m2.id
    assert groups.get_last_seen_message_id(grp.group_id, "devon") == m3.id

    # User message resets consecutive_bot_turns
    m4 = groups.add_message(grp.group_id, "user", "user", "Looks good")
    grp_after_user = groups.get_group(grp.group_id)
    assert grp_after_user is not None
    assert grp_after_user.consecutive_bot_turns == 0

    delta = groups.list_messages(grp.group_id, after_id=m1.id)
    assert [m.id for m in delta] == [m2.id, m3.id, m4.id]
