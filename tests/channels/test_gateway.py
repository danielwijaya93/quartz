"""Unit tests for ChannelGateway, ThreadActor, and ChannelTurnView."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

from quartz.channels.gateway import ChannelGateway, GatewayConfig
from quartz.channels.guard import InboundGuard
from quartz.channels.store import ChannelStore
from quartz.channels.types import InboundAttachment, InboundMessage, MessageHandler, OutboundReply
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.kernel.base import CellResult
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
