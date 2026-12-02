"""Tests for GroupTurnCoordinator, @mention parsing, and loop guards."""

from pathlib import Path

import pytest

from quartz.bots import BotGroupStore, BotIdentity, BotSpec, BotStore
from quartz.bots.group_engine import (
    GroupTurnCoordinator,
    extract_group_mentions,
)


def _make_bot(store: BotStore, bot_id: str, name: str) -> BotSpec:
    return store.create_bot(
        BotSpec(id=bot_id, name=name, identity=BotIdentity(goal=f"Be {name}"))
    )


def test_extract_group_mentions_ignores_code_and_self() -> None:
    text = "Hey @devon check `@alex` and ```\n@alex\n``` then ask @mina and @devon"
    found = extract_group_mentions(text, ["mina", "devon", "alex"], exclude_bot_id="mina")
    assert found == ["devon"]


@pytest.mark.asyncio
async def test_group_handoff_and_max_turn_cap(tmp_path: Path) -> None:
    bot_store = BotStore(tmp_path)
    _make_bot(bot_store, "mina", "Mina")
    _make_bot(bot_store, "devon", "Devon")
    group_store = BotGroupStore(bot_store.db)
    grp = group_store.create_group("Team", ["mina", "devon"], max_bot_turns=3)

    events: list[dict] = []

    async def fake_turn(bot: BotSpec, _group, _prompt: str) -> str:
        # Ping-pong handoffs to verify max_bot_turns=3 stops the loop
        if bot.id == "mina":
            return "Mina done. @devon your turn."
        return "Devon done. @mina check this."

    coord = GroupTurnCoordinator(
        bot_store,
        group_store,
        execute_bot_turn=fake_turn,
        on_event=events.append,
    )
    await coord.handle_user_message(grp.group_id, "Start @mina")
    await coord.wait_for_room(grp.group_id)

    msgs = group_store.list_messages(grp.group_id)
    assert [m.sender_id for m in msgs] == ["user", "mina", "devon", "mina"]
    assert any(e.get("type") == "group_status" and e.get("limitReached") for e in events)


@pytest.mark.asyncio
async def test_pause_group_stops_queued_handoffs(tmp_path: Path) -> None:
    bot_store = BotStore(tmp_path)
    _make_bot(bot_store, "mina", "Mina")
    _make_bot(bot_store, "devon", "Devon")
    group_store = BotGroupStore(bot_store.db)
    grp = group_store.create_group("Team", ["mina", "devon"], max_bot_turns=4)

    coord_holder: list[GroupTurnCoordinator] = []

    async def fake_turn(bot: BotSpec, _group, _prompt: str) -> str:
        if bot.id == "mina":
            await coord_holder[0].pause_group(grp.group_id)
            return "Mina paused @devon"
        return "Should not run"

    coord = GroupTurnCoordinator(bot_store, group_store, execute_bot_turn=fake_turn)
    coord_holder.append(coord)

    await coord.handle_user_message(grp.group_id, "Go @mina")
    await coord.wait_for_room(grp.group_id)

    msgs = group_store.list_messages(grp.group_id)
    assert [m.sender_id for m in msgs] == ["user", "mina"]
