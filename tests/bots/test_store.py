"""Unit tests for BotStore, snapshots, capped memory, threads, and BotSecretStore."""

from __future__ import annotations

from pathlib import Path

import pytest

from quartz.bots.models import (
    MAX_MEMORY_CHARS,
    BotIdentity,
    BotSpec,
    BotValidationError,
    BotWakeupRun,
)
from quartz.bots.store import BotSecretStore, BotStore, scrub_telegram_tokens
from quartz.storage.db import QuartzDB


def _make_spec(bot_id: str = "alpha") -> BotSpec:
    return BotSpec(
        id=bot_id,
        name="Alpha Bot",
        identity=BotIdentity(goal="Help with tasks"),
    )


def test_bot_store_crud_snapshots_and_rollback(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    store = BotStore(db)

    created = store.create_bot(_make_spec("alpha"), memory_md="- Project A")
    assert created.id == "alpha"
    assert len(store.list_bots()) == 1

    snaps = store.list_snapshots("alpha")
    assert len(snaps) == 1
    first_snap_id = snaps[0].id

    # Update bot and memory -> creates new snapshots
    created.name = "Alpha v2"
    store.update_bot(created, actor="user", reason="rename")
    store.update_memory("alpha", "- Project A\n- Project B", actor="bot:alpha")
    assert len(store.list_snapshots("alpha")) == 3

    # Rollback to initial snapshot
    rolled = store.rollback_snapshot("alpha", first_snap_id)
    assert rolled.name == "Alpha Bot"
    assert store.get_memory("alpha") == "- Project A"

    # Pause & delete
    paused = store.set_enabled("alpha", False)
    assert paused.enabled is False
    assert store.delete_bot("alpha") is True
    assert store.get_bot("alpha") is None
    db.close()


def test_memory_cap_enforced(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    store = BotStore(db)
    store.create_bot(_make_spec("mem-bot"))

    with pytest.raises(BotValidationError):
        store.update_memory("mem-bot", "x" * (MAX_MEMORY_CHARS + 1))
    db.close()


def test_thread_mapping_and_wakeup_runs(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    store = BotStore(db)
    store.create_bot(_make_spec("thread-bot"))

    assert store.get_thread_session("thread-bot", "telegram", "chat:99") is None
    store.set_thread_session("thread-bot", "telegram", "chat:99", "sess-123")
    assert store.get_thread_session("thread-bot", "telegram", "chat:99") == "sess-123"

    store.record_wakeup_run(
        BotWakeupRun(
            run_id="run-1",
            bot_id="thread-bot",
            source="telegram",
            sender="99",
            trust_level="owner",
            status="completed",
            summary="Replied to user",
            created_at=100.0,
            finished_at=102.0,
        )
    )
    runs = store.list_wakeup_runs("thread-bot")
    assert len(runs) == 1
    assert runs[0].run_id == "run-1"
    db.close()


def test_bot_secret_store_isolated_from_snapshots(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    store = BotStore(db)
    secrets = BotSecretStore(db)

    store.create_bot(_make_spec("tg-bot"))
    secrets.set_secret("tg-bot", "telegram_token", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    assert secrets.has_secret("tg-bot", "telegram_token") is True
    assert secrets.list_secret_names("tg-bot") == ["telegram_token"]
    assert BotSecretStore.mask_value(secrets.get_secret("tg-bot", "telegram_token")) == "1234...ew11"

    # Token is never inside BotSpec or snapshots
    snaps = store.list_snapshots("tg-bot")
    assert "123456:ABC" not in snaps[0].spec_json

    # Scrubbing helper removes tokens from error URLs
    err = "HTTPError: https://api.telegram.org/bot123456:ABC-DEF_xyz/getUpdates failed"
    assert scrub_telegram_tokens(err) == "HTTPError: https://api.telegram.org/bot<REDACTED>/getUpdates failed"

    # Deleting bot cleans up secrets too
    store.delete_bot("tg-bot")
    assert secrets.get_secret("tg-bot", "telegram_token") is None
    db.close()
