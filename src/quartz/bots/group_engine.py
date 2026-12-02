"""Group chat mention routing, delta context, and turn-loop coordinator."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from quartz.bots.channels import is_quiet_noop
from quartz.bots.groups import BotGroupStore
from quartz.bots.models import BotGroup, BotGroupMessage, BotSpec
from quartz.bots.store import BotStore

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_MENTION_RE = re.compile(r"(?<![a-zA-Z0-9_.-])@([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})")


def extract_group_mentions(
    content: str,
    member_bot_ids: list[str],
    *,
    exclude_bot_id: str | None = None,
) -> list[str]:
    """Extract unique valid @bot_id mentions anywhere in text, ignoring code blocks and self-mentions."""
    cleaned = _FENCED_CODE_RE.sub(" ", content)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    allowed = set(member_bot_ids)
    seen: set[str] = set()
    result: list[str] = []
    for match in _MENTION_RE.finditer(cleaned):
        candidate = match.group(1)
        if candidate == exclude_bot_id or candidate not in allowed or candidate in seen:
            continue
        seen.add(candidate)
        result.append(candidate)
    return result


def pick_initial_responders(
    group: BotGroup,
    mentions: list[str],
    *,
    reply_to_sender: str | None = None,
) -> list[str]:
    """Choose which bot(s) respond to a human message in a group chat."""
    if mentions:
        return list(mentions)
    if reply_to_sender and reply_to_sender in group.bot_ids:
        return [reply_to_sender]
    return [group.bot_ids[0]] if group.bot_ids else []


def build_group_turn_prompt(
    bot: BotSpec,
    group: BotGroup,
    delta_messages: list[BotGroupMessage],
    *,
    memory_md: str = "",
    max_chars: int = 8000,
) -> str:
    """Build a speaker-attributed delta prompt for one bot's turn in a group room."""
    peers = [f"@{bid}" for bid in group.bot_ids if bid != bot.id]
    header = [
        f"You are {bot.name} (@{bot.id}) in group chat '{group.name}'.",
        f"Your goal: {bot.identity.goal}",
    ]
    if bot.identity.responsibility.strip():
        header.append(f"Your responsibility: {bot.identity.responsibility.strip()}")
    if peers:
        header.append(f"Other bots in this room: {', '.join(peers)}")
    header.append(
        "Group rules: Reply naturally as yourself. To hand off to another bot, @mention them (e.g. @devon). "
        "If you have nothing useful to add, reply with exactly `NO_OP`."
    )
    if memory_md.strip():
        header.append(f"Your memory:\n{memory_md.strip()}")

    lines: list[str] = []
    total = 0
    for msg in reversed(delta_messages):
        speaker = "User" if msg.sender_type == "user" else f"@{msg.sender_id}"
        line = f"[{speaker}]: {msg.content}"
        if total + len(line) > max_chars and lines:
            break
        lines.append(line)
        total += len(line)
    lines.reverse()

    transcript = "\n".join(lines) if lines else "(No new messages)"
    header.append(f"Recent room messages:\n{transcript}")
    return "\n\n".join(header)


