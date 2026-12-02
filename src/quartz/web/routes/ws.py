"""WebSocket `/ws` route and frame dispatcher."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from quartz.bots.approvals import ApprovalBroker
from quartz.bots.mention import MentionRouteError, QuartzChannelAdapter, resolve_bot_mention
from quartz.bots.store import BotStore
from quartz.core.event_bus import SessionEvent
from quartz.settings import load_settings
from quartz.web.auth import WS_AUTH_CLOSE_CODE, extract_ws_token, verify_token
from quartz.web.context import (
    MAX_FRAME_BYTES,
    AlreadyReported,
    AppContext,
    attachments_from_raw,
    command_payload,
    is_allowed_origin,
    remember_workspace,
)
from quartz.web.schemas import (
    CLIENT_FRAME_TYPES,
    ActiveSessionDismissFrame,
    ActiveSessionsClearReadFrame,
    BotApprovalResponseFrame,
    CancelFrame,
    CommandFrame,
    HelloFrame,
    LoadSessionFrame,
    NewSessionFrame,
    NotificationsReadFrame,
    PermissionResponseFrame,
    PingFrame,
    PromptFrame,
    SetBackgroundCheckEveryFrame,
    SetProgressEveryFrame,
    SetRichUiFrame,
    SetSandboxFrame,
    SteerFrame,
    TrustProjectFrame,
    WatcherActionFrame,
    WatcherConfigureFrame,
    parse_client_frame,
)
from quartz.web.session import SessionManager, TurnBusyError, WebSession, resolve_cwd
from quartz.web.sidebar import SidebarStore, default_chats_dir


class _ConnState:
    """Per-WebSocket active session pointer."""

    def __init__(self) -> None:
        self.session: WebSession | None = None


@dataclasses.dataclass(frozen=True)
class _DispatchContext:
    manager: SessionManager
    conn: _ConnState
    app: FastAPI
    push: Callable[[dict[str, Any]], None]
    sidebar: Callable[[], SidebarStore]
    bot_store: BotStore | None = None
    approval_broker: ApprovalBroker | None = None


def _err(push: Callable[[dict[str, Any]], None], message: str, *, fatal: bool = False) -> None:
    push({"type": "error", "message": message, "fatal": fatal})


def _switch_connection(
    conn: _ConnState, target: WebSession, push: Callable[[dict[str, Any]], None], app: FastAPI
) -> None:
    """Move this WebSocket connection to `target` without retiring the old session."""
    if conn.session is not target:
        if conn.session is not None:
            conn.session.detach(push)
        target.attach(push)
        conn.session = target
    app.state.session = target


async def _ensure_conn_session(
    ctx: _DispatchContext,
    cwd: Path | None = None,
) -> WebSession:
    if ctx.conn.session is not None and ctx.conn.session.built:
        return ctx.conn.session
    try:
        target = await ctx.manager.aensure_default_session(cwd)
    except Exception as exc:
        _err(ctx.push, f"{exc.__class__.__name__}: {exc}", fatal=True)
        raise AlreadyReported from exc
    _switch_connection(ctx.conn, target, ctx.push, ctx.app)
    return target


def _replay_live_turn(
    session: WebSession, snapshot: dict[str, Any], push: Callable[[dict[str, Any]], None]
) -> None:
    if not snapshot.get("turnRunning") or session.turn_id is None:
        return
    push({"type": "turn_start", "turnId": session.turn_id})
    if session.turn_status:
        push({"type": "status", "label": session.turn_status})


def _sync_session_rich_ui_prompt(
    session: WebSession,
    manager: SessionManager,
    loaded: Any,
    explicit_append: str | None = None,
    *,
    allow_explicit: bool = False,
    clear_when_off: bool = True,
) -> None:
    session_rich_ui = getattr(session.runtime.active_session, "rich_ui", None)
    if session_rich_ui is False:
        session.set_system_prompt_append("")
        return
    effective = session_rich_ui if session_rich_ui is not None else bool(loaded.rich_ui)
    cleaned = (explicit_append or "").strip()
    if allow_explicit and explicit_append is not None:
        if cleaned:
            manager.cache_rich_ui_prompt(cleaned)
        session.set_system_prompt_append(cleaned)
        return
    if effective:
        if cleaned:
            manager.cache_rich_ui_prompt(cleaned)
        prompt = cleaned or manager.rich_ui_prompt
        if prompt:
            session.set_system_prompt_append(prompt)
    elif clear_when_off:
        session.set_system_prompt_append("")


def _settings_payload(loaded: Any) -> dict[str, Any]:
    return {
        "notifications": loaded.notifications,
        "notifyTurn": loaded.notify_turn,
        "notifyApproval": loaded.notify_approval,
        "notifyBackground": loaded.notify_background,
        "notifyError": loaded.notify_error,
        "richUi": loaded.rich_ui,
    }


async def _push_session_bootstrap(
    ctx: _DispatchContext,
    session: WebSession,
    *,
    include_settings: Any | None = None,
    replay_live: bool = True,
) -> None:
    snapshot = await session.asnapshot()
    if include_settings is not None:
        snapshot["settings"] = _settings_payload(include_settings)
    snapshot["watcher"] = ctx.manager.watcher.state_payload(session.runtime.active_session.id)
    ctx.push(snapshot)
    if replay_live:
        _replay_live_turn(session, snapshot, ctx.push)
    ctx.push({"type": "active_sessions_state", "items": ctx.manager.active_sessions_items()})


# ----------------------------------------------------------- per-frame handlers


async def _handle_ping(ctx: _DispatchContext, _frame: PingFrame) -> None:
    ctx.push({"type": "pong"})


async def _handle_hello(ctx: _DispatchContext, frame: HelloFrame) -> None:
    session: WebSession | None = None
    if isinstance(frame.session_id, str) and frame.session_id.strip():
        with contextlib.suppress(Exception):
            session = await ctx.manager.aget_or_load_session(frame.session_id.strip())
    if session is None:
        session = await _ensure_conn_session(ctx, resolve_cwd(frame.cwd, ctx.manager.cwd))
    else:
        _switch_connection(ctx.conn, session, ctx.push, ctx.app)
    await asyncio.to_thread(remember_workspace, ctx.sidebar, session)
    loaded = await asyncio.to_thread(load_settings)
    _sync_session_rich_ui_prompt(
        session, ctx.manager, loaded, frame.system_prompt_append, allow_explicit=True
    )
    await _push_session_bootstrap(ctx, session, include_settings=loaded, replay_live=True)


async def _handle_prompt(ctx: _DispatchContext, frame: PromptFrame) -> None:
    text = frame.text.strip()
    images = attachments_from_raw([img.model_dump(by_alias=True) for img in (frame.images or [])])
    if not text and not images:
        _err(ctx.push, "Empty prompt.")
        return
    session = await _ensure_conn_session(ctx)
    if session.has_pending_permission:
        _err(ctx.push, "Waiting for permission approval. Allow or reject the pending request first.")
        return
    if session.turn_running:
        _err(ctx.push, "A turn is already running. Press Esc to abort it.")
        return
    prompt_text = text
    mention_resolution = None
    if ctx.bot_store is not None:
        try:
            mention_resolution = resolve_bot_mention(
                text,
                bot_store=ctx.bot_store,
                session_id=session.runtime.active_session.id,
            )
        except MentionRouteError as exc:
            _err(ctx.push, str(exc))
            return
    if mention_resolution is not None:
        if not mention_resolution.prompt and not images:
            _err(ctx.push, f"Empty prompt for @{mention_resolution.bot.id}.")
            return
        prompt_text = mention_resolution.prompt
        session.set_bot_scope(mention_resolution.scope)
    else:
        session.set_bot_scope(None)

    loop = asyncio.get_running_loop()
    session.bind_loop(loop)
    ctx.manager.watcher.bind_loop(loop)
    ctx.manager.event_bus.publish(
        SessionEvent(kind="user_message", session_id=session.runtime.active_session.id)
    )
    if mention_resolution is not None:
        session.emit(
            {
                "type": "bot_mention_routed",
                "botId": mention_resolution.bot.id,
                "botName": mention_resolution.bot.name,
                "sessionId": mention_resolution.bot_session_id,
            }
        )
    session.start_turn(prompt_text, images)


async def _handle_steer(ctx: _DispatchContext, frame: SteerFrame) -> None:
    if text := frame.text.strip():
        (await _ensure_conn_session(ctx)).steer(text)


async def _handle_cancel(ctx: _DispatchContext, _frame: CancelFrame) -> None:
    (await _ensure_conn_session(ctx)).cancel()


async def _handle_command(ctx: _DispatchContext, frame: CommandFrame) -> None:
    session = await _ensure_conn_session(ctx)
    before = (session.runtime.active_session.id, session.runtime.model, session.runtime.effort)
    ok, result = await session.run_command_async(frame.name, frame.arg or "")
    ctx.push(
        {"type": "command_result", "name": frame.name.lstrip("/"), "ok": ok, "result": command_payload(result)}
    )
    if session.runtime.active_session.id != before[0]:
        _sync_session_rich_ui_prompt(session, ctx.manager, await asyncio.to_thread(load_settings))
    if (session.runtime.active_session.id, session.runtime.model, session.runtime.effort) != before:
        ctx.push(await session.asnapshot())


async def _handle_new_session(ctx: _DispatchContext, frame: NewSessionFrame) -> None:
    if frame.cwd is not None:
        chats_dir = default_chats_dir()
        try:
            if Path(frame.cwd).expanduser().resolve() == chats_dir:
                chats_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError, ValueError):
            pass
    resolved_cwd = None if frame.cwd is None else resolve_cwd(frame.cwd, ctx.manager.cwd)
    session = await ctx.manager.acreate_session(resolved_cwd)
    _switch_connection(ctx.conn, session, ctx.push, ctx.app)
    await asyncio.to_thread(remember_workspace, ctx.sidebar, session)
    loaded = await asyncio.to_thread(load_settings)
    _sync_session_rich_ui_prompt(
        session, ctx.manager, loaded, frame.system_prompt_append, clear_when_off=False
    )
    await _push_session_bootstrap(ctx, session, replay_live=False)


async def _handle_load_session(ctx: _DispatchContext, frame: LoadSessionFrame) -> None:
    session_id = frame.session_id.strip()
    if not session_id:
        _err(ctx.push, "Missing sessionId.")
        return
    session = await ctx.manager.aget_or_load_session(session_id)
    _switch_connection(ctx.conn, session, ctx.push, ctx.app)
    loaded = await asyncio.to_thread(load_settings)
    _sync_session_rich_ui_prompt(session, ctx.manager, loaded, frame.system_prompt_append)
    await _push_session_bootstrap(ctx, session, replay_live=True)


async def _handle_trust_project(ctx: _DispatchContext, _frame: TrustProjectFrame) -> None:
    session = await _ensure_conn_session(ctx)
    await session.atrust_current_project()
    ctx.push(await session.asnapshot())


async def _handle_set_sandbox(ctx: _DispatchContext, frame: SetSandboxFrame) -> None:
    session = await _ensure_conn_session(ctx)
    await session.aset_sandbox(frame.enabled)
    session.emit(await session.asnapshot())


async def _handle_set_rich_ui(ctx: _DispatchContext, frame: SetRichUiFrame) -> None:
    session = await _ensure_conn_session(ctx)
    prompt = (frame.system_prompt_append or "").strip()
    if frame.enabled:
        if prompt:
            ctx.manager.cache_rich_ui_prompt(prompt)
        else:
            prompt = ctx.manager.rich_ui_prompt
    await session.aset_rich_ui(frame.enabled, prompt)
    session.emit(await session.asnapshot())


async def _handle_set_progress_every(ctx: _DispatchContext, frame: SetProgressEveryFrame) -> None:
    session = await _ensure_conn_session(ctx)
    try:
        await session.aset_progress_every(frame.value)
    except ValueError as exc:
        _err(ctx.push, str(exc))
        return
    session.emit(await session.asnapshot())


async def _handle_set_background_check_every(
    ctx: _DispatchContext, frame: SetBackgroundCheckEveryFrame
) -> None:
    session = await _ensure_conn_session(ctx)
    try:
        await session.aset_background_check_every(frame.value)
    except ValueError as exc:
        _err(ctx.push, str(exc))
        return
    session.emit(await session.asnapshot())


async def _handle_permission_response(
    ctx: _DispatchContext, frame: PermissionResponseFrame
) -> None:
    session = await _ensure_conn_session(ctx)
    request_id = frame.request_id.strip()
    if not request_id:
        _err(ctx.push, "Missing requestId.")
        return
    session.resolve_permission(request_id, frame.decision.strip())


async def _handle_bot_approval_response(
    ctx: _DispatchContext, frame: BotApprovalResponseFrame
) -> None:
    request_id = frame.request_id.strip()
    if not request_id:
        _err(ctx.push, "Missing requestId.")
        return
    if ctx.approval_broker is None:
        _err(ctx.push, "Approval broker is not configured.")
        return

    def _emit_to_session(target_session_id: str, payload: dict[str, Any]) -> None:
        target = ctx.manager.get_session(target_session_id) if target_session_id else None
        if target is not None:
            target.emit(payload)
        elif ctx.conn.session is not None:
            ctx.conn.session.emit(payload)
        else:
            ctx.push(payload)

    adapter = QuartzChannelAdapter(_emit_to_session, approval_broker=ctx.approval_broker)
    adapter.resolve_approval(request_id, frame.decision, actor="quartz_ui")


async def _handle_active_session_dismiss(
    ctx: _DispatchContext, frame: ActiveSessionDismissFrame
) -> None:
    session_id = frame.session_id.strip()
    if not session_id:
        _err(ctx.push, "Missing sessionId.")
        return
    ctx.manager.dismiss_active_session(session_id)


async def _handle_active_sessions_clear_read(
    ctx: _DispatchContext, _frame: ActiveSessionsClearReadFrame
) -> None:
    ctx.manager.clear_read_active_sessions()


async def _handle_notifications_read(
    ctx: _DispatchContext, _frame: NotificationsReadFrame
) -> None:
    ctx.manager.broadcast_notifications_cleared()


async def _handle_watcher_configure(
    ctx: _DispatchContext, frame: WatcherConfigureFrame
) -> None:
    session = await _ensure_conn_session(ctx)
    sid = session.runtime.active_session.id
    delay = float(frame.delay_seconds) if frame.delay_seconds is not None else None
    if frame.mode == "goal" and frame.goal is not None:
        ctx.manager.watcher.set_goal(
            sid,
            frame.goal,
            max_turns=frame.max_turns,
            delay_seconds=delay,
            prompt_template=frame.prompt_template,
        )
    else:
        ctx.manager.watcher.configure_session(
            sid,
            mode=frame.mode,
            goal=frame.goal,
            prompt_template=frame.prompt_template,
            delay_seconds=delay,
            max_turns=frame.max_turns,
        )


async def _handle_watcher_action(ctx: _DispatchContext, frame: WatcherActionFrame) -> None:
    session = await _ensure_conn_session(ctx)
    sid = session.runtime.active_session.id
    if frame.action == "continue_now":
        await ctx.manager.watcher.continue_now(sid)
    elif frame.action == "cancel_countdown":
        ctx.manager.watcher.cancel_countdown(sid)
    elif frame.action == "pause":
        ctx.manager.watcher.pause(sid, reason="paused by user")
    elif frame.action == "resume":
        ctx.manager.watcher.resume(sid)
    elif frame.action == "clear":
        ctx.manager.watcher.clear_goal(sid)


_FrameHandler = Callable[[_DispatchContext, Any], Awaitable[None]]

_FRAME_HANDLERS: dict[type[Any], _FrameHandler] = {
    PingFrame: _handle_ping,
    HelloFrame: _handle_hello,
    PromptFrame: _handle_prompt,
    SteerFrame: _handle_steer,
    CancelFrame: _handle_cancel,
    CommandFrame: _handle_command,
    NewSessionFrame: _handle_new_session,
    LoadSessionFrame: _handle_load_session,
    TrustProjectFrame: _handle_trust_project,
    SetSandboxFrame: _handle_set_sandbox,
    SetRichUiFrame: _handle_set_rich_ui,
    SetProgressEveryFrame: _handle_set_progress_every,
    SetBackgroundCheckEveryFrame: _handle_set_background_check_every,
    PermissionResponseFrame: _handle_permission_response,
    BotApprovalResponseFrame: _handle_bot_approval_response,
    ActiveSessionDismissFrame: _handle_active_session_dismiss,
    ActiveSessionsClearReadFrame: _handle_active_sessions_clear_read,
    NotificationsReadFrame: _handle_notifications_read,
    WatcherConfigureFrame: _handle_watcher_configure,
    WatcherActionFrame: _handle_watcher_action,
}


async def _dispatch(
    manager: SessionManager,
    conn: _ConnState,
    app: FastAPI,
    socket: WebSocket,
    message: dict[str, Any],
    push: Callable[[dict[str, Any]], None],
    sidebar: Callable[[], SidebarStore],
    bot_store: BotStore | None = None,
    approval_broker: ApprovalBroker | None = None,
) -> None:
    """Route one client frame. Every failure becomes an `error` frame, never a 500."""
    del socket
    kind = message.get("type")
    if not isinstance(kind, str) or kind not in CLIENT_FRAME_TYPES:
        _err(push, f"Unknown frame type: {kind}")
        return
    try:
        frame = parse_client_frame(message)
    except ValidationError as exc:
        _err(push, f"Invalid frame: {exc}")
        return

    handler = _FRAME_HANDLERS.get(type(frame))
    if handler is None:
        _err(push, f"Unknown frame type: {kind}")
        return

    ctx = _DispatchContext(
        manager=manager,
        conn=conn,
        app=app,
        push=push,
        sidebar=sidebar,
        bot_store=bot_store,
        approval_broker=approval_broker,
    )
    try:
        await handler(ctx, frame)
    except WebSocketDisconnect:
        raise
    except AlreadyReported:
        return
    except TurnBusyError as exc:
        _err(push, str(exc))
    except Exception as exc:
        _err(push, f"{exc.__class__.__name__}: {exc}")


@contextlib.asynccontextmanager
async def _open_ws_stream(
    socket: WebSocket, ctx: AppContext
) -> AsyncIterator[Callable[[dict[str, Any]], None] | None]:
    """Validate origin/auth, accept the WebSocket, and run a background writer task."""
    if not is_allowed_origin(socket.headers.get("origin"), socket.headers.get("host"), dev=ctx.dev):
        await socket.close(code=1008)
        yield None
        return
    if ctx.auth_token is not None and not verify_token(extract_ws_token(socket), ctx.auth_token):
        await socket.close(code=WS_AUTH_CLOSE_CODE, reason="Unauthorized")
        yield None
        return
    await socket.accept()
    outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2048)
    loop = asyncio.get_running_loop()
    closing = False
    close_task: asyncio.Task[None] | None = None

    async def write() -> None:
        nonlocal closing
        while True:
            frame = await outbox.get()
            try:
                await socket.send_text(json.dumps(frame, ensure_ascii=False))
            except Exception:
                closing = True
                with contextlib.suppress(Exception):
                    await socket.close(code=1011, reason="Write failed")
                return

    writer = asyncio.create_task(write())

    async def _close_stalled() -> None:
        with contextlib.suppress(Exception):
            await socket.close(code=1013, reason="Slow consumer")

    def _enqueue(frame: dict[str, Any]) -> None:
        nonlocal closing, close_task
        if closing:
            return
        try:
            outbox.put_nowait(frame)
        except asyncio.QueueFull:
            closing = True
            writer.cancel()
            close_task = asyncio.create_task(_close_stalled())

    def push(frame: dict[str, Any]) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_enqueue, frame)

    try:
        yield push
    finally:
        closing = True
        writer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await writer
        if close_task is not None:
            if not close_task.done():
                close_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await close_task


def create_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    manager = ctx.manager

    @router.websocket("/ws")
    async def websocket(socket: WebSocket) -> None:
        async with _open_ws_stream(socket, ctx) as push:
            if push is None:
                return
            conn = _ConnState()
            manager.register_sink(push)
            try:
                while True:
                    raw = await socket.receive_text()
                    if len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
                        _err(push, "Frame too large.")
                        continue
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        _err(push, "Malformed JSON frame.")
                        continue
                    if not isinstance(message, dict):
                        _err(push, "Frame must be an object.")
                        continue
                    await _dispatch(
                        manager,
                        conn,
                        socket.app,
                        socket,
                        message,
                        push,
                        ctx.sidebar,
                        bot_store=ctx.bot_store,
                        approval_broker=ctx.approval_broker,
                    )
            except WebSocketDisconnect:
                pass
            finally:
                manager.unregister_sink(push)
                if conn.session is not None:
                    conn.session.detach(push)

    @router.websocket("/ws/notifications")
    async def websocket_notifications(socket: WebSocket) -> None:
        """Read-only alert stream for Android's native background service."""
        async with _open_ws_stream(socket, ctx) as push:
            if push is None:
                return
            manager.add_notification_listener(push)
            try:
                loaded = await asyncio.to_thread(load_settings)
                push({"type": "settings_state", **_settings_payload(loaded)})
                while True:
                    await socket.receive_text()
            except WebSocketDisconnect:
                pass
            finally:
                manager.remove_notification_listener(push)

    return router
