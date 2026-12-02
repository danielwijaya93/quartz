"""Telegram per-bot long-polling adapter and inline keyboard approvals for Quartz Bots v2."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeGuard, cast

import httpx2

from quartz.bots.approvals import ApprovalBroker
from quartz.bots.channels import is_quiet_noop
from quartz.bots.models import ApprovalDecision, ApprovalRequest, BotSpec, WakeUpEvent
from quartz.bots.store import BotSecretStore, BotStore, scrub_telegram_tokens

logger = logging.getLogger(__name__)

TELEGRAM_TOKEN_SECRET_NAME = "telegram_token"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_POLL_TIMEOUT = 30
MAX_TELEGRAM_MESSAGE_CHARS = 4096
_APPROVAL_CALLBACK_PREFIX = "appr"
_VALID_DECISIONS: frozenset[str] = frozenset({"allow_once", "always_allow", "deny"})
_DECISION_LABELS: dict[str, str] = {
    "allow_once": "Approved (once)",
    "always_allow": "Always allowed",
    "deny": "Denied",
}

WakeUpHandler = Callable[[WakeUpEvent], Awaitable[str | None]]
SessionIdFactory = Callable[[BotSpec, str], str]


class TelegramAPIError(RuntimeError):
    """Raised when a Telegram Bot API call fails (always token-scrubbed)."""


@dataclass(slots=True)
class _ApprovalMessageRef:
    chat_id: int
    message_id: int
    base_text: str


def _scrub(text: str, token: str | None = None) -> str:
    cleaned = scrub_telegram_tokens(text)
    if token:
        cleaned = cleaned.replace(token, "<REDACTED>")
    return cleaned


def _parse_chat_id(target: str) -> int:
    raw = target.strip()
    for prefix in ("chat:", "telegram:"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()
            break
    if not raw:
        raise ValueError(f"Invalid Telegram target: {target!r}")
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid Telegram chat ID in target {target!r}") from exc


def _parse_reply_to(reply_to: str | None) -> int | None:
    if reply_to is None:
        return None
    raw = reply_to.strip()
    if raw.startswith("msg:"):
        raw = raw[4:].strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _is_int_id(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def encode_approval_callback(request_id: str, decision: ApprovalDecision) -> str:
    """Encode an approval request ID and decision into Telegram callback_data (<= 64 bytes)."""
    return f"{_APPROVAL_CALLBACK_PREFIX}:{request_id}:{decision}"


def decode_approval_callback(data: str) -> tuple[str, ApprovalDecision] | None:
    """Decode Telegram callback_data into (request_id, decision), or None if malformed."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != _APPROVAL_CALLBACK_PREFIX:
        return None
    request_id, decision = parts[1].strip(), parts[2].strip()
    if not request_id or decision not in _VALID_DECISIONS:
        return None
    return request_id, cast(ApprovalDecision, decision)