class GroupTurnCoordinator:
    """Serializes bot turns per group room with @mention handoffs, turn caps, and pause control."""

    def __init__(
        self,
        bot_store: BotStore,
        group_store: BotGroupStore,
        *,
        execute_bot_turn: Callable[[BotSpec, BotGroup, str], Awaitable[str]],
        on_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        self._bot_store = bot_store
        self._group_store = group_store
        self._execute_bot_turn = execute_bot_turn
        self._on_event = on_event
        self._room_locks: dict[str, asyncio.Lock] = {}
        self._room_queues: dict[str, deque[str]] = {}
        self._room_tasks: dict[str, asyncio.Task[None]] = {}

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        res = self._on_event(payload)
        if asyncio.iscoroutine(res):
            await res

    def _lock_for(self, group_id: str) -> asyncio.Lock:
        lock = self._room_locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._room_locks[group_id] = lock
        return lock

    async def handle_user_message(
        self,
        group_id: str,
        content: str,
        *,
        reply_to_id: int | None = None,
    ) -> BotGroupMessage:
        group = self._group_store.get_group(group_id)
        if group is None:
            raise ValueError(f"Group {group_id!r} not found")

        mentions = extract_group_mentions(content, group.bot_ids)
        msg = self._group_store.add_message(
            group_id,
            "user",
            "user",
            content,
            reply_to_id=reply_to_id,
            mentions=mentions,
        )
        await self._emit({"type": "group_message", "groupId": group_id, "message": msg.to_dict()})

        reply_to_sender: str | None = None
        if reply_to_id is not None:
            all_msgs = self._group_store.list_messages(group_id, limit=500)
            for m in all_msgs:
                if m.id == reply_to_id and m.sender_type == "bot":
                    reply_to_sender = m.sender_id
                    break

        targets = pick_initial_responders(group, mentions, reply_to_sender=reply_to_sender)
        if not group.paused and targets:
            self._enqueue_targets(group_id, targets)
        return msg

    def _enqueue_targets(self, group_id: str, bot_ids: list[str]) -> None:
        queue = self._room_queues.setdefault(group_id, deque())
        for bid in bot_ids:
            if bid not in queue:
                queue.append(bid)
        existing = self._room_tasks.get(group_id)
        if existing is None or existing.done():
            self._room_tasks[group_id] = asyncio.create_task(self._drain_room(group_id))

    async def pause_group(self, group_id: str) -> BotGroup:
        group = self._group_store.update_group(group_id, paused=True)
        queue = self._room_queues.get(group_id)
        if queue is not None:
            queue.clear()
        await self._emit(
            {
                "type": "group_status",
                "groupId": group_id,
                "paused": True,
                "consecutiveBotTurns": group.consecutive_bot_turns,
            }
        )
        return group

    async def resume_group(self, group_id: str) -> BotGroup:
        group = self._group_store.update_group(group_id, paused=False)
        await self._emit(
            {
                "type": "group_status",
                "groupId": group_id,
                "paused": False,
                "consecutiveBotTurns": group.consecutive_bot_turns,
            }
        )
        return group

    async def wait_for_room(self, group_id: str) -> None:
        task = self._room_tasks.get(group_id)
        if task is not None:
            await task

    async def aclose(self) -> None:
        tasks = [t for t in self._room_tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t

    async def _drain_room(self, group_id: str) -> None:
        lock = self._lock_for(group_id)
        async with lock:
            queue = self._room_queues.setdefault(group_id, deque())
            while queue:
                group = self._group_store.get_group(group_id)
                if group is None or group.paused:
                    queue.clear()
                    break
                if group.consecutive_bot_turns >= group.max_bot_turns:
                    queue.clear()
                    await self._emit(
                        {
                            "type": "group_status",
                            "groupId": group_id,
                            "paused": group.paused,
                            "limitReached": True,
                            "consecutiveBotTurns": group.consecutive_bot_turns,
                        }
                    )
                    break

                bot_id = queue.popleft()
                if bot_id not in group.bot_ids:
                    continue
                bot = self._bot_store.get_bot(bot_id)
                if bot is None or not bot.enabled:
                    continue

                await self._emit(
                    {
                        "type": "bot_typing",
                        "groupId": group_id,
                        "botId": bot_id,
                        "status": "writing",
                    }
                )
                try:
                    last_seen = self._group_store.get_last_seen_message_id(group_id, bot_id)
                    delta = self._group_store.list_messages(group_id, after_id=last_seen, limit=100)
                    memory_md = ""
                    with contextlib.suppress(KeyError):
                        memory_md = self._bot_store.get_memory(bot_id)
                    prompt = build_group_turn_prompt(bot, group, delta, memory_md=memory_md)
                    reply = await self._execute_bot_turn(bot, group, prompt)
                    latest_id = delta[-1].id if delta else last_seen
                    if is_quiet_noop(reply) or not reply.strip():
                        self._group_store.mark_seen(group_id, bot_id, latest_id)
                        continue

                    handoffs = extract_group_mentions(reply, group.bot_ids, exclude_bot_id=bot_id)
                    saved = self._group_store.add_message(
                        group_id,
                        "bot",
                        bot_id,
                        reply.strip(),
                        mentions=handoffs,
                    )
                    await self._emit(
                        {
                            "type": "group_message",
                            "groupId": group_id,
                            "message": saved.to_dict(),
                        }
                    )
                    latest_group = self._group_store.get_group(group_id)
                    if latest_group is not None and not latest_group.paused:
                        if latest_group.consecutive_bot_turns < latest_group.max_bot_turns:
                            for next_bot in handoffs:
                                if next_bot not in queue:
                                    queue.append(next_bot)
                        elif handoffs:
                            queue.clear()
                            await self._emit(
                                {
                                    "type": "group_status",
                                    "groupId": group_id,
                                    "paused": latest_group.paused,
                                    "limitReached": True,
                                    "consecutiveBotTurns": latest_group.consecutive_bot_turns,
                                }
                            )
                finally:
                    await self._emit(
                        {
                            "type": "bot_typing",
                            "groupId": group_id,
                            "botId": bot_id,
                            "status": "ready",
                        }
                    )
