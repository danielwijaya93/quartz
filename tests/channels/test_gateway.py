"""Unit tests for ChannelGateway, ThreadActor, and ChannelTurnView."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from quartz.channels.gateway import ChannelGateway, ChannelTurnView, GatewayConfig
from quartz.channels.guard import InboundGuard
from quartz.channels.store import ChannelStore
from quartz.channels.types import (
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
)
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.errors import SessionLockedError, SessionNotFoundError
from quartz.kernel.base import CellResult
from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.fake import FakeKernel


class FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id
        self.name: str | None = None
        self.saved_messages: list[list[dict[str, Any]]] = []
        self.lock_acquired = 0
        self.lock_released = 0
        self.todos: list[dict[str, str]] = []

    def set_name(self, name: str) -> str:
        self.name = name
        return name

    def save_messages(self, messages: list[dict[str, Any]], *, compacted: bool = False) -> None:
        del compacted
        self.saved_messages.append(list(messages))

    def save_usage(self, usage: dict[str, Any]) -> None:
        del usage

    def acquire_lock(self) -> Any:
        self.lock_acquired += 1
        session = self

        class _LockHandle:
            def release(self) -> None:
                session.lock_released += 1

        return _LockHandle()


@dataclasses.dataclass
class TrackingKernel(FakeKernel):
    bash_count: int = 0
    cron_count: int = 0

    def __init__(self, cwd: Path | None = None) -> None:
        super().__init__(cwd=cwd)
        self.bash_count = 0
        self.cron_count = 0

    def running_bash_count(self, timeout: float = 5.0) -> int:
        del timeout
        return self.bash_count

    def running_cron_count(self, timeout: float = 5.0) -> int:
        del timeout
        return self.cron_count


class FakeAdapter:
    def __init__(self, self_address: str = "quartz@agentmail.to") -> None:
        self._name = "email"
        self._self_address = self_address
        self.sent: list[OutboundReply] = []
        self.sent_threads: list[OutboundMessage] = []
        self.processed: list[str] = []
        self.closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def self_address(self) -> str:
        return self._self_address

    async def start(self, on_message: MessageHandler) -> None:
        del on_message
        await asyncio.Event().wait()

    async def catch_up(self, on_message: MessageHandler) -> int:
        del on_message
        return 0

    async def send_reply(self, reply: OutboundReply) -> str | None:
        self.sent.append(reply)
        return f"sent-{len(self.sent)}"

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        self.sent_threads.append(message)
        idx = len(self.sent_threads)
        return OutboundSent(thread_id=f"out-thread-{idx}", message_id=f"out-msg-{idx}")

    async def mark_processed(self, message: InboundMessage) -> None:
        self.processed.append(message.message_id)

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        del message, attachment, dest_dir
        return None

    async def close(self) -> None:
        self.closed = True


def _make_runtime(cwd: Path, session_id: str) -> tuple[AgentRuntime, FakeSession, TrackingKernel]:
    session = FakeSession(session_id)
    kernel = TrackingKernel(cwd=cwd)
    rt = AgentRuntime(
        cwd=cwd,
        kernel=kernel,
        client=None,  # type: ignore[arg-type]
        provider_name="fake",
        model="fake-model",
        effort="low",
        system_prompt="sys",
        active_session=session,  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=8000,
        compact_reserve_tokens=1000,
        keep_recent_tokens=2000,
    )
    return rt, session, kernel


def _msg(
    message_id: str,
    text: str,
    *,
    thread_id: str = "t1",
    subject: str = "Re: Fwd: Quarterly check",
    sender: str = "owner@example.com",
    is_authenticated: bool = True,
) -> InboundMessage:
    return InboundMessage(
        channel="email",
        thread_id=thread_id,
        message_id=message_id,
        sender=sender,
        sender_name="Owner",
        subject=subject,
        text=text,
        raw_text=text,
        timestamp="2026-12-23T00:00:00Z",
        is_authenticated=is_authenticated,
    )


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


async def test_basic_turn_strips_intermediate_narration(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    sessions: dict[str, FakeSession] = {}

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        sid = resume_id or f"sess-{len(sessions) + 1}"
        rt, session, _ = _make_runtime(tmp_path, sid)
        sessions[sid] = session
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel
        observer = kw["observer"]
        observer.on_text_delta("Let me inspect that first...")
        observer.on_tool_call("tc1", "print(1)")
        observer.on_text_delta("All **green**.")
        return "All **green**.", messages, 10

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "How is CI?"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        reply = adapter.sent[0]
        assert reply.text == "All **green**."
        assert "inspect" not in reply.text
        assert reply.html is not None and "<strong>green</strong>" in reply.html
        assert sessions["sess-1"].name == "Quarterly check"
        assert adapter.processed == ["m1"]
    finally:
        await gw.shutdown()


async def test_resume_same_session_and_deduplicate_message_id(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    seen_resumes: list[str | None] = []
    calls = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        seen_resumes.append(resume_id)
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-alpha")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        return f"Reply #{calls}", messages, 5

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        # Duplicate replay of m1 must be ignored.
        await gw.handle_message(_msg("m1", "First replay"))
        await gw.handle_message(_msg("m2", "Second"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert calls == 2
        assert seen_resumes == [None]
        assert adapter.sent[1].text == "Reply #2"
    finally:
        await gw.shutdown()


async def test_no_reply_suppresses_silent_wake_and_sends_real_wake(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    kernels: list[TrackingKernel] = []
    responses = iter(["Initial reply", "NO_REPLY", "Disk alert: 95% full"])

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, kernel = _make_runtime(tmp_path, resume_id or "sess-wake")
        kernels.append(kernel)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return next(responses), messages, 5

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Monitor disk"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        # Silent cron wake -> NO_REPLY -> no email sent.
        kernels[0].events.append({"event": "cron_fire", "id": "c1", "schedule": "* * * * *", "prompt": "check"})
        await _wait_until(lambda: not kernels[0].events)
        await asyncio.sleep(0.05)
        assert len(adapter.sent) == 1
        # Real cron wake -> sends email.
        kernels[0].events.append({"event": "cron_fire", "id": "c1", "schedule": "* * * * *", "prompt": "check"})
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert adapter.sent[1].text == "Disk alert: 95% full"
    finally:
        await gw.shutdown()


async def test_attach_file_flows_to_outbound_reply(tmp_path: Path) -> None:
    report = tmp_path / "report.csv"
    report.write_text("a,b\n1,2\n", encoding="utf-8")
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-att")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel
        observer = kw["observer"]
        cell = CellResult(
            ok=True,
            stdout="",
            stderr="",
            result=None,
            files=[
                {"path": str(report), "name": "report.csv", "mime_type": "text/csv"},
                {"path": str(report), "name": "report.csv", "mime_type": "text/csv"},
            ],
        )
        observer.on_tool_result("tc1", cell)
        return "See attached.", messages, 5

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Send CSV"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert len(adapter.sent[0].attachments) == 1
        assert adapter.sent[0].attachments[0].filename == "report.csv"
        assert adapter.sent[0].attachments[0].content_type == "text/csv"
    finally:
        await gw.shutdown()


async def test_mid_turn_steering_and_abort(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()
    steered: list[str] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-steer")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel
        started.set()
        abort_event = kw["abort_event"]
        steering_queue = kw["steering_queue"]
        while not abort_event.is_set():
            while not steering_queue.empty():
                steered.append(steering_queue.get_nowait())
            await asyncio.sleep(0.01)
        raise asyncio.CancelledError

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Start long job"))
        await started.wait()
        await gw.handle_message(_msg("m2", "any update?"))
        await _wait_until(lambda: len(steered) == 1)
        assert "any update?" in steered[0]
        await gw.handle_message(_msg("m3", "stop!"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert "Stopped" in adapter.sent[0].text
    finally:
        await gw.shutdown()


async def test_error_turn_sends_deterministic_notice(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-err")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, messages, kernel, kw
        raise RuntimeError("boom provider down")

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Run"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert "boom provider down" in adapter.sent[0].text
        assert "reply here to retry" in adapter.sent[0].text
    finally:
        await gw.shutdown()


async def test_idle_eviction_and_lazy_resume_respects_active_jobs(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    resumes: list[str | None] = []
    kernels: list[TrackingKernel] = []
    sessions: list[FakeSession] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        resumes.append(resume_id)
        rt, session, kernel = _make_runtime(tmp_path, resume_id or "sess-evict")
        sessions.append(session)
        kernels.append(kernel)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "ok", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=0.06),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Start"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        # Keep alive while a cron or bash job is running.
        kernels[0].cron_count = 1
        await asyncio.sleep(0.12)
        assert kernels[0].closed is False
        # Allow eviction once jobs finish.
        kernels[0].cron_count = 0
        await _wait_until(lambda: kernels[0].closed is True)
        assert sessions[0].lock_released == 1
        # Next message lazily resumes the same session_id.
        await gw.handle_message(_msg("m2", "Continue"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert resumes == [None, "sess-evict"]
    finally:
        await gw.shutdown()


async def test_unauthenticated_message_never_creates_session(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"], require_auth=True)
    factory_called = False
    loop_called = False

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        nonlocal factory_called
        factory_called = True
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-bad")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal loop_called
        del client, model, sys_prompt, messages, kernel, kw
        loop_called = True
        return "nope", [], 0

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m-spoof", "rm -rf /", is_authenticated=False))
        await asyncio.sleep(0.05)
        assert factory_called is False
        assert loop_called is False
        assert adapter.sent == []
        assert store.get_thread("email", "t1") is None
    finally:
        await gw.shutdown()


def _inbound_status(store: ChannelStore, message_id: str) -> str | None:
    row = store._conn.execute(
        "SELECT status FROM inbound_messages WHERE channel = 'email' AND message_id = ?",
        (message_id,),
    ).fetchone()
    return str(row["status"]) if row is not None else None


async def test_cold_start_skips_backlog_and_processes_live(tmp_path: Path) -> None:
    historical = _msg("m-old", "Old email from yesterday")
    live = _msg("m-live", "Run now")

    class SeedAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.on_msg: MessageHandler | None = None
            self.ws_ready = asyncio.Event()
            self.known_check: Any = None

        def set_known_check(self, fn: Any) -> None:
            self.known_check = fn

        async def start(self, on_message: MessageHandler) -> None:
            self.on_msg = on_message
            self.ws_ready.set()
            await asyncio.Event().wait()

        async def catch_up(self, on_message: MessageHandler) -> int:
            await on_message(historical)
            return 1

    adapter = SeedAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    calls = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-cold")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        return "Live reply", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await adapter.ws_ready.wait()
        await _wait_until(lambda: store.is_channel_initialized("email:quartz@agentmail.to"))
        assert _inbound_status(store, "m-old") == "skipped_history"
        assert calls == 0
        assert adapter.sent == []
        assert adapter.known_check is not None
        assert adapter.known_check("m-old") is True

        assert adapter.on_msg is not None
        await adapter.on_msg(live)
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert calls == 1
        assert adapter.sent[0].text == "Live reply"
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_startup_order_ws_message_during_catchup_processed_once(tmp_path: Path) -> None:
    order: list[str] = []
    race_msg = _msg("m-race", "Arrived during catch_up")

    class OrderAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.on_msg: MessageHandler | None = None
            self.catchup_started = asyncio.Event()

        async def start(self, on_message: MessageHandler) -> None:
            order.append("start")
            self.on_msg = on_message
            await asyncio.Event().wait()

        async def catch_up(self, on_message: MessageHandler) -> int:
            order.append("catch_up")
            self.catchup_started.set()
            await asyncio.sleep(0.05)
            await on_message(race_msg)
            return 1

    adapter = OrderAdapter()
    store = ChannelStore(tmp_path / "state.db")
    store.mark_channel_initialized("email:quartz@agentmail.to")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    calls = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-order")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        return "Once only", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await adapter.catchup_started.wait()
        assert order == ["start", "catch_up"]
        assert adapter.on_msg is not None
        await adapter.on_msg(race_msg)
        await _wait_until(lambda: len(adapter.sent) == 1)
        await asyncio.sleep(0.08)
        assert calls == 1
        assert len(adapter.sent) == 1
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_park_calls_client_aclose_and_preserves_state(tmp_path: Path) -> None:
    class ClosableClient:
        def __init__(self) -> None:
            self.aclosed = 0

        async def aclose(self) -> None:
            self.aclosed += 1

    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    clients: list[ClosableClient] = []
    sessions: list[FakeSession] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, session, _ = _make_runtime(tmp_path, resume_id or "sess-park")
        client = ClosableClient()
        rt.client = client  # type: ignore[assignment]
        clients.append(client)
        sessions.append(session)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "parked ok", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=0.05),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Hello", subject="Re: My Title"))
        await _wait_until(lambda: clients and clients[0].aclosed == 1)
        assert sessions[0].name == "My Title"
        assert sessions[0].lock_released == 1
        assert "t1" not in gw._actors
    finally:
        await gw.shutdown()


async def test_missing_session_jsonl_recovers_cleanly(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    store.upsert_thread("email", "t1", "missing-sess", "Old Thread", status="idle")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    attempts: list[str | None] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        attempts.append(resume_id)
        if resume_id == "missing-sess":
            raise SessionNotFoundError("gone")
        rt, _, _ = _make_runtime(tmp_path, "fresh-sess")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "recovered", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Retry"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert attempts == ["missing-sess", None]
        assert adapter.sent[0].text == "recovered"
        rec = store.get_thread("email", "t1")
        assert rec is not None and rec.session_id == "fresh-sess"
    finally:
        await gw.shutdown()


async def test_turn_error_not_marked_processed_and_retry_succeeds(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    attempt = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-err-retry")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal attempt
        del client, model, sys_prompt, kernel, kw
        attempt += 1
        if attempt == 1:
            raise RuntimeError("transient boom")
        return "Retry succeeded", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First try"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert _inbound_status(store, "m1") == "error"
        assert "m1" not in adapter.processed
        assert "not completed" in adapter.sent[0].text

        await gw.handle_message(_msg("m2", "Second try"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert _inbound_status(store, "m2") == "processed"
        assert "m2" in adapter.processed
        assert adapter.sent[1].text == "Retry succeeded"
    finally:
        await gw.shutdown()


async def test_restart_recovers_stuck_queued_and_working(tmp_path: Path) -> None:
    class ReplayAdapter(FakeAdapter):
        async def catch_up(self, on_message: MessageHandler) -> int:
            await on_message(_msg("m-stuck", "Replay me"))
            return 1

    adapter = ReplayAdapter()
    store = ChannelStore(tmp_path / "state.db")
    store.mark_channel_initialized("email:quartz@agentmail.to")
    store.upsert_thread("email", "t1", "sess-stuck", "Stuck", status="working")
    store.claim_inbound("email", "m-stuck", "t1", "owner@example.com", status="queued")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-stuck")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "Replayed ok", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert adapter.sent[0].text == "Replayed ok"
        # Reply is sent before the inbound row is marked processed; wait
        # for that update instead of racing it.
        await _wait_until(
            lambda: (
                _inbound_status(store, "m-stuck") == "processed"
                and getattr(store.get_thread("email", "t1"), "status", None) == "idle"
            )
        )
        rec = store.get_thread("email", "t1")
        assert rec is not None and rec.status == "idle"
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_message_arriving_mid_park_not_orphaned(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    parking_entered = asyncio.Event()
    allow_park_finish = asyncio.Event()

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-park-race")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "ok", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=0.05),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        actor = gw._actors["t1"]
        orig_park = actor._park_runtime

        async def slow_park() -> None:
            parking_entered.set()
            await allow_park_finish.wait()
            await orig_park()

        actor._park_runtime = slow_park  # type: ignore[method-assign]
        await parking_entered.wait()
        await gw.handle_message(_msg("m2", "During park"))
        allow_park_finish.set()
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert _inbound_status(store, "m2") == "processed"
    finally:
        await gw.shutdown()


async def test_long_running_job_does_not_busy_spin(tmp_path: Path) -> None:
    class CountingKernel(TrackingKernel):
        def __init__(self, cwd: Path | None = None) -> None:
            super().__init__(cwd=cwd)
            self.bash_checks = 0

        def running_bash_count(self, timeout: float = 5.0) -> int:
            del timeout
            self.bash_checks += 1
            return 1

        async def wait_event(self, timeout: float | None = None) -> bool:
            if self.events:
                return True
            if timeout is not None and timeout > 0:
                await asyncio.sleep(timeout)
            return bool(self.events)

    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    kernels: list[CountingKernel] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-spin")
        ck = CountingKernel(cwd=tmp_path)
        rt.kernel = ck
        kernels.append(ck)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "running", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=0.05),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Start long job"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        await asyncio.sleep(0.3)
        assert kernels[0].bash_checks < 10
    finally:
        await gw.shutdown()


async def test_detached_job_rehydration_after_restart(tmp_path: Path, monkeypatch: Any) -> None:
    import json
    import os

    jobs_root = tmp_path / "jobs"
    job_dir = jobs_root / "job-1"
    job_dir.mkdir(parents=True)
    (job_dir / "meta.json").write_text(
        json.dumps({"pid": os.getpid(), "session_id": "sess-det", "command": "echo hi"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_root))
    registry = DetachedJobRegistry(lambda _: (None, {}))

    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    store.mark_channel_initialized("email:quartz@agentmail.to")
    store.upsert_thread(
        "email",
        "t-det",
        "sess-det",
        "Detached Job",
        last_message_id="m-orig",
        last_sender="owner@example.com",
    )
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    kernels: list[TrackingKernel] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, kernel = _make_runtime(tmp_path, resume_id or "sess-det")
        kernels.append(kernel)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "Detached done!", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
        detached_jobs_fn=registry.running_detached,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await _wait_until(lambda: len(kernels) == 1)
        kernels[0].events.append(
            {"event": "bash_done", "pid": 1234, "exit_code": 0, "duration": 1.2, "command": "echo hi", "tail": "hi"}
        )
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert adapter.sent[0].thread_id == "t-det"
        assert adapter.sent[0].recipient == "owner@example.com"
        assert adapter.sent[0].text == "Detached done!"
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_two_concurrent_threads_isolated_detached_jobs(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    kernels: dict[str, TrackingKernel] = {}

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        sid = resume_id or f"sess-{len(kernels) + 1}"
        rt, _, kernel = _make_runtime(tmp_path, sid)
        kernels[sid] = kernel
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        last_text = str(messages[-1]["content"])
        return f"ECHO:{last_text}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m-a1", "Alpha", thread_id="t-a"))
        await gw.handle_message(_msg("m-b1", "Beta", thread_id="t-b"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        by_thread = {r.thread_id: r.text for r in adapter.sent}
        assert "Alpha" in by_thread["t-a"] and "Beta" not in by_thread["t-a"]
        assert "Beta" in by_thread["t-b"] and "Alpha" not in by_thread["t-b"]
    finally:
        await gw.shutdown()


async def test_steering_during_persist_requeued_for_turn_2(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    turn_num = 0
    in_persist = asyncio.Event()
    release_persist = asyncio.Event()

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-persist-steer")
        orig_persist = rt.persist

        def slow_persist() -> None:
            orig_persist()
            if turn_num == 1:
                in_persist.set()
                import time as _t

                deadline = _t.monotonic() + 2.0
                while not release_persist.is_set() and _t.monotonic() < deadline:
                    _t.sleep(0.01)

        rt.persist = slow_persist  # type: ignore[method-assign]
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal turn_num
        del client, model, sys_prompt, kernel, kw
        turn_num += 1
        return f"Turn {turn_num}: {messages[-1]['content']}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First"))
        await _wait_until(in_persist.is_set)
        await gw.handle_message(_msg("m2", "Steered during persist"))
        release_persist.set()
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert "Steered during persist" in adapter.sent[1].text
        assert _inbound_status(store, "m2") == "processed"
    finally:
        await gw.shutdown()


async def test_steering_preserves_attachments_and_clears_partial_text(tmp_path: Path) -> None:
    view = ChannelTurnView()
    view.on_text_delta("partial before steering")
    assert view.streamed_any[0] is True
    view.on_steering("new info")
    assert view.final_text == ""
    assert view.streamed_any[0] is False

    class DownloadAdapter(FakeAdapter):
        async def download_attachment(
            self,
            message: InboundMessage,
            attachment: InboundAttachment,
            dest_dir: Path,
        ) -> Path | None:
            del message
            out = dest_dir / attachment.filename
            out.write_text("col\nval\n", encoding="utf-8")
            return out

    adapter = DownloadAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()
    steered: list[str] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-steer-att")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel
        started.set()
        sq = kw["steering_queue"]
        while not steered:
            while not sq.empty():
                steered.append(sq.get_nowait())
            await asyncio.sleep(0.01)
        return "Handled steered attachment", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Start"))
        await started.wait()
        m2 = InboundMessage(
            channel="email",
            thread_id="t1",
            message_id="m2",
            sender="owner@example.com",
            sender_name="Owner",
            subject="Re: Start",
            text="Check this csv",
            raw_text="Check this csv",
            timestamp="2026-12-23T00:00:01Z",
            attachments=(InboundAttachment(attachment_id="a1", filename="error.csv", content_type="text/csv"),),
            is_authenticated=True,
        )
        await gw.handle_message(m2)
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert steered and "error.csv" in steered[0]
        assert _inbound_status(store, "m2") == "processed"
        assert "m2" in adapter.processed
    finally:
        await gw.shutdown()


async def test_mobile_sig_abort_mid_turn_and_idle_stop_routes_normally(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()
    turn_num = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-abort-sig")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal turn_num
        del client, model, sys_prompt, kernel
        turn_num += 1
        if turn_num == 1:
            started.set()
            abort_event = kw["abort_event"]
            while not abort_event.is_set():
                await asyncio.sleep(0.01)
            raise asyncio.CancelledError
        return f"Idle stop handled: {messages[-1]['content']}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Long task"))
        await started.wait()
        await gw.handle_message(_msg("m2", "stop\n\n--\nSent from my iPhone"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert "Stopped" in adapter.sent[0].text
        assert _inbound_status(store, "m2") == "processed"

        await gw.handle_message(_msg("m3", "stop"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert "Idle stop handled" in adapter.sent[1].text
    finally:
        await gw.shutdown()


async def test_send_reply_failure_does_not_crash_actor_loop(tmp_path: Path) -> None:
    class FlakySendAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.fail_send = True

        async def send_reply(self, reply: OutboundReply) -> str | None:
            if self.fail_send:
                raise RuntimeError("SMTP down")
            return await super().send_reply(reply)

    adapter = FlakySendAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    kernels: list[TrackingKernel] = []
    calls = 0

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, kernel = _make_runtime(tmp_path, resume_id or "sess-flaky")
        kernels.append(kernel)
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        if calls == 1:
            raise RuntimeError("turn failed")
        return f"OK #{calls}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        # Turn 1 errors AND send_reply fails -> actor must stay alive.
        await gw.handle_message(_msg("m1", "First"))
        await _wait_until(lambda: calls == 1 and _inbound_status(store, "m1") == "error")
        # Cron wake while send_reply still fails -> actor must stay alive.
        kernels[0].events.append({"event": "cron_fire", "id": "c1", "schedule": "* * * * *", "prompt": "hi"})
        await _wait_until(lambda: calls == 2 and not kernels[0].events)
        # Once send_reply recovers, follow-up works.
        adapter.fail_send = False
        await gw.handle_message(_msg("m2", "Recover"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert adapter.sent[0].text == "OK #3"
    finally:
        await gw.shutdown()


async def test_session_locked_error_does_not_mark_processed_and_recovers(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    locked = True

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, session, _ = _make_runtime(tmp_path, resume_id or "sess-locked")
        if locked:

            def raise_locked() -> Any:
                raise SessionLockedError("active in terminal")

            session.acquire_lock = raise_locked  # type: ignore[method-assign]
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "Unlocked ok", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Hello"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert _inbound_status(store, "m1") == "locked"
        assert "m1" not in adapter.processed
        assert "active in a terminal" in adapter.sent[0].text
        assert "not been applied" in adapter.sent[0].text

        locked = False
        await gw.handle_message(_msg("m2", "Retry after close"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert _inbound_status(store, "m2") == "processed"
        assert adapter.sent[1].text == "Unlocked ok"
    finally:
        await gw.shutdown()


async def test_unsupported_media_modality_falls_back_to_extra_files(tmp_path: Path) -> None:
    class PdfAdapter(FakeAdapter):
        async def download_attachment(
            self,
            message: InboundMessage,
            attachment: InboundAttachment,
            dest_dir: Path,
        ) -> Path | None:
            del message
            out = dest_dir / attachment.filename
            out.write_bytes(b"%PDF-1.4 dummy")
            return out

    adapter = PdfAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    captured_content: list[Any] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _, _ = _make_runtime(tmp_path, resume_id or "sess-pdf")
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        captured_content.append(messages[-1]["content"])
        return "Got pdf path", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        m1 = InboundMessage(
            channel="email",
            thread_id="t1",
            message_id="m1",
            sender="owner@example.com",
            sender_name="Owner",
            subject="PDF",
            text="Read this",
            raw_text="Read this",
            timestamp="2026-12-23T00:00:00Z",
            attachments=(InboundAttachment(attachment_id="a1", filename="doc.pdf", content_type="application/pdf"),),
            is_authenticated=True,
        )
        with patch("quartz.channels.gateway.discovered_input_modalities", return_value=frozenset({"text", "image"})):
            await gw.handle_message(m1)
            await _wait_until(lambda: len(adapter.sent) == 1)
        assert isinstance(captured_content[0], str)
        assert "doc.pdf" in captured_content[0]
        assert "[attachments saved]" in captured_content[0]
    finally:
        await gw.shutdown()


async def test_empty_message_or_thread_id_dropped(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "s")[0],
    )
    try:
        await gw.handle_message(_msg("   ", "hello", thread_id="t1"))
        await gw.handle_message(_msg("m1", "hello", thread_id=""))
        assert gw._actors == {}
        assert store.list_threads() == []
    finally:
        await gw.shutdown()


async def test_gateway_default_config_reloads_config_json_between_threads(tmp_path: Path, monkeypatch: Any) -> None:
    import json

    import quartz.bootstrap as bootstrap
    import quartz.providers.openai as openai_mod
    import quartz.providers.selection as selection_mod

    home = tmp_path / "home"
    home.mkdir()
    sessions_dir = tmp_path / "sessions"
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SESSION_DIR", str(sessions_dir))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg_path))
    monkeypatch.delenv("MODEL", raising=False)
    monkeypatch.delenv("EFFORT", raising=False)

    monkeypatch.setattr(bootstrap, "KernelClient", lambda cwd=None, **_kw: TrackingKernel(cwd=cwd))
    monkeypatch.setattr(selection_mod, "list_logged_in_providers", lambda: ["deepseek", "openai"])
    monkeypatch.setattr(
        selection_mod,
        "resolve_provider_credentials",
        lambda p: ("sk-test", f"https://{p}.example.com/v1", "auth.json"),
    )
    monkeypatch.setattr(
        selection_mod,
        "resolve_effort",
        lambda _p, _m, override=None, **_kw: override or "medium",
    )

    class _StubClient:
        def __init__(self, **kw: Any) -> None:
            self.base_url = kw.get("base_url")

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _StubClient)

    cfg_path.write_text(
        json.dumps({"provider": "deepseek", "model": "deepseek-flash", "effort": "low"}),
        encoding="utf-8",
    )

    seen_configs: list[tuple[str | None, str, str]] = []

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del sys_prompt, kernel
        seen_configs.append((client.base_url, model, kw["effort"]))
        return f"Used {model}", messages, 2

    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, provider=None, model=None, effort=None, idle_timeout_s=5.0),
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First thread", thread_id="t1"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert adapter.sent[0].text == "Used deepseek-flash"
        assert seen_configs[-1] == ("https://deepseek.example.com/v1", "deepseek-flash", "low")
        rt1 = gw._actors["t1"].runtime
        assert rt1 is not None and (rt1.provider_name, rt1.model, rt1.effort) == ("deepseek", "deepseek-flash", "low")

        # Update config.json without restarting ChannelGateway.
        cfg_path.write_text(
            json.dumps({"provider": "openai", "model": "gpt-4.1", "effort": "high"}),
            encoding="utf-8",
        )

        await gw.handle_message(_msg("m2", "Second thread", thread_id="t2"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert adapter.sent[1].text == "Used gpt-4.1"
        assert seen_configs[-1] == ("https://openai.example.com/v1", "gpt-4.1", "high")
        rt2 = gw._actors["t2"].runtime
        assert rt2 is not None and (rt2.provider_name, rt2.model, rt2.effort) == ("openai", "gpt-4.1", "high")
    finally:
        await gw.shutdown()


async def test_initial_sync_does_not_execute_backlog_when_sse_event_arrives_during_seeding(tmp_path: Path) -> None:
    historical = _msg("m-backlog-1", "Old unread backlog message")
    events: list[str] = []

    class RacingSeedAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(self_address="quartz@example.internal")
            self.start_called = asyncio.Event()
            self.on_msg: MessageHandler | None = None

        async def start(self, on_message: MessageHandler) -> None:
            events.append("start")
            self.on_msg = on_message
            self.start_called.set()
            # Simulate an SSE event re-emitting the historical message as soon as start() connects.
            await on_message(historical)
            await asyncio.Event().wait()

        async def catch_up(self, on_message: MessageHandler) -> int:
            events.append("catch_up_start")
            await asyncio.sleep(0.05)
            await on_message(historical)
            events.append("catch_up_end")
            return 1

    adapter = RacingSeedAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    calls = 0

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        return "SHOULD NOT RUN", messages, 1

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, process_backlog=False),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-race")[0],
        loop_fn=loop_fn,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await adapter.start_called.wait()
        await asyncio.sleep(0.05)
        assert events == ["catch_up_start", "catch_up_end", "start"]
        assert store.is_channel_initialized("email:quartz@example.internal") is True
        assert _inbound_status(store, "m-backlog-1") == "skipped_history"
        assert calls == 0
        assert adapter.sent == []
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_transport_migration_agentmail_to_jmap_still_seeds_new_inbox_backlog(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = ChannelStore(db_path)
    # Simulate prior AgentMail initialization (both legacy plain key and scoped key).
    store.mark_channel_initialized("email")
    store.mark_channel_initialized("email:bot@agentmail.to")

    preexisting_jmap = _msg("jmap-old-1", "Pre-existing Stalwart email")
    live_jmap = _msg("jmap-live-1", "New email after migration")

    class JmapFakeAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(self_address="quartz@example.internal")
            self.on_msg: MessageHandler | None = None
            self.ready = asyncio.Event()

        async def start(self, on_message: MessageHandler) -> None:
            self.on_msg = on_message
            self.ready.set()
            await asyncio.Event().wait()

        async def catch_up(self, on_message: MessageHandler) -> int:
            await on_message(preexisting_jmap)
            return 1

    adapter = JmapFakeAdapter()
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    calls = 0

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal calls
        del client, model, sys_prompt, kernel, kw
        calls += 1
        return "Live JMAP reply", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, process_backlog=False),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-jmap")[0],
        loop_fn=loop_fn,
    )
    run_task = asyncio.create_task(gw.run())
    try:
        await adapter.ready.wait()
        assert store.is_channel_initialized("email:quartz@example.internal") is True
        assert _inbound_status(store, "jmap-old-1") == "skipped_history"
        assert calls == 0
        assert adapter.sent == []

        assert adapter.on_msg is not None
        await adapter.on_msg(live_jmap)
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert calls == 1
        assert adapter.sent[0].text == "Live JMAP reply"
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_proactive_outbound_binding_to_active_thread_session_does_not_self_lock(tmp_path: Path) -> None:
    adapter = FakeAdapter(self_address="quartz@example.internal")
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])

    active_locks: set[str] = set()
    sessions: dict[str, FakeSession] = {}

    class ExclusiveSession(FakeSession):
        def acquire_lock(self) -> Any:
            if self.id in active_locks:
                raise SessionLockedError(f"Session {self.id} already locked")
            active_locks.add(self.id)
            self.lock_acquired += 1
            session = self

            class _LockHandle:
                def release(self) -> None:
                    active_locks.discard(session.id)
                    session.lock_released += 1

            return _LockHandle()

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        sid = resume_id or "sess-shared-1"
        session = ExclusiveSession(sid)
        sessions[sid] = session
        kernel = TrackingKernel(cwd=tmp_path)
        rt = AgentRuntime(
            cwd=tmp_path,
            kernel=kernel,
            client=None,  # type: ignore[arg-type]
            provider_name="fake",
            model="fake-model",
            effort="low",
            system_prompt="sys",
            active_session=session,  # type: ignore[arg-type]
            messages=[],
            usage_stats=TurnUsage(),
            max_context_tokens=8000,
            compact_reserve_tokens=1000,
            keep_recent_tokens=2000,
        )
        return rt

    turn_started = asyncio.Event()
    release_turn = asyncio.Event()
    turn_idx = 0

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal turn_idx
        del client, model, sys_prompt, kernel, kw
        turn_idx += 1
        if turn_idx == 2:
            turn_started.set()
            await release_turn.wait()
        return f"Reply #{turn_idx}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=60.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        # Step 1: t_old creates sess-shared-1 and releases its per-turn lock once idle (enabling local quartz -r).
        await gw.handle_message(_msg("m1", "Start thread old", thread_id="t_old"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert "sess-shared-1" not in active_locks

        # Step 2: Proactive outbound binds t_new -> sess-shared-1.
        store.bind_outbound_thread(
            "email",
            "t_new",
            "sess-shared-1",
            "Proactive follow-up",
            recipient="owner@example.com",
            message_id="out-1",
        )

        # Step 3: User replies on t_new -> gateway parks idle t_old and resumes sess-shared-1 without self-lock!
        await gw.handle_message(_msg("m2", "Reply on new thread", thread_id="t_new"))
        await _wait_until(turn_started.is_set)
        assert gw._actors["t_old"].runtime is None
        assert _inbound_status(store, "m2") != "locked"

        # Step 4: While t_new is actively mid-turn, a reply on t_old reports busy in another email thread (NOT terminal).
        await gw.handle_message(_msg("m3", "Concurrent ping on old", thread_id="t_old"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert "busy handling another email thread" in adapter.sent[1].text
        assert "terminal" not in adapter.sent[1].text
        assert _inbound_status(store, "m3") == "locked"

        release_turn.set()
        await _wait_until(lambda: len(adapter.sent) == 3)
        assert adapter.sent[2].thread_id == "t_new"
        assert adapter.sent[2].text == "Reply #2"
        assert _inbound_status(store, "m2") == "processed"
    finally:
        await gw.shutdown()


async def test_shutdown_abort_reports_restart_instead_of_user_requested(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()

    async def blocking_loop(
        client: Any,
        model: str,
        sys_prompt: str,
        messages: list[dict[str, Any]],
        kernel: Any,
        **kw: Any,
    ):
        del client, model, sys_prompt, messages, kernel
        abort_event = kw["abort_event"]
        started.set()
        await abort_event.wait()
        from quartz.core.loop import TurnAborted

        raise TurnAborted("aborted")

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-sd")[0],
        loop_fn=blocking_loop,
    )
    await gw.handle_message(_msg("m-sd", "Long running work", thread_id="t-sd"))
    await _wait_until(started.is_set)
    # Trigger gateway shutdown abort (not user /stop)
    actor = gw._actors["t-sd"]
    assert actor._abort is not None
    actor._abort.trigger("gateway shutting down")
    await _wait_until(lambda: len(adapter.sent) == 1)
    assert "restarted or shut down" in adapter.sent[0].text
    assert "as requested" not in adapter.sent[0].text
    await gw.shutdown()


async def test_gateway_shutdown_during_active_turn_does_not_deadlock(tmp_path: Path) -> None:
    """gw.shutdown() during an active turn must exit promptly (not hang for idle_timeout_s) and not start queued mail."""
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()
    turn_calls = 0

    async def blocking_loop(
        client: Any,
        model: str,
        sys_prompt: str,
        messages: list[dict[str, Any]],
        kernel: Any,
        **kw: Any,
    ):
        nonlocal turn_calls
        del client, model, sys_prompt, messages, kernel
        turn_calls += 1
        abort_event = kw["abort_event"]
        started.set()
        await abort_event.wait()
        from quartz.core.loop import TurnAborted

        raise TurnAborted("aborted")

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=1800.0),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-live-sd")[0],
        loop_fn=blocking_loop,
    )
    await gw.handle_message(_msg("m-live-1", "Long running task", thread_id="t-live-sd"))
    await _wait_until(started.is_set)

    # Queue a second message directly on the actor inbox before calling gw.shutdown()
    actor = gw._actors["t-live-sd"]
    actor._inbox.put_nowait(_msg("m-live-2", "Queued follow-up", thread_id="t-live-sd"))

    # Call gw.shutdown() directly while turn #1 is blocked — must complete well under 3s (not 1800s!)
    await asyncio.wait_for(gw.shutdown(), timeout=3.0)
    assert turn_calls == 1
    assert len(adapter.sent) == 1
    assert "restarted or shut down" in adapter.sent[0].text
    assert "as requested" not in adapter.sent[0].text


async def test_user_stop_racing_with_gateway_shutdown_preserves_user_reason(tmp_path: Path) -> None:
    """If /stop arrives right before gw.shutdown(), preserve 'user cancelled via channel' reply and exit promptly."""
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    started = asyncio.Event()
    release_abort = asyncio.Event()

    async def blocking_loop(
        client: Any,
        model: str,
        sys_prompt: str,
        messages: list[dict[str, Any]],
        kernel: Any,
        **kw: Any,
    ):
        del client, model, sys_prompt, messages, kernel
        abort_event = kw["abort_event"]
        started.set()
        await abort_event.wait()
        await release_abort.wait()
        from quartz.core.loop import TurnAborted

        raise TurnAborted("aborted")

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=1800.0),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-race")[0],
        loop_fn=blocking_loop,
    )
    await gw.handle_message(_msg("m-race-1", "Long work", thread_id="t-race"))
    await _wait_until(started.is_set)

    # User sends /stop mid-turn, then shutdown begins before the turn unwinds
    await gw.handle_message(_msg("m-race-stop", "/stop", thread_id="t-race"))
    shutdown_task = asyncio.create_task(gw.shutdown())
    await asyncio.sleep(0.05)
    release_abort.set()
    await asyncio.wait_for(shutdown_task, timeout=3.0)

    assert len(adapter.sent) == 1
    assert "Stopped the current turn as requested." in adapter.sent[0].text


async def test_immediate_receipt_keywords_and_delayed_ack(tmp_path: Path) -> None:
    class KeywordAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.keyword_ops: list[tuple[str, dict[str, bool | None]]] = []

        async def set_keywords(self, message_id: str, keywords: dict[str, bool | None]) -> None:
            self.keyword_ops.append((message_id, dict(keywords)))

    adapter = KeywordAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"], max_replies_per_hour=1)
    release = asyncio.Event()

    async def slow_loop(
        client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any
    ):
        del client, model, sys_prompt, kernel, kw
        await release.wait()
        return "Final answer", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, ack_after_seconds=0.05),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-ack")[0],
        loop_fn=slow_loop,
    )
    try:
        await gw.handle_message(_msg("m-ack", "Run slow task"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert "Still working on this (session sess-ack)" in adapter.sent[0].text
        # Immediate receipt keywords set before turn finished
        assert adapter.keyword_ops[0] == ("m-ack", {"$seen": True, "$quartz_working": True})
        # Delayed ack must NOT consume the hourly reply quota (max_replies_per_hour=1)
        assert store.count_recent_outbound("email", "t1") == 0

        release.set()
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert adapter.sent[1].text == "Final answer"
        assert adapter.sent[1].html is not None and "quartz -r sess-ack" in adapter.sent[1].html
        await _wait_until(lambda: len(adapter.keyword_ops) >= 2)
        assert adapter.keyword_ops[-1] == ("m-ack", {"$quartz_working": None})
    finally:
        await gw.shutdown()


async def test_interim_segment_emailed_same_thread_and_stripped_from_final(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"], max_replies_per_hour=1)

    async def seg_loop(
        client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any
    ):
        view = kw["observer"]
        view.on_text_delta("Progress update one.\n")
        await _wait_until(lambda: len(adapter.sent) >= 1, timeout=5.0)
        view.on_text_delta("Final answer.")
        return "Progress update one.\nFinal answer.", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(
            cwd=tmp_path,
            idle_timeout_s=5.0,
            ack_after_seconds=0,
            interim_segment_quiet_seconds=0.05,
            interim_min_interval_seconds=0,
        ),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-seg")[0],
        loop_fn=seg_loop,
    )
    try:
        await gw.handle_message(_msg("m-seg", "Run task"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        interim, final = adapter.sent
        assert interim.text == "Progress update one."
        assert interim.thread_id == "t1"
        assert interim.in_reply_to == "m-seg"
        assert interim.recipient == "owner@example.com"
        assert interim.subject == "Re: Fwd: Quarterly check"
        # Already-emailed interim text is stripped from the final reply (no duplicate).
        assert final.text == "Final answer."
        # Like the delayed ack, interim updates do not consume the reply quota.
        assert store.count_recent_outbound("email", "t1") == 1
    finally:
        await gw.shutdown()


async def test_delayed_ack_failure_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class FlakyAdapter(FakeAdapter):
        async def send_reply(self, reply: OutboundReply) -> str | None:
            if "Still working on this" in reply.text:
                raise RuntimeError("jmap down")
            return await super().send_reply(reply)

    adapter = FlakyAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    release = asyncio.Event()

    async def slow_loop(
        client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any
    ):
        del client, model, sys_prompt, kernel, kw
        await release.wait()
        return "Final answer", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, ack_after_seconds=0.05),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-ack")[0],
        loop_fn=slow_loop,
    )
    try:
        with caplog.at_level(logging.WARNING, logger="quartz.channels.gateway"):
            await gw.handle_message(_msg("m-ackfail", "Run slow task"))
            await _wait_until(lambda: "Delayed ack email failed" in caplog.text)
            release.set()
            await _wait_until(lambda: len(adapter.sent) == 1)
            assert adapter.sent[0].text == "Final answer"
    finally:
        await gw.shutdown()


def test_effective_ack_after_seconds_config_fallback_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.settings import Settings

    cfg = GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0)
    monkeypatch.setattr("quartz.channels.gateway.load_settings", lambda: Settings(email_ack_after_seconds=123))
    assert cfg.effective_ack_after_seconds() == 123.0
    # Editing config takes effect on the next turn without recreating the gateway.
    monkeypatch.setattr("quartz.channels.gateway.load_settings", lambda: Settings(email_ack_after_seconds=0))
    assert cfg.effective_ack_after_seconds() == 0.0

    explicit = GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, ack_after_seconds=0.05)
    assert explicit.effective_ack_after_seconds() == 0.05


async def test_per_turn_session_lock_and_external_jsonl_reload(tmp_path: Path) -> None:
    from quartz.core.session import Session

    sessions_dir = tmp_path / "sessions"
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    seen_history_lengths: list[int] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        if resume_id:
            sess, msgs = Session.load(resume_id, sessions_dir=sessions_dir)
        else:
            sess, msgs = Session.create(tmp_path, sessions_dir=sessions_dir), []
        rt = AgentRuntime(
            cwd=tmp_path,
            kernel=TrackingKernel(cwd=tmp_path),
            client=None,  # type: ignore[arg-type]
            provider_name="fake",
            model="fake-model",
            effort="low",
            system_prompt="sys",
            active_session=sess,
            messages=msgs,
            usage_stats=TurnUsage(),
            max_context_tokens=8000,
            compact_reserve_tokens=1000,
            keep_recent_tokens=2000,
        )
        return rt

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        seen_history_lengths.append(len(messages))
        messages.append({"role": "assistant", "content": f"Turn {len(seen_history_lengths)}"})
        return f"Turn {len(seen_history_lengths)}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=60.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "Hello from email"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        actor = gw._actors["t1"]
        assert actor.runtime is not None
        sid = actor.runtime.active_session.id
        # Sent != unlocked: the reply is delivered inside _execute_turn, but the
        # per-turn session lock is released only afterwards, in
        # _handle_inbound_message's finally (after mtime sync + mark-processed).
        # Wait for handling to finish so the local takeover below does not race
        # the unlock — this flaked as SessionLockedError under load/in CI
        # (also red on main), ~1 in 12 runs locally.
        await _wait_until(lambda: not actor._handling_message)

        # Local takeover while actor is idle must succeed without SessionLockedError!
        local_sess, local_msgs = Session.load(sid, sessions_dir=sessions_dir)
        lock = local_sess.acquire_lock()
        try:
            local_msgs.append({"role": "user", "content": "local terminal prompt"})
            local_msgs.append({"role": "assistant", "content": "local terminal reply"})
            local_sess.save_messages(local_msgs)
            # Bump mtime explicitly so filesystem granularity never hides the write
            import os

            st = local_sess.jsonl_path.stat()
            os.utime(local_sess.jsonl_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        finally:
            lock.release()

        # Next email turn reloads the external local messages automatically!
        await gw.handle_message(_msg("m2", "Back to email"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert seen_history_lengths == [1, 5]  # 2 from turn1 + 2 local + 1 new user msg
    finally:
        await gw.shutdown()


async def test_rate_limit_skips_llm_and_sends_one_notice(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"], max_replies_per_hour=1)
    llm_calls = 0

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        nonlocal llm_calls
        del client, model, sys_prompt, kernel, kw
        llm_calls += 1
        return f"Reply #{llm_calls}", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0, max_replies_per_hour=1),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-rl")[0],
        loop_fn=loop_fn,
    )
    try:
        await gw.handle_message(_msg("m1", "First"))
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert llm_calls == 1

        # Second message hits rate limit -> LLM NOT called, ONE notice email sent
        await gw.handle_message(_msg("m2", "Second"))
        await _wait_until(lambda: len(adapter.sent) == 2)
        assert llm_calls == 1
        assert "Reply circuit breaker tripped (1 replies in 5m)" in adapter.sent[1].text

        # Third message still rate limited -> neither LLM nor a second notice sent
        await gw.handle_message(_msg("m3", "Third"))
        await _wait_until(lambda: _inbound_status(store, "m3") == "rate_limited")
        assert llm_calls == 1
        assert len(adapter.sent) == 2

        # Once replies age outside the 5m rolling window, normal replies resume automatically
        import time as _time

        old_ts = _time.time() - 360.0
        store._conn.execute("UPDATE outbox SET sent_at = ?", (old_ts,))
        store._conn.commit()
        await gw.handle_message(_msg("m4", "After 5m"))
        await _wait_until(lambda: len(adapter.sent) == 3)
        assert llm_calls == 2
    finally:
        await gw.shutdown()


async def test_skipped_or_failed_inbound_attachment_noted_in_prompt(tmp_path: Path) -> None:
    class FailingAttAdapter(FakeAdapter):
        async def download_attachment(
            self,
            message: InboundMessage,
            attachment: InboundAttachment,
            dest_dir: Path,
        ) -> Path | None:
            del message, dest_dir
            if attachment.filename == "boom.pdf":
                raise RuntimeError("disk full")
            return None

    adapter = FailingAttAdapter()
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.com"])
    captured_prompts: list[str] = []

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        captured_prompts.append(str(messages[-1]["content"]))
        return "Noted", messages, 2

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=lambda *, resume_id=None: _make_runtime(tmp_path, resume_id or "sess-att-skip")[0],
        loop_fn=loop_fn,
    )
    try:
        m = InboundMessage(
            channel="email",
            thread_id="t1",
            message_id="m-att",
            sender="owner@example.com",
            sender_name="Owner",
            subject="Files",
            text="Please read these",
            raw_text="Please read these",
            timestamp="2026-12-26T00:00:00Z",
            attachments=(
                InboundAttachment(attachment_id="a1", filename="huge.zip", content_type="application/zip"),
                InboundAttachment(attachment_id="a2", filename="boom.pdf", content_type="application/pdf"),
            ),
            is_authenticated=True,
        )
        await gw.handle_message(m)
        await _wait_until(lambda: len(adapter.sent) == 1)
        assert captured_prompts
        assert "[Note: Attachment(s) skipped:" in captured_prompts[0]
        assert "huge.zip" in captured_prompts[0]
        assert "boom.pdf" in captured_prompts[0]
    finally:
        await gw.shutdown()
