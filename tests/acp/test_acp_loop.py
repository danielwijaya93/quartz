"""Direct-loop tests: forwarding, binding persistence timing, fallback, abort."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.acp.config import acp_config_from_dict
from quartz.acp.manager import AgyManager
from quartz.acp.types import AgyResult
from quartz.channels.gateway import ChannelTurnView
from quartz.core.acp_loop import extract_prompt_blocks, make_direct_loop, make_direct_runtime_factory
from quartz.core.events import TurnObserver
from quartz.core.loop import TurnAborted
from quartz.core.session import Session
from quartz.core.turn import TurnStatus, run_interactive_turn

FAKE = Path(__file__).parent / "fake_agy.py"


class _Observer(TurnObserver):
    def __init__(self) -> None:
        self.text: list[str] = []
        self.tools: list[str] = []
        self.thinking: list[str] = []

    def on_text_delta(self, text: str) -> None:
        self.text.append(text)

    def on_thinking_delta(self, text: str) -> None:
        self.thinking.append(text)

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        self.tools.append(code)


class _SessionStub:
    def __init__(self) -> None:
        self.id = "q-session-1"
        self.acp_session_id: str | None = None
        self.acp_cwd: str | None = None
        self.acp_model: str | None = None
        self.acp_thought_level: str | None = None
        self.acp_mode: str | None = None
        self.binding_calls: list[dict[str, object]] = []

    def set_acp_binding(self, *, session_id, cwd, model=None, thought_level=None, mode=None) -> None:
        self.binding_calls.append(
            {"session_id": session_id, "cwd": cwd, "model": model, "thought_level": thought_level, "mode": mode}
        )
        self.acp_session_id = session_id
        self.acp_cwd = cwd
        self.acp_model = model
        self.acp_thought_level = thought_level
        self.acp_mode = mode

    def set_todos(self, todos):
        return todos


class _StubManager:
    def __init__(
        self,
        tmp_path: Path,
        *,
        stop_reason: str = "end_turn",
        abort_event: asyncio.Event | None = None,
        silent_first: bool = False,
    ) -> None:
        self._silent_first = silent_first
        self._prompt_number = 0
        self.config = acp_config_from_dict({})
        self._tmp = tmp_path
        self._stop_reason = stop_reason
        self._abort_event = abort_event
        self.prompt_calls: list[dict[str, object]] = []
        self.binding_seen_at_prompt: str | None = None
        self.session_ref: _SessionStub | None = None

    async def run_turn(
        self,
        key,
        blocks,
        *,
        cwd=None,
        settings=None,
        resume_session_id=None,
        on_binding=None,
        timeout=None,
        abort_event=None,
        on_update=None,
    ):
        self.last_ensure = {"key": key, "cwd": cwd, "settings": settings, "resume": resume_session_id}
        handle = SimpleNamespace(
            session_id="acp-sid-1", cwd=str(self._tmp), model="fake-model", thought_level="low", mode="plan"
        )
        if on_binding is not None:
            on_binding(handle)
        self.prompt_calls.append({"blocks": blocks, "session_id": handle.session_id})
        if self.session_ref is not None:
            self.binding_seen_at_prompt = self.session_ref.acp_session_id
        self._prompt_number += 1
        if self._silent_first and self._prompt_number == 1:
            return AgyResult(
                text="Completed 1 tool call(s); last: list-files",
                stop_reason=self._stop_reason,
                session_id=handle.session_id,
            )
        if on_update is not None:
            on_update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
            on_update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Read file", "kind": "read"})
            on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "agent reply"}})
        if self._abort_event is not None:
            self._abort_event.set()
        return AgyResult(text="agent reply", stop_reason=self._stop_reason, session_id=handle.session_id)


async def test_direct_loop_forwards_and_persists_binding_first(tmp_path: Path) -> None:
    manager = _StubManager(tmp_path)
    session = _SessionStub()
    manager.session_ref = session
    observer = _Observer()
    messages = [{"role": "user", "content": "fix the tests"}]
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    reply, updated, tokens = await loop(
        None,
        "ignored",
        "",
        messages,
        None,
        observer=observer,
        todo_sink=session,
    )
    assert reply == "agent reply"
    assert tokens == 0
    assert updated[-1] == {"role": "assistant", "content": "agent reply"}
    assert manager.binding_seen_at_prompt == "acp-sid-1"
    assert session.binding_calls[0]["session_id"] == "acp-sid-1"
    assert observer.text == ["agent reply"]
    assert observer.thinking == ["thinking"]
    assert observer.tools == ["Read file"]
    assert manager.prompt_calls[0]["blocks"] == [{"type": "text", "text": "fix the tests"}]


async def test_direct_loop_resumes_with_persisted_binding(tmp_path: Path) -> None:
    manager = _StubManager(tmp_path)
    session = _SessionStub()
    session.acp_session_id = "acp-old"
    session.acp_cwd = str(tmp_path)
    session.acp_model = "pinned-model"
    session.acp_thought_level = "low"
    session.acp_mode = "plan"
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    await loop(None, "ignored", "", [{"role": "user", "content": "hi"}], None, todo_sink=session)
    assert manager.last_ensure["resume"] == "acp-old"
    assert manager.last_ensure["settings"].model == "pinned-model"
    assert manager.last_ensure["settings"].mode is None  # mode follows live config, not the binding


async def test_bash_notice_turn_falls_back_to_agent_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _StubManager(tmp_path)
    called: dict[str, object] = {}

    async def _fake_agent_loop(*args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs
        return ("fallback reply", args[3], 7)

    monkeypatch.setattr("quartz.core.acp_loop.agent_loop", _fake_agent_loop)
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    messages = [{"role": "user", "content": "[bash-done pid=1] finished"}]
    reply, _updated, tokens = await loop(None, "m", "s", messages, None, todo_sink=_SessionStub())
    assert reply == "fallback reply"
    assert tokens == 7
    assert manager.prompt_calls == []


async def test_abort_appends_marker_and_raises(tmp_path: Path) -> None:
    abort = asyncio.Event()
    manager = _StubManager(tmp_path, stop_reason="cancelled", abort_event=abort)
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    messages = [{"role": "user", "content": "long task"}]
    with pytest.raises(TurnAborted):
        await loop(None, "m", "", messages, None, todo_sink=_SessionStub(), abort_event=abort)
    assert messages[-1] == {"role": "assistant", "content": "[aborted by user]"}


def test_extract_blocks_image_data_url() -> None:
    text, blocks = extract_prompt_blocks(
        [
            {"type": "text", "text": "look at this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        ]
    )
    assert text == "look at this"
    assert blocks[0] == {"type": "text", "text": "look at this"}
    assert blocks[1] == {"type": "image", "mimeType": "image/png", "data": "QUJD"}


async def test_direct_loop_end_to_end_with_fake_agent(tmp_path: Path) -> None:
    config = acp_config_from_dict({"mode": "plan", "thought_level": "low"})
    manager = AgyManager(tmp_path, config, command_argv=(sys.executable, str(FAKE), "--fake-behavior=echo"))
    try:
        loop = make_direct_loop(manager)
        session = _SessionStub()
        reply, updated, _tokens = await loop(
            None,
            "ignored",
            "",
            [{"role": "user", "content": "hello there"}],
            None,
            todo_sink=session,
        )
    finally:
        await manager.aclose()
    assert "echo: hello there" in reply
    assert session.acp_session_id is not None and session.acp_session_id.startswith("fake-session-")
    assert updated[-1]["content"] == reply


async def test_silent_turn_returns_manager_fallback_without_followup(tmp_path: Path) -> None:
    manager = _StubManager(tmp_path, silent_first=True)
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    messages = [{"role": "user", "content": "list files and count them"}]
    reply, updated, _tokens = await loop(None, "m", "", messages, None, todo_sink=_SessionStub())
    assert reply.startswith("Completed 1 tool call(s)")
    assert len(manager.prompt_calls) == 1  # no follow-up prompt is sent
    assert updated[-1] == {"role": "assistant", "content": reply}


async def test_direct_runtime_factory_runs_without_llm_or_kernel(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    factory = make_direct_runtime_factory(tmp_path, sessions_dir=sessions_dir)
    rt = factory()
    assert rt.client is None
    assert rt.provider_name == "acp"
    rt.messages.append({"role": "user", "content": "hello direct"})

    config = acp_config_from_dict({"mode": "plan", "thought_level": "low"})
    manager = AgyManager(tmp_path, config, command_argv=(sys.executable, str(FAKE), "--fake-behavior=echo"))
    try:
        view = ChannelTurnView()
        outcome = await run_interactive_turn(rt, view, loop_fn=make_direct_loop(manager))
    finally:
        await manager.aclose()

    assert outcome.status is TurnStatus.OK
    assert "echo: hello direct" in view.final_text
    loaded, msgs = Session.load(rt.active_session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id is not None and loaded.acp_session_id.startswith("fake-session-")
    assert msgs[-1]["content"] == view.final_text

    resumed_rt = factory(resume_id=rt.active_session.id)
    assert resumed_rt.active_session.acp_session_id == loaded.acp_session_id
    assert len(resumed_rt.messages) == 2
    resumed_rt.kernel.interrupt()
    resumed_rt.kernel.close()


async def test_direct_loop_surfaces_warnings_in_reply(tmp_path: Path) -> None:
    class _WarnManager(_StubManager):
        async def run_turn(self, key, blocks, **kwargs):
            res = await super().run_turn(key, blocks, **kwargs)
            return AgyResult(
                text=res.text,
                stop_reason=res.stop_reason,
                session_id=res.session_id,
                warnings=("thought level 'xhigh' unavailable; using 'high'",),
            )

    manager = _WarnManager(tmp_path)
    view = ChannelTurnView()
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    messages = [{"role": "user", "content": "check warnings"}]
    reply, updated, _tokens = await loop(None, "m", "", messages, None, observer=view, todo_sink=_SessionStub())
    assert "[Note: thought level 'xhigh' unavailable; using 'high']" in reply
    assert "[Note: thought level 'xhigh' unavailable; using 'high']" in view.final_text
    assert updated[-1]["content"] == reply


async def test_direct_loop_handles_steering_queue_mid_turn(tmp_path: Path) -> None:
    from quartz.core.loop import SteeringQueue

    turn1_started = asyncio.Event()
    calls: list[list[dict[str, object]]] = []

    class _SteerableManager(_StubManager):
        async def run_turn(self, key, blocks, *, abort_event=None, on_update=None, **kwargs):
            calls.append(list(blocks))
            if len(calls) == 1:
                turn1_started.set()
                assert abort_event is not None
                await abort_event.wait()
                return AgyResult(text="", stop_reason="cancelled", session_id="acp-sid-1")
            if on_update is not None:
                on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "steered ok"}})
            return AgyResult(text="steered ok", stop_reason="end_turn", session_id="acp-sid-1")

    manager = _SteerableManager(tmp_path)
    sq = SteeringQueue()
    view = ChannelTurnView()
    loop = make_direct_loop(manager)  # type: ignore[arg-type]
    messages = [{"role": "user", "content": "initial slow task"}]
    task = asyncio.create_task(
        loop(None, "m", "", messages, None, observer=view, steering_queue=sq, todo_sink=_SessionStub())
    )
    await turn1_started.wait()
    sq.put_nowait("actually do this instead")
    reply, updated, _ = await asyncio.wait_for(task, timeout=5.0)
    assert len(calls) == 2
    assert calls[1] == [{"type": "text", "text": "actually do this instead"}]
    assert reply == "steered ok"
    assert updated[-1] == {"role": "assistant", "content": "steered ok"}


async def test_acp_direct_gateway_multi_turn_idle_loop_does_not_crash(tmp_path: Path) -> None:
    from quartz.channels.gateway import ChannelGateway, GatewayConfig
    from quartz.channels.guard import InboundGuard
    from quartz.channels.store import ChannelStore
    from quartz.channels.types import InboundMessage, OutboundReply

    class _MemAdapter:
        name = "email"
        self_address = "agy@example.internal"

        def __init__(self) -> None:
            self.sent: list[OutboundReply] = []
            self.processed: list[str] = []

        async def start(self, on_message):
            await asyncio.Event().wait()

        async def catch_up(self, on_message):
            return 0

        async def send_reply(self, reply: OutboundReply) -> str | None:
            self.sent.append(reply)
            return f"s-{len(self.sent)}"

        async def send_new_thread(self, message):
            raise NotImplementedError

        async def mark_processed(self, message: InboundMessage) -> None:
            self.processed.append(message.message_id)

        async def download_attachment(self, message, attachment, dest_dir):
            return None

        async def close(self) -> None:
            pass

    adapter = _MemAdapter()
    store = ChannelStore(tmp_path / "agy-state.db")
    guard = InboundGuard(self_address=adapter.self_address, allowlist=["owner@example.internal"])
    config = acp_config_from_dict({"mode": "plan", "thought_level": "low"})
    manager = AgyManager(tmp_path, config, command_argv=(sys.executable, str(FAKE), "--fake-behavior=echo"))
    gw = ChannelGateway(
        adapter=adapter,  # type: ignore[arg-type]
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=make_direct_runtime_factory(tmp_path, sessions_dir=tmp_path / "sessions"),
        loop_fn=make_direct_loop(manager),
    )

    def _inbound(mid: str, text: str) -> InboundMessage:
        return InboundMessage(
            channel="email",
            thread_id="t-direct-1",
            message_id=mid,
            sender="owner@example.internal",
            sender_name="Owner",
            subject="Direct ACP",
            text=text,
            raw_text=text,
            timestamp="2026-12-26T00:00:00Z",
            is_authenticated=True,
        )

    try:
        await gw.handle_message(_inbound("m1", "first turn"))
        deadline = asyncio.get_running_loop().time() + 10.0
        while len(adapter.sent) < 1 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert len(adapter.sent) == 1
        assert "echo:" in adapter.sent[0].text and "first turn" in adapter.sent[0].text

        # Let actor enter idle wait loop (_NullKernel.has_pending_events + wait_event)
        await asyncio.sleep(0.15)
        actor = gw._actors["t-direct-1"]
        assert actor._task is not None and not actor._task.done()

        # Turn 2 must succeed without actor crashing on _NullKernel!
        await gw.handle_message(_inbound("m2", "second turn"))
        deadline = asyncio.get_running_loop().time() + 10.0
        while len(adapter.sent) < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert len(adapter.sent) == 2
        assert "echo:" in adapter.sent[1].text and "second turn" in adapter.sent[1].text
    finally:
        await gw.shutdown()
        await manager.aclose()