def _chunk_text(text: str, limit: int = MAX_TELEGRAM_MESSAGE_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def _default_session_id(bot: BotSpec, thread_key: str) -> str:
    safe_key = re.sub(r"[^a-zA-Z0-9._-]+", "-", thread_key).strip("-")
    return f"bot-{bot.id}-tg-{safe_key}-{uuid.uuid4().hex[:8]}"


def _is_mentioned(msg: dict[str, Any], text: str, bot_username: str | None) -> bool:
    if not bot_username:
        return False
    handle = bot_username.lstrip("@").strip()
    if not handle:
        return False
    target = f"@{handle.lower()}"
    entities = msg.get("entities") or msg.get("caption_entities") or []
    if isinstance(entities, list):
        for ent in entities:
            if not isinstance(ent, dict) or ent.get("type") != "mention":
                continue
            offset = ent.get("offset")
            length = ent.get("length")
            if _is_int_id(offset) and _is_int_id(length):
                mention = text[offset : offset + length]
                if mention.lower() == target:
                    return True
    pattern = rf"(?i)(?<![A-Za-z0-9_])@{re.escape(handle)}(?![A-Za-z0-9_])"
    return re.search(pattern, text) is not None


def _is_reply_to_bot(
    msg: dict[str, Any],
    bot_user_id: int | None,
    bot_username: str | None,
) -> bool:
    reply = msg.get("reply_to_message")
    if not isinstance(reply, dict):
        return False
    reply_from = reply.get("from")
    if not isinstance(reply_from, dict):
        return False
    if bot_user_id is not None and _is_int_id(reply_from.get("id")) and reply_from.get("id") == bot_user_id:
        return True
    if bot_username:
        handle = bot_username.lstrip("@").strip().lower()
        reply_username = str(reply_from.get("username") or "").lstrip("@").strip().lower()
        if handle and reply_username == handle:
            return True
    return False


def _format_approval_text(request: ApprovalRequest) -> str:
    return (
        f"Approval required for bot `{request.bot_id}`\n"
        f"Action: {request.action}\n"
        f"Request ID: {request.request_id}"
    )


def _format_resolved_approval_text(base_text: str, request: ApprovalRequest) -> str:
    if request.status == "resolved":
        label = _DECISION_LABELS.get(str(request.decision or ""), str(request.decision or "resolved"))
        actor = request.actor or "unknown"
        status_line = f"Status: {label} by {actor}"
    elif request.status == "expired":
        status_line = "Status: Expired"
    else:
        status_line = f"Status: {request.status}"
    return f"{base_text}\n\n{status_line}"


class TelegramChannelAdapter:
    """Per-bot Telegram Bot API adapter implementing ``ChannelAdapter`` with long-polling."""

    channel_name: str = "telegram"

    def __init__(
        self,
        bot_id: str,
        bot_store: BotStore,
        secret_store: BotSecretStore,
        approval_broker: ApprovalBroker,
        *,
        on_wakeup: WakeUpHandler | None = None,
        session_id_factory: SessionIdFactory | None = None,
        api_base_url: str = DEFAULT_TELEGRAM_API_BASE,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        transport: httpx2.AsyncBaseTransport | None = None,
        bot_username: str | None = None,
        bot_user_id: int | None = None,
        backoff_initial: float = 1.0,
        backoff_max: float = 30.0,
    ) -> None:
        self._bot_id = bot_id
        self._bot_store = bot_store
        self._secret_store = secret_store
        self._approval_broker = approval_broker
        self._on_wakeup = on_wakeup
        self._session_id_factory = session_id_factory or _default_session_id
        self._api_base_url = api_base_url.rstrip("/")
        self._poll_timeout = max(0, int(poll_timeout))
        self._transport = transport
        self._bot_username = bot_username.lstrip("@") if bot_username else None
        self._bot_user_id = bot_user_id
        self._backoff_initial = max(0.01, backoff_initial)
        self._backoff_max = max(self._backoff_initial, backoff_max)

        self._client: httpx2.AsyncClient | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._offset: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._approval_messages: dict[str, _ApprovalMessageRef] = {}
        self._local_resolving: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._listener_registered = False

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def bot_username(self) -> str | None:
        return self._bot_username

    @property
    def bot_user_id(self) -> int | None:
        return self._bot_user_id

    @property
    def running(self) -> bool:
        return self._poll_task is not None and not self._poll_task.done()

    def _get_token(self) -> str | None:
        return self._secret_store.get_secret(self._bot_id, TELEGRAM_TOKEN_SECRET_NAME)

    def _get_client(self) -> httpx2.AsyncClient:
        if self._client is None or self._client.is_closed:
            timeout = httpx2.Timeout(
                connect=10.0,
                read=float(self._poll_timeout + 15),
                write=15.0,
                pool=10.0,
            )
            self._client = httpx2.AsyncClient(timeout=timeout, transport=self._transport)
        return self._client

    def _ensure_listener_registered(self) -> None:
        if not self._listener_registered:
            self._approval_broker.add_listener(self._on_approval_resolved)
            self._listener_registered = True

    async def _api_call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        token = self._get_token()
        if not token:
            raise TelegramAPIError(f"Telegram token not configured for bot {self._bot_id!r}")
        url = f"{self._api_base_url}/bot{token}/{method}"
        client = self._get_client()
        try:
            resp = await client.post(url, json=payload or {})
            resp.raise_for_status()
            data = resp.json()
        except httpx2.HTTPError as exc:
            scrubbed = _scrub(str(exc), token)
            logger.warning("Telegram API HTTP error for bot %s (%s): %s", self._bot_id, method, scrubbed)
            raise TelegramAPIError(f"Telegram API {method} failed: {scrubbed}") from None
        except Exception as exc:
            scrubbed = _scrub(str(exc), token)
            logger.warning("Telegram API error for bot %s (%s): %s", self._bot_id, method, scrubbed)
            raise TelegramAPIError(f"Telegram API {method} failed: {scrubbed}") from None

        if not isinstance(data, dict) or not data.get("ok"):
            desc = _scrub(str(data.get("description") if isinstance(data, dict) else data), token)
            logger.warning("Telegram API rejected %s for bot %s: %s", method, self._bot_id, desc)
            raise TelegramAPIError(f"Telegram API {method} rejected: {desc}")
        return data.get("result")

    async def fetch_bot_identity(self) -> None:
        """Fetch and cache the bot's Telegram user ID and username via getMe."""
        result = await self._api_call("getMe")
        if isinstance(result, dict):
            uid = result.get("id")
            if _is_int_id(uid):
                self._bot_user_id = uid
            uname = result.get("username")
            if isinstance(uname, str) and uname.strip():
                self._bot_username = uname.strip().lstrip("@")

    async def send_message(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> None:
        chat_id = _parse_chat_id(target)
        reply_id = _parse_reply_to(reply_to)
        chunks = _chunk_text(text)
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
            }
            if idx == 0 and reply_id is not None:
                payload["reply_to_message_id"] = reply_id
            await self._api_call("sendMessage", payload)

    async def send_notification(
        self,
        text: str,
        *,
        chat_id: int | None = None,
        quiet_runs: bool | None = None,
    ) -> bool:
        """Send a scheduled/polled alert to notify_chat_id, suppressing NO_OP when quiet_runs is True."""
        bot = self._bot_store.get_bot(self._bot_id)
        effective_quiet = quiet_runs if quiet_runs is not None else (bot.wakeups.quiet_runs if bot else True)
        if effective_quiet and is_quiet_noop(text):
            return False
        target_chat_id = chat_id if chat_id is not None else (bot.wakeups.telegram.notify_chat_id if bot else None)
        if target_chat_id is None:
            return False
        await self.send_message(f"chat:{target_chat_id}", text)
        return True

    async def send_approval(
        self,
        target: str,
        request: ApprovalRequest,
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._ensure_listener_registered()
        chat_id = _parse_chat_id(target)
        text = _format_approval_text(request)
        reply_markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "Approve Once",
                        "callback_data": encode_approval_callback(request.request_id, "allow_once"),
                    },
                    {
                        "text": "Always Allow",
                        "callback_data": encode_approval_callback(request.request_id, "always_allow"),
                    },
                    {
                        "text": "Deny",
                        "callback_data": encode_approval_callback(request.request_id, "deny"),
                    },
                ]
            ]
        }
        result = await self._api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": reply_markup,
            },
        )
        if isinstance(result, dict) and _is_int_id(result.get("message_id")):
            self._approval_messages[request.request_id] = _ApprovalMessageRef(
                chat_id=chat_id,
                message_id=int(result["message_id"]),
                base_text=text,
            )

    def _on_approval_resolved(self, req: ApprovalRequest) -> None:
        if req.request_id in self._local_resolving:
            return
        msg_ref = self._approval_messages.pop(req.request_id, None)
        if msg_ref is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def _schedule() -> None:
            task = loop.create_task(self._edit_approval_message(msg_ref, req))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            _schedule()
        else:
            loop.call_soon_threadsafe(_schedule)

    async def _edit_approval_message(
        self,
        msg_ref: _ApprovalMessageRef,
        request: ApprovalRequest,
    ) -> None:
        updated_text = _format_resolved_approval_text(msg_ref.base_text, request)
        try:
            await self._api_call(
                "editMessageText",
                {
                    "chat_id": msg_ref.chat_id,
                    "message_id": msg_ref.message_id,
                    "text": updated_text,
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Failed to edit Telegram approval message for bot %s request %s: %s",
                self._bot_id,
                request.request_id,
                _scrub(str(exc), self._get_token()),
            )

    async def handle_update(self, update: dict[str, Any]) -> WakeUpEvent | None:
        """Process a single Telegram update (message or callback_query)."""
        if not isinstance(update, dict):
            return None
        update_id = update.get("update_id")
        if _is_int_id(update_id):
            next_offset = int(update_id) + 1
            self._offset = max(self._offset or 0, next_offset)

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            await self._handle_callback_query(update["callback_query"])
            return None
        if "message" in update and isinstance(update["message"], dict):
            return await self._handle_message(update["message"], update_id=update_id if _is_int_id(update_id) else None)
        return None

    async def _handle_message(
        self,
        msg: dict[str, Any],
        *,
        update_id: int | None = None,
    ) -> WakeUpEvent | None:
        bot = self._bot_store.get_bot(self._bot_id)
        if bot is None or not bot.enabled or not bot.wakeups.telegram.enabled:
            return None

        from_user = msg.get("from")
        if not isinstance(from_user, dict):
            return None
        user_id = from_user.get("id")
        if not _is_int_id(user_id):
            return None

        # Strict allowlist: silently drop unauthorized senders (empty allowlist fails closed).
        if int(user_id) not in bot.wakeups.telegram.allowed_user_ids:
            return None

        chat = msg.get("chat")
        if not isinstance(chat, dict):
            return None
        chat_id = chat.get("id")
        if not _is_int_id(chat_id):
            return None
        chat_type = str(chat.get("type") or "")

        raw_text_val = msg.get("text")
        if isinstance(raw_text_val, str):
            raw_text = raw_text_val
        else:
            caption_val = msg.get("caption")
            raw_text = caption_val if isinstance(caption_val, str) else ""
        text = raw_text.strip()
        if not text:
            return None

        if chat_type == "private":
            pass
        elif chat_type in ("group", "supergroup"):
            if not _is_mentioned(msg, text, self._bot_username) and not _is_reply_to_bot(
                msg, self._bot_user_id, self._bot_username
            ):
                return None
        else:
            return None

        thread_key = f"chat:{int(chat_id)}"
        session_id = self._bot_store.get_thread_session(bot.id, "telegram", thread_key)
        if session_id is None:
            session_id = self._session_id_factory(bot, thread_key)
            self._bot_store.set_thread_session(bot.id, "telegram", thread_key, session_id)

        message_id = msg.get("message_id")
        reply_to = str(int(message_id)) if _is_int_id(message_id) else None
        created_at = float(msg["date"]) if _is_int_id(msg.get("date")) else time.time()
        event_id = f"tg:{bot.id}:{update_id}" if update_id is not None else f"tg:{bot.id}:{uuid.uuid4().hex}"

        event = WakeUpEvent(
            event_id=event_id,
            bot_id=bot.id,
            source="telegram",
            sender=f"telegram:{int(user_id)}",
            thread_key=thread_key,
            trust_level="owner",
            payload=text,
            reply_to=reply_to,
            created_at=created_at,
        )

        if self._on_wakeup is not None:
            reply_text = await self._on_wakeup(event)
            if reply_text:
                await self.send_message(thread_key, reply_text, reply_to=reply_to)
        return event

    async def _handle_callback_query(self, cq: dict[str, Any]) -> None:
        bot = self._bot_store.get_bot(self._bot_id)
        if bot is None or not bot.enabled or not bot.wakeups.telegram.enabled:
            return

        from_user = cq.get("from")
        if not isinstance(from_user, dict):
            return
        user_id = from_user.get("id")
        if not _is_int_id(user_id):
            return

        # Strict allowlist: silently drop unauthorized callback_query senders.
        if int(user_id) not in bot.wakeups.telegram.allowed_user_ids:
            return

        callback_query_id = cq.get("id")
        data = cq.get("data")
        if not isinstance(callback_query_id, str) or not callback_query_id or not isinstance(data, str):
            return

        decoded = decode_approval_callback(data)
        if decoded is None:
            return
        request_id, decision = decoded
        actor = f"telegram:{int(user_id)}"

        self._local_resolving.add(request_id)
        try:
            won = self._approval_broker.resolve(request_id, decision, actor)
        finally:
            self._local_resolving.discard(request_id)

        current = self._approval_broker.get_request(request_id)
        if won:
            answer_text = _DECISION_LABELS.get(decision, decision)
        elif current is not None and current.status == "resolved":
            label = _DECISION_LABELS.get(str(current.decision or ""), str(current.decision or "resolved"))
            answer_text = f"Already resolved: {label} by {current.actor or 'unknown'}"
        elif current is not None and current.status == "expired":
            answer_text = "Approval expired"
        else:
            answer_text = "Approval no longer pending"

        with contextlib.suppress(TelegramAPIError):
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback_query_id,
                    "text": answer_text,
                },
            )

        msg_ref = self._approval_messages.pop(request_id, None)
        if msg_ref is None:
            cq_msg = cq.get("message")
            if isinstance(cq_msg, dict):
                cq_chat = cq_msg.get("chat")
                if (
                    isinstance(cq_chat, dict)
                    and _is_int_id(cq_chat.get("id"))
                    and _is_int_id(cq_msg.get("message_id"))
                ):
                    msg_ref = _ApprovalMessageRef(
                        chat_id=int(cq_chat["id"]),
                        message_id=int(cq_msg["message_id"]),
                        base_text=str(cq_msg.get("text") or f"Approval {request_id}"),
                    )

        if msg_ref is not None and current is not None:
            await self._edit_approval_message(msg_ref, current)

    async def poll_once(self) -> list[WakeUpEvent]:
        """Execute a single getUpdates long-poll call and process returned updates."""
        payload: dict[str, Any] = {
            "timeout": self._poll_timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._offset is not None:
            payload["offset"] = self._offset

        updates = await self._api_call("getUpdates", payload)
        if not isinstance(updates, list):
            return []

        events: list[WakeUpEvent] = []
        for update in updates:
            if not isinstance(update, dict):
                continue
            try:
                ev = await self.handle_update(update)
                if ev is not None:
                    events.append(ev)
            except asyncio.CancelledError:
                raise
            except Exception:
                tb = _scrub(traceback.format_exc(), self._get_token())
                logger.error("Error handling Telegram update for bot %s:\n%s", self._bot_id, tb)
        return events

    async def _poll_loop(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ensure_listener_registered()

        if self._bot_username is None or self._bot_user_id is None:
            try:
                await self.fetch_bot_identity()
            except asyncio.CancelledError:
                raise
            except Exception:
                tb = _scrub(traceback.format_exc(), self._get_token())
                logger.warning("Telegram getMe failed for bot %s:\n%s", self._bot_id, tb)

        backoff = self._backoff_initial
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
                backoff = self._backoff_initial
                await asyncio.sleep(0.01 if self._poll_timeout == 0 else 0)
            except asyncio.CancelledError:
                raise
            except Exception:
                tb = _scrub(traceback.format_exc(), self._get_token())
                logger.warning(
                    "Telegram poll error for bot %s (retrying in %.1fs):\n%s",
                    self._bot_id,
                    backoff,
                    tb,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    break
                except TimeoutError:
                    backoff = min(self._backoff_max, backoff * 2.0)

    def start(self) -> None:
        """Start the background getUpdates long-polling loop."""
        if self.running:
            return
        self._stop_event.clear()
        self._loop = asyncio.get_running_loop()
        self._ensure_listener_registered()
        self._poll_task = self._loop.create_task(self._poll_loop(), name=f"telegram-poll-{self._bot_id}")

    async def stop(self) -> None:
        """Stop the polling loop, unregister approval listener, and close the HTTP client."""
        self._stop_event.set()
        if self._listener_registered:
            self._approval_broker.remove_listener(self._on_approval_resolved)
            self._listener_registered = False

        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

        if self._bg_tasks:
            pending = list(self._bg_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.clear()

        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None


class TelegramAdapterManager:
    """Manages per-bot ``TelegramChannelAdapter`` lifecycles for ``quartz web``."""

    def __init__(
        self,
        bot_store: BotStore,
        secret_store: BotSecretStore,
        approval_broker: ApprovalBroker,
        *,
        on_wakeup: WakeUpHandler | None = None,
        session_id_factory: SessionIdFactory | None = None,
        api_base_url: str = DEFAULT_TELEGRAM_API_BASE,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._bot_store = bot_store
        self._secret_store = secret_store
        self._approval_broker = approval_broker
        self._on_wakeup = on_wakeup
        self._session_id_factory = session_id_factory
        self._api_base_url = api_base_url
        self._poll_timeout = poll_timeout
        self._transport = transport
        self._adapters: dict[str, TelegramChannelAdapter] = {}

    @property
    def active_bot_ids(self) -> list[str]:
        return sorted(self._adapters.keys())

    def get_adapter(self, bot_id: str) -> TelegramChannelAdapter | None:
        return self._adapters.get(bot_id)

    def _eligible_bots(self) -> list[BotSpec]:
        eligible: list[BotSpec] = []
        for bot in self._bot_store.list_bots():
            if not bot.enabled or not bot.wakeups.telegram.enabled:
                continue
            token = self._secret_store.get_secret(bot.id, TELEGRAM_TOKEN_SECRET_NAME)
            if token:
                eligible.append(bot)
        return eligible

    def has_enabled_bots(self) -> bool:
        """Return True if at least one enabled bot has telegram.enabled and a stored token."""
        return bool(self._eligible_bots())

    def _build_adapter(self, bot_id: str) -> TelegramChannelAdapter:
        return TelegramChannelAdapter(
            bot_id=bot_id,
            bot_store=self._bot_store,
            secret_store=self._secret_store,
            approval_broker=self._approval_broker,
            on_wakeup=self._on_wakeup,
            session_id_factory=self._session_id_factory,
            api_base_url=self._api_base_url,
            poll_timeout=self._poll_timeout,
            transport=self._transport,
        )

    def start(self) -> bool:
        """Start adapters only for enabled bots with telegram.enabled and a token. Returns True if any started."""
        eligible = self._eligible_bots()
        if not eligible:
            return False
        started = False
        for bot in eligible:
            adapter = self._adapters.get(bot.id)
            if adapter is None:
                adapter = self._build_adapter(bot.id)
                self._adapters[bot.id] = adapter
            if not adapter.running:
                adapter.start()
                started = True
        return started

    async def refresh(self) -> None:
        """Reconcile running adapters against current BotStore and BotSecretStore state."""
        eligible_ids = {bot.id for bot in self._eligible_bots()}
        to_stop = [bot_id for bot_id in self._adapters if bot_id not in eligible_ids]
        for bot_id in to_stop:
            adapter = self._adapters.pop(bot_id)
            await adapter.stop()
        for bot_id in eligible_ids:
            adapter = self._adapters.get(bot_id)
            if adapter is None:
                adapter = self._build_adapter(bot_id)
                self._adapters[bot_id] = adapter
            if not adapter.running:
                adapter.start()

    async def stop(self) -> None:
        """Stop all running Telegram adapters cleanly."""
        adapters = list(self._adapters.values())
        self._adapters.clear()
        for adapter in adapters:
            await adapter.stop()
