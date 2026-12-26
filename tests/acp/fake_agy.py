"""Fake ACP agent server for tests: stdio NDJSON JSON-RPC.

Implements the subset of ACP v1 the Quartz client uses, modeled on
observed wire shapes from a real agent. Behavior is selected with a
`--fake-behavior=<name>` argv flag: `echo` (default), `permission`,
`long` (until cancelled), or `big` (one oversized notification).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import threading

_SESSION_OPTIONS = {
    "model": {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "fake-base",
        "options": [
            {"value": "fake-base", "name": "Fake Base"},
            {"value": "fake-alt", "name": "Fake Alt"},
        ],
    },
    "thought_level": {
        "id": "thought_level",
        "name": "Thinking Level",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [
            {"value": "low", "name": "Low"},
            {"value": "high", "name": "High"},
        ],
    },
    "mode": {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "type": "select",
        "currentValue": "default",
        "options": [
            {"value": "default", "name": "Default"},
            {"value": "accept-edits", "name": "Accept edits"},
            {"value": "auto", "name": "Auto"},
            {"value": "plan", "name": "Plan"},
        ],
    },
}


class FakeAgent:
    def __init__(self, behavior: str) -> None:
        self.behavior = behavior
        self._write_lock = asyncio.Lock()
        self._counter = 0
        self._sessions: dict[str, dict[str, str]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._reverse_pending: dict[str, asyncio.Future[dict]] = {}
        self._init_count = 0
        self._tasks: set[asyncio.Task[None]] = set()

    async def send(self, obj: dict) -> None:
        line = (json.dumps(obj) + chr(10)).encode("utf-8")
        async with self._write_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    async def notify_update(self, session_id: str, update: dict) -> None:
        await self.send(
            {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": update}}
        )

    def _options(self, session_id: str) -> list[dict]:
        state = self._sessions.get(session_id, {})
        out = []
        for key, template in _SESSION_OPTIONS.items():
            item = dict(template)
            item["options"] = list(template["options"])
            if key in state:
                item["currentValue"] = state[key]
            out.append(item)
        return out

    def _session_result(self, session_id: str) -> dict:
        return {
            "sessionId": session_id,
            "models": {
                "availableModels": [
                    {"modelId": "fake-base-high", "name": "Fake Base (High)"},
                    {"modelId": "fake-alt-low", "name": "Fake Alt (Low)"},
                ],
                "currentModelId": "fake-base-high",
            },
            "modes": {
                "currentModeId": self._sessions.get(session_id, {}).get("mode", "default"),
                "availableModes": [
                    {"id": "default", "name": "Default"},
                    {"id": "accept-edits", "name": "Accept edits"},
                    {"id": "auto", "name": "Auto"},
                    {"id": "plan", "name": "Plan"},
                ],
            },
            "configOptions": self._options(session_id),
        }

    async def handle(self, msg: dict) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method is None:
            fut = self._reverse_pending.pop(str(req_id), None)
            if fut is not None and not fut.done():
                payload = msg.get("result") if isinstance(msg.get("result"), dict) else {"error": msg.get("error")}
                fut.set_result(payload)
            return
        if method == "initialize":
            self._init_count += 1
            if self.behavior == "strict-init" and self._init_count > 1:
                await self.send(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "already initialized"}}
                )
                return
            await self.send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {"name": "Fake ACP Server", "version": "0-test"},
                        "authMethods": [{"id": "oauth-personal", "name": "Continue with Google"}],
                        "agentCapabilities": {"loadSession": True},
                    },
                }
            )
        elif method == "session/new":
            self._counter += 1
            sid = f"fake-session-{self._counter}"
            self._sessions[sid] = {}
            self._cancel_events[sid] = asyncio.Event()
            await self.send({"jsonrpc": "2.0", "id": req_id, "result": self._session_result(sid)})
        elif method == "session/resume":
            sid = str(params.get("sessionId") or "")
            if sid == "missing-session":
                await self.send(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": f"Session not found: {sid}"}}
                )
                return
            if sid not in self._sessions:
                # Simulate a fresh process that lost in-memory state:
                # resume still works off the persisted id, but settings
                # reset to defaults (observed real-agent behavior).
                self._sessions[sid] = {}
                self._cancel_events[sid] = asyncio.Event()
            await self.send({"jsonrpc": "2.0", "id": req_id, "result": self._session_result(sid)})
        elif method == "session/set_config_option":
            sid = str(params.get("sessionId") or "")
            config_id = str(params.get("configId") or "")
            value = str(params.get("value") or "")
            valid = [o["value"] for o in _SESSION_OPTIONS.get(config_id, {}).get("options", [])]
            if sid not in self._sessions or value not in valid:
                await self.send(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "invalid config value"}}
                )
                return
            self._sessions[sid][config_id] = value
            await self.send(
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": self._options(sid)}}
            )
        elif method == "session/set_mode":
            sid = str(params.get("sessionId") or "")
            self._sessions.setdefault(sid, {})["mode"] = str(params.get("modeId") or "default")
            await self.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/prompt":
            await self._prompt(req_id, params)
        elif method == "session/close":
            await self.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/cancel":
            sid = str(params.get("sessionId") or "")
            event = self._cancel_events.get(sid)
            if event is not None:
                event.set()
            for fut in self._reverse_pending.values():
                if not fut.done():
                    fut.set_result({"outcome": {"outcome": "cancelled"}})
        elif req_id is not None:
            await self.send(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"unknown method {method}"}}
            )

    async def _prompt(self, req_id: object, params: dict) -> None:
        sid = str(params.get("sessionId") or "")
        blocks = params.get("prompt") or []
        prompt_text = " ".join(
            str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        )
        cancel_event = self._cancel_events.setdefault(sid, asyncio.Event())
        cancel_event.clear()
        await self.notify_update(sid, {"sessionUpdate": "usage_update", "used": 10, "size": 1000})
        if self.behavior == "big":
            await self.notify_update(
                sid,
                {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [{"name": "big", "description": "x" * 200_000}],
                },
            )
        if self.behavior in ("permission", "permission-opaque"):
            await self.notify_update(
                sid,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "name": "run_command",
                    "args": {"CommandLine": "run fake tests"},
                    "status": "in_progress",
                    "kind": "execute",
                    "title": "run fake tests",
                },
            )
            fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
            self._reverse_pending["perm-1"] = fut
            options = (
                [
                    {"optionId": "opt-42", "kind": "allow_once", "name": "Approve once"},
                    {"optionId": "opt-99", "kind": "reject_once", "name": "Reject"},
                ]
                if self.behavior == "permission-opaque"
                else [
                    {"optionId": "allow", "name": "Allow"},
                    {"optionId": "deny", "name": "Deny"},
                ]
            )
            await self.send(
                {
                    "jsonrpc": "2.0",
                    "id": "perm-1",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": sid,
                        "toolCall": {"toolCallId": "call-1", "title": "run fake tests", "kind": "execute"},
                        "options": options,
                    },
                }
            )
            decision: dict = {}
            with contextlib.suppress(TimeoutError):
                decision = await asyncio.wait_for(fut, timeout=10)
            outcome = decision.get("outcome") if isinstance(decision, dict) else None
            allowed = isinstance(outcome, dict) and outcome.get("outcome") == "selected" 
            await self.notify_update(
                sid,
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call-1",
                    "name": "run_command",
                    "status": "completed" if allowed else "failed",
                    "kind": "execute",
                    "title": "run fake tests",
                },
            )
        if self.behavior == "hang":
            await asyncio.sleep(3600)
            return
        if self.behavior == "reverse-unknown":
            fut2: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
            self._reverse_pending["rev-1"] = fut2
            await self.send(
                {
                    "jsonrpc": "2.0",
                    "id": "rev-1",
                    "method": "fs/read_text_file",
                    "params": {"sessionId": sid, "path": "/nonexistent"},
                }
            )
            reply: dict = {}
            with contextlib.suppress(TimeoutError):
                reply = await asyncio.wait_for(fut2, timeout=5)
            code = (reply.get("error") or {}).get("code") if isinstance(reply.get("error"), dict) else None
            await self.notify_update(
                sid,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"echo: {prompt_text} reverse-code:{code}"},
                },
            )
            await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return
        if self.behavior == "long":
            for _ in range(150):
                if cancel_event.is_set():
                    await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                    return
                await self.notify_update(
                    sid,
                    {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "working... "}},
                )
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=0.2)
                except TimeoutError:
                    continue
                await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                return
        await self.notify_update(
            sid,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"echo: {prompt_text}"},
            },
        )
        await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        def _reader() -> None:
            for raw in sys.stdin.buffer:
                line = raw.strip()
                if line:
                    loop.call_soon_threadsafe(queue.put_nowait, line)

        threading.Thread(target=_reader, daemon=True).start()
        while True:
            line = await queue.get()
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                task = asyncio.create_task(self.handle(msg))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)


def main() -> None:
    if "--fake-ignore-sigterm" in sys.argv:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    behavior = "echo"
    for arg in sys.argv[1:]:
        if arg.startswith("--fake-behavior="):
            behavior = arg.split("=", 1)[1]
    asyncio.run(FakeAgent(behavior).run())


if __name__ == "__main__":
    main()
