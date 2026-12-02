"""Unit tests for Telegram per_bot long-polling adapter and inline keyboard approvals."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.bots.approvals import ApprovalBroker
from quartz.bots.channels import ChannelAdapter
from quartz.bots.models import (
    BotIdentity,
    BotSpec,
    TelegramChannelConfig,
    WakeUpEvent,
    WakeUpsConfig,
)
from quartz.bots.store import BotSecretStore, BotStore
from quartz.storage.db import QuartzDB
from quartz.web.telegram_adapter import (
    TELEGRAM_TOKEN_SECRET_NAME,
    TelegramAdapterManager,
    TelegramAPIError,
    TelegramChannelAdapter,
    decode_approval_callback,
    encode_approval_callback,
)

TEST_TOKEN = "123456789:AAH_test_secret_token_XYZ987"


def _make_stores(tmp_path: Path) -> tuple[BotStore, BotSecretStore, ApprovalBroker]:
    db = QuartzDB(tmp_path / "test.db")
    return BotStore(db), BotSecretStore(db), ApprovalBroker(db)


def _create_telegram_bot(
    bot_store: BotStore,
    secret_store: BotSecretStore,
    *,
    bot_id: str = "tg-bot",
    enabled: bool = True,
    tg_enabled: bool = True,
    allowed_user_ids: list[int] | None = None,
    notify_chat_id: int | None = 555000,
    quiet_runs: bool = True,
    token: str | None = TEST_TOKEN,
) -> BotSpec:
    spec = BotSpec(
        id=bot_id,
        name=f"Bot {bot_id}",
        enabled=enabled,
        identity=BotIdentity(goal="Help with tasks"),
        wakeups=WakeUpsConfig(
            telegram=TelegramChannelConfig(
                enabled=tg_enabled,
                allowed_user_ids=[1001] if allowed_user_ids is None else allowed_user_ids,
                notify_chat_id=notify_chat_id,
            ),
            quiet_runs=quiet_runs,
        ),
    )
    bot_store.create_bot(spec)
    if token is not None:
        secret_store.set_secret(bot_id, TELEGRAM_TOKEN_SECRET_NAME, token)
    return spec


class _FakeTelegramTransport:
    """In-memory httpx2.MockTransport recording all Telegram Bot API calls."""

    def __init__(self, responder: Any = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._responder = responder
        self._next_msg_id = 100
        self.transport = httpx2.MockTransport(self._handle)

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        method = path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.calls.append((str(request.url), method, body))
        if self._responder is not None:
            result = self._responder(request, method, body)
            if isinstance(result, httpx2.Response):
                return result
            return httpx2.Response(200, json=result, request=request)
        if method == "getMe":
            return httpx2.Response(
                200,
                json={"ok": True, "result": {"id": 999001, "is_bot": True, "username": "quartz_helper_bot"}},
                request=request,
            )
        if method == "sendMessage":
            self._next_msg_id += 1
            return httpx2.Response(
                200,
                json={"ok": True, "result": {"message_id": self._next_msg_id, "chat": {"id": body["chat_id"]}}},
                request=request,
            )
        if method in ("answerCallbackQuery", "editMessageText"):
            return httpx2.Response(200, json={"ok": True, "result": True}, request=request)
        if method == "getUpdates":
            return httpx2.Response(200, json={"ok": True, "result": []}, request=request)
        return httpx2.Response(200, json={"ok": True, "result": {}}, request=request)


def test_channel_adapter_protocol_and_callback_codec(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store)
    adapter: ChannelAdapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker)
    assert adapter.channel_name == "telegram"

    encoded = encode_approval_callback("a" * 32, "always_allow")
    assert len(encoded.encode("utf-8")) <= 64
    assert decode_approval_callback(encoded) == ("a" * 32, "always_allow")
    assert decode_approval_callback("invalid:data") is None
    assert decode_approval_callback("appr:req1:bogus") is None


async def test_allowlist_silently_drops_unauthorized_senders(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[1001])
    fake = _FakeTelegramTransport()
    seen: list[WakeUpEvent] = []

    async def on_wakeup(ev: WakeUpEvent) -> str | None:
        seen.append(ev)
        return "should not send"

    adapter = TelegramChannelAdapter(
        "tg-bot",
        bot_store,
        secret_store,
        broker,
        on_wakeup=on_wakeup,
        transport=fake.transport,
    )
    try:
        # Unauthorized numeric user ID
        ev1 = await adapter.handle_update(
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "from": {"id": 9999, "is_bot": False},
                    "chat": {"id": 9999, "type": "private"},
                    "text": "hello unauthorized",
                },
            }
        )
        # Boolean user ID must not match integer 1
        ev2 = await adapter.handle_update(
            {
                "update_id": 2,
                "message": {
                    "message_id": 11,
                    "from": {"id": True, "is_bot": False},
                    "chat": {"id": 9999, "type": "private"},
                    "text": "hello bool",
                },
            }
        )
        assert ev1 is None
        assert ev2 is None
        assert seen == []
        assert fake.calls == []
        assert bot_store.get_thread_session("tg-bot", "telegram", "chat:9999") is None
    finally:
        await adapter.stop()


async def test_empty_allowlist_fails_closed(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[])
    fake = _FakeTelegramTransport()
    adapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker, transport=fake.transport)
    try:
        ev = await adapter.handle_update(
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "from": {"id": 1001},
                    "chat": {"id": 1001, "type": "private"},
                    "text": "hello",
                },
            }
        )
        assert ev is None
        assert fake.calls == []
    finally:
        await adapter.stop()


async def test_dm_always_wakes_and_group_requires_mention_or_reply(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[1001])
    fake = _FakeTelegramTransport()
    events: list[WakeUpEvent] = []

    async def on_wakeup(ev: WakeUpEvent) -> str | None:
        events.append(ev)
        return f"ack:{ev.payload}"

    adapter = TelegramChannelAdapter(
        "tg-bot",
        bot_store,
        secret_store,
        broker,
        on_wakeup=on_wakeup,
        transport=fake.transport,
        bot_username="quartz_helper_bot",
        bot_user_id=999001,
    )
    try:
        # 1. DM always wakes
        dm_ev = await adapter.handle_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 50,
                    "date": 1700000000,
                    "from": {"id": 1001},
                    "chat": {"id": 1001, "type": "private"},
                    "text": "status?",
                },
            }
        )
        assert dm_ev is not None
        assert dm_ev.source == "telegram"
        assert dm_ev.trust_level == "owner"
        assert dm_ev.sender == "telegram:1001"
        assert dm_ev.thread_key == "chat:1001"
        assert dm_ev.reply_to == "50"

        # 2. Group message without mention or reply is ignored
        grp_ignore = await adapter.handle_update(
            {
                "update_id": 11,
                "message": {
                    "message_id": 51,
                    "from": {"id": 1001},
                    "chat": {"id": -100777, "type": "supergroup"},
                    "text": "just chatting with team",
                },
            }
        )
        assert grp_ignore is None

        # 3. Group message with @mention wakes bot
        grp_mention = await adapter.handle_update(
            {
                "update_id": 12,
                "message": {
                    "message_id": 52,
                    "from": {"id": 1001},
                    "chat": {"id": -100777, "type": "supergroup"},
                    "text": "Hey @Quartz_Helper_Bot deploy now",
                    "entities": [{"type": "mention", "offset": 4, "length": 18}],
                },
            }
        )
        assert grp_mention is not None
        assert grp_mention.thread_key == "chat:-100777"

        # 4. Group message replying to another user is ignored
        grp_other_reply = await adapter.handle_update(
            {
                "update_id": 13,
                "message": {
                    "message_id": 53,
                    "from": {"id": 1001},
                    "chat": {"id": -100777, "type": "group"},
                    "text": "agreed",
                    "reply_to_message": {"message_id": 40, "from": {"id": 2002, "username": "alice"}},
                },
            }
        )
        assert grp_other_reply is None

        # 5. Group message replying to the bot wakes bot
        grp_bot_reply = await adapter.handle_update(
            {
                "update_id": 14,
                "message": {
                    "message_id": 54,
                    "from": {"id": 1001},
                    "chat": {"id": -100777, "type": "group"},
                    "text": "thanks, run tests too",
                    "reply_to_message": {"message_id": 41, "from": {"id": 999001, "username": "quartz_helper_bot"}},
                },
            }
        )
        assert grp_bot_reply is not None
        assert len(events) == 3

        # Verify sendMessage replies included reply_to_message_id
        send_calls = [body for _, method, body in fake.calls if method == "sendMessage"]
        assert len(send_calls) == 3
        assert send_calls[0]["chat_id"] == 1001
        assert send_calls[0]["reply_to_message_id"] == 50
        assert send_calls[1]["chat_id"] == -100777
        assert send_calls[1]["reply_to_message_id"] == 52
    finally:
        await adapter.stop()


async def test_thread_session_mapping_and_isolation(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, bot_id="bot-a", allowed_user_ids=[1001])
    _create_telegram_bot(bot_store, secret_store, bot_id="bot-b", allowed_user_ids=[1001])

    adapter_a = TelegramChannelAdapter("bot-a", bot_store, secret_store, broker)
    adapter_b = TelegramChannelAdapter("bot-b", bot_store, secret_store, broker)
    try:
        # Two messages in same chat for bot-a reuse one session
        await adapter_a.handle_update(
            {
                "update_id": 1,
                "message": {"message_id": 1, "from": {"id": 1001}, "chat": {"id": 42, "type": "private"}, "text": "hi"},
            }
        )
        sess_a_42_first = bot_store.get_thread_session("bot-a", "telegram", "chat:42")
        assert sess_a_42_first is not None

        await adapter_a.handle_update(
            {
                "update_id": 2,
                "message": {"message_id": 2, "from": {"id": 1001}, "chat": {"id": 42, "type": "private"}, "text": "again"},
            }
        )
        assert bot_store.get_thread_session("bot-a", "telegram", "chat:42") == sess_a_42_first

        # Different chat gets distinct session
        await adapter_a.handle_update(
            {
                "update_id": 3,
                "message": {"message_id": 3, "from": {"id": 1001}, "chat": {"id": 99, "type": "private"}, "text": "other"},
            }
        )
        sess_a_99 = bot_store.get_thread_session("bot-a", "telegram", "chat:99")
        assert sess_a_99 is not None
        assert sess_a_99 != sess_a_42_first

        # Different bot in same chat gets distinct session
        await adapter_b.handle_update(
            {
                "update_id": 1,
                "message": {"message_id": 1, "from": {"id": 1001}, "chat": {"id": 42, "type": "private"}, "text": "hi b"},
            }
        )
        sess_b_42 = bot_store.get_thread_session("bot-b", "telegram", "chat:42")
        assert sess_b_42 is not None
        assert sess_b_42 != sess_a_42_first
    finally:
        await adapter_a.stop()
        await adapter_b.stop()


async def test_notify_target_and_quiet_noop_suppression(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, notify_chat_id=555000, quiet_runs=True)
    fake = _FakeTelegramTransport()
    adapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker, transport=fake.transport)
    try:
        # Quiet NO_OP is suppressed
        assert await adapter.send_notification("NO_OP") is False
        assert await adapter.send_notification("  NO_OP\n") is False
        assert fake.calls == []

        # Real alert is sent to notify_chat_id
        assert await adapter.send_notification("Build failed on main") is True
        assert len(fake.calls) == 1
        assert fake.calls[0][1] == "sendMessage"
        assert fake.calls[0][2]["chat_id"] == 555000
        assert fake.calls[0][2]["text"] == "Build failed on main"

        # When quiet_runs=False, NO_OP is not suppressed
        assert await adapter.send_notification("NO_OP", quiet_runs=False) is True
        assert len(fake.calls) == 2

        # When notify_chat_id is None, returns False without HTTP call
        spec = bot_store.get_bot("tg-bot")
        assert spec is not None
        spec.wakeups.telegram.notify_chat_id = None
        bot_store.update_bot(spec)
        assert await adapter.send_notification("Another alert") is False
        assert len(fake.calls) == 2
    finally:
        await adapter.stop()


async def test_inline_keyboard_approval_and_idempotent_race(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[1001])
    fake = _FakeTelegramTransport()
    adapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker, transport=fake.transport)
    try:
        req = broker.create_request(
            bot_id="tg-bot",
            channel="telegram",
            thread_key="chat:1001",
            action="git push origin main",
        )
        await adapter.send_approval("chat:1001", req)

        send_calls = [body for _, method, body in fake.calls if method == "sendMessage"]
        assert len(send_calls) == 1
        buttons = send_calls[0]["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in buttons] == ["Approve Once", "Always Allow", "Deny"]
        assert decode_approval_callback(buttons[0]["callback_data"]) == (req.request_id, "allow_once")
        assert decode_approval_callback(buttons[1]["callback_data"]) == (req.request_id, "always_allow")
        assert decode_approval_callback(buttons[2]["callback_data"]) == (req.request_id, "deny")

        # Unauthorized callback_query is silently dropped
        await adapter.handle_update(
            {
                "update_id": 20,
                "callback_query": {
                    "id": "cq-unauth",
                    "from": {"id": 9999},
                    "data": encode_approval_callback(req.request_id, "deny"),
                    "message": {"message_id": 101, "chat": {"id": 1001}, "text": "approval"},
                },
            }
        )
        still_pending = broker.get_request(req.request_id)
        assert still_pending is not None
        assert still_pending.status == "pending"

        # Authorized tap resolves as allow_once
        await adapter.handle_update(
            {
                "update_id": 21,
                "callback_query": {
                    "id": "cq-1",
                    "from": {"id": 1001},
                    "data": encode_approval_callback(req.request_id, "allow_once"),
                    "message": {"message_id": 101, "chat": {"id": 1001}, "text": "approval"},
                },
            }
        )
        resolved = broker.get_request(req.request_id)
        assert resolved is not None
        assert resolved.status == "resolved"
        assert resolved.decision == "allow_once"
        assert resolved.actor == "telegram:1001"

        answer_calls = [body for _, method, body in fake.calls if method == "answerCallbackQuery"]
        edit_calls = [body for _, method, body in fake.calls if method == "editMessageText"]
        assert len(answer_calls) == 1
        assert answer_calls[0]["callback_query_id"] == "cq-1"
        assert len(edit_calls) == 1
        assert edit_calls[0]["reply_markup"] == {"inline_keyboard": []}
        assert "Approved (once)" in edit_calls[0]["text"]

        # Second competing tap (deny) loses idempotently
        await adapter.handle_update(
            {
                "update_id": 22,
                "callback_query": {
                    "id": "cq-2",
                    "from": {"id": 1001},
                    "data": encode_approval_callback(req.request_id, "deny"),
                    "message": {"message_id": 101, "chat": {"id": 1001}, "text": "approval"},
                },
            }
        )
        after_race = broker.get_request(req.request_id)
        assert after_race is not None
        assert after_race.decision == "allow_once"
        answer_calls = [body for _, method, body in fake.calls if method == "answerCallbackQuery"]
        assert len(answer_calls) == 2
        assert "Already resolved" in answer_calls[1]["text"]
    finally:
        await adapter.stop()


async def test_quartz_ui_resolution_updates_telegram_keyboard_via_listener(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[1001])
    fake = _FakeTelegramTransport()
    adapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker, transport=fake.transport)
    try:
        req = broker.create_request(
            bot_id="tg-bot",
            channel="telegram",
            thread_key="chat:1001",
            action="gh pr create",
        )
        await adapter.send_approval("chat:1001", req)

        # Quartz UI resolves first!
        won = broker.resolve(req.request_id, "always_allow", "quartz:owner")
        assert won is True

        # Allow scheduled listener task to run
        await asyncio.sleep(0.05)

        edit_calls = [body for _, method, body in fake.calls if method == "editMessageText"]
        assert len(edit_calls) == 1
        assert edit_calls[0]["chat_id"] == 1001
        assert edit_calls[0]["reply_markup"] == {"inline_keyboard": []}
        assert "Always allowed" in edit_calls[0]["text"]
        assert "quartz:owner" in edit_calls[0]["text"]
    finally:
        await adapter.stop()


async def test_token_scrubbing_in_error_logs_and_exceptions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, token=TEST_TOKEN)

    def failing_responder(request: httpx2.Request, method: str, body: dict[str, Any]) -> httpx2.Response:
        raise httpx2.ConnectError(f"Connection failed for {request.url}", request=request)

    fake = _FakeTelegramTransport(responder=failing_responder)
    adapter = TelegramChannelAdapter("tg-bot", bot_store, secret_store, broker, transport=fake.transport)
    caplog.set_level(logging.WARNING)
    try:
        with pytest.raises(TelegramAPIError) as exc_info:
            await adapter.poll_once()

        err_msg = str(exc_info.value)
        assert TEST_TOKEN not in err_msg
        assert "AAH_test_secret_token" not in err_msg
        assert "<REDACTED>" in err_msg

        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert TEST_TOKEN not in log_text
        assert "AAH_test_secret_token" not in log_text
        assert "<REDACTED>" in log_text
    finally:
        await adapter.stop()


async def test_poll_once_advances_offset_and_missing_token_errors(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    _create_telegram_bot(bot_store, secret_store, allowed_user_ids=[1001], token=TEST_TOKEN)
    batches = [
        [
            {
                "update_id": 500,
                "message": {"message_id": 1, "from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}, "text": "one"},
            }
        ],
        [],
    ]

    def responder(request: httpx2.Request, method: str, body: dict[str, Any]) -> dict[str, Any]:
        if method == "getUpdates":
            return {"ok": True, "result": batches.pop(0) if batches else []}
        return {"ok": True, "result": True}

    fake = _FakeTelegramTransport(responder=responder)
    adapter = TelegramChannelAdapter(
        "tg-bot",
        bot_store,
        secret_store,
        broker,
        transport=fake.transport,
        poll_timeout=1,
    )
    try:
        ev_batch1 = await adapter.poll_once()
        assert len(ev_batch1) == 1
        assert ev_batch1[0].payload == "one"

        ev_batch2 = await adapter.poll_once()
        assert ev_batch2 == []
        get_update_bodies = [body for _, method, body in fake.calls if method == "getUpdates"]
        assert "offset" not in get_update_bodies[0]
        assert get_update_bodies[1]["offset"] == 501

        # Deleting secret causes token error (proving token is read from BotSecretStore, not BotSpec)
        secret_store.delete_secrets("tg-bot")
        with pytest.raises(TelegramAPIError, match="token not configured"):
            await adapter.poll_once()
    finally:
        await adapter.stop()


async def test_adapter_manager_lifecycle(tmp_path: Path) -> None:
    bot_store, secret_store, broker = _make_stores(tmp_path)
    fake = _FakeTelegramTransport()

    # No bots -> manager does not start
    manager = TelegramAdapterManager(
        bot_store,
        secret_store,
        broker,
        poll_timeout=0,
        transport=fake.transport,
    )
    assert manager.has_enabled_bots() is False
    assert manager.start() is False
    assert manager.active_bot_ids == []

    # Bot with telegram.enabled=True but NO token -> still does not start
    _create_telegram_bot(bot_store, secret_store, bot_id="no-token", tg_enabled=True, token=None)
    # Disabled bot with token -> still does not start
    _create_telegram_bot(bot_store, secret_store, bot_id="disabled-bot", enabled=False, tg_enabled=True, token=TEST_TOKEN)
    assert manager.has_enabled_bots() is False
    assert manager.start() is False

    # Enabled bot with telegram.enabled=True and token -> starts!
    _create_telegram_bot(bot_store, secret_store, bot_id="active-bot", enabled=True, tg_enabled=True, token=TEST_TOKEN)
    assert manager.has_enabled_bots() is True
    assert manager.start() is True
    assert manager.active_bot_ids == ["active-bot"]

    # Give poll loop a tick to run getMe
    await asyncio.sleep(0.05)
    active_adapter = manager.get_adapter("active-bot")
    assert active_adapter is not None
    assert active_adapter.running is True
    assert active_adapter.bot_username == "quartz_helper_bot"
    assert active_adapter.bot_user_id == 999001

    # Disabling bot and refreshing stops its adapter
    bot_store.set_enabled("active-bot", False)
    await manager.refresh()
    assert manager.active_bot_ids == []

    await manager.stop()
    assert manager.active_bot_ids == []
