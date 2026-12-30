"""Client & live progress tracker for quartz-mail's scoped local status socket."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_STATUS_SOCKET = "/run/quartz-mail/status.sock"
DEFAULT_SUDO_REQ_SOCK = "/var/run/quartz-sudo/req.sock" if sys.platform == "darwin" else "/run/quartz-sudo/req.sock"
DEFAULT_FLUSH_INTERVAL_S = 1.5
DEFAULT_SUDO_POLL_INTERVAL_S = 2.0
MAX_VISIBLE_STEPS = 12
MAX_STEP_TEXT_CHARS = 120

_PENDING_LINE_RE = re.compile(r"\bpending\s+([a-zA-Z0-9_-]{8,})\s+(https?://[^\s\"'<>]+)", re.IGNORECASE)
_APPROVE_URL_RE = re.compile(r"(https?://[^\s\"'<>]+/r/([a-zA-Z0-9_-]{8,}))")


def default_status_socket_path() -> str:
    env = os.environ.get("QUARTZ_MAIL_STATUS_SOCKET", "").strip()
    return env or DEFAULT_STATUS_SOCKET


def default_status_url() -> str:
    return os.environ.get("QUARTZ_MAIL_STATUS_URL", "").strip().rstrip("/")


def load_status_token() -> str:
    token_file = os.environ.get("QUARTZ_MAIL_STATUS_TOKEN_FILE", "").strip()
    if token_file:
        try:
            return Path(token_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.environ.get("QUARTZ_MAIL_STATUS_TOKEN", "").strip()


def format_agent_display_name(self_address: str, *, acp_direct: bool = False) -> str:
    local = self_address.strip().split("@", 1)[0].lower()
    if local == "agy" or acp_direct:
        return "Agy"
    if local == "macmini":
        return "Mac Mini"
    if local == "quartz" or not local:
        return "Quartz"
    return local.replace("-", " ").replace("_", " ").title()


def _is_safe_sudo_url(raw: str) -> bool:
    u = raw.strip()
    return u.startswith(("https://", "http://localhost", "http://127.0.0.1", "http://[::1]"))


@dataclass(slots=True)
class ProgressStep:
    state: str  # done | active | pending | error
    text: str


@dataclass(slots=True)
class ProgressApproval:
    url: str
    binary: str = ""
    reason: str = ""
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"url": self.url}
        if self.binary:
            out["binary"] = self.binary
        if self.reason:
            out["reason"] = self.reason
        if self.expires_at:
            out["expires_at"] = self.expires_at
        return out


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 5.0) -> None:
        super().__init__("unix", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class StatusClient:
    """Talks to quartz-mail's scoped local Unix socket or remote token-authenticated HTTP API."""

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        remote_url: str | None = None,
        bearer_token: str | None = None,
    ) -> None:
        self.socket_path = (socket_path if socket_path is not None else default_status_socket_path()).strip()
        self.remote_url = (remote_url if remote_url is not None else default_status_url()).strip().rstrip("/")
        self.bearer_token = (bearer_token if bearer_token is not None else load_status_token()).strip()

    def available(self) -> bool:
        if self.remote_url and self.bearer_token:
            return True
        return bool(self.socket_path) and Path(self.socket_path).exists()

    def _request_sync(self, method: str, path: str, payload: dict[str, Any]) -> None:
        if not self.available():
            return
        body = json.dumps(payload).encode("utf-8")
        if self.remote_url and self.bearer_token:
            subpath = path.removeprefix("/v1")
            url = f"{self.remote_url}{subpath}"
            req = urllib.request.Request(
                url,
                data=body,
                method=method,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.bearer_token}",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    resp.read()
                    if resp.status >= 400:
                        raise RuntimeError(f"status API {method} {url} HTTP {resp.status}")
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"status API {method} {url} HTTP {exc.code}") from exc
            return
        conn = _UnixHTTPConnection(self.socket_path, timeout=5.0)
        try:
            conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            if resp.status >= 400:
                raise RuntimeError(f"status socket {method} {path} HTTP {resp.status}")
        finally:
            conn.close()

    async def set_status(self, rfc_message_id: str, status: str) -> None:
        msg_id = rfc_message_id.strip()
        if not msg_id:
            return
        await asyncio.to_thread(
            self._request_sync,
            "POST",
            "/v1/status",
            {"rfc_message_id": msg_id, "status": status.strip()},
        )

    async def upsert_progress(self, payload: dict[str, Any]) -> None:
        if not str(payload.get("rfc_message_id", "")).strip():
            return
        await asyncio.to_thread(self._request_sync, "POST", "/v1/progress", payload)

    async def delete_progress(self, rfc_message_id: str) -> None:
        msg_id = rfc_message_id.strip()
        if not msg_id:
            return
        await asyncio.to_thread(
            self._request_sync,
            "DELETE",
            "/v1/progress",
            {"rfc_message_id": msg_id},
        )


def _sudo_ipc_call_sync(sock_path: str, payload: dict[str, Any], timeout: float = 3.0) -> dict[str, Any] | None:
    if not Path(sock_path).exists():
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(sock_path)
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except OSError, json.JSONDecodeError:
        return None
    finally:
        sock.close()


def _enrich_approval(app: ProgressApproval, info: dict[str, Any]) -> None:
    if not app.binary:
        b = str(info.get("resolved_binary") or info.get("binary") or "").strip()
        if b:
            app.binary = b
    if not app.reason:
        r = str(info.get("reason") or "").strip()
        if r:
            app.reason = r
    if not app.expires_at:
        exp = info.get("expires_in")
        if isinstance(exp, (int, float)) and exp > 0:
            app.expires_at = f"{int(exp)}s"


def detect_sudo_approval(output: str) -> tuple[str, ProgressApproval] | None:
    """Detect a quartz sudo pending approval prompt in tool output."""
    trimmed = output.strip()
    if not trimmed:
        return None

    brace = trimmed.find("{")
    if brace >= 0:
        try:
            obj = json.loads(trimmed[brace:])
            if isinstance(obj, dict):
                req_id = str(obj.get("request_id") or "").strip()
                url = str(obj.get("url") or "").strip()
                if req_id and _is_safe_sudo_url(url):
                    app = ProgressApproval(url=url)
                    _enrich_approval(app, obj)
                    return req_id, app
        except json.JSONDecodeError:
            pass

    m = _PENDING_LINE_RE.search(trimmed)
    if m:
        req_id = m.group(1)
        url = m.group(2).rstrip(".,);]")
        if _is_safe_sudo_url(url):
            return req_id, ProgressApproval(url=url)

    m = _APPROVE_URL_RE.search(trimmed)
    if m:
        url = m.group(1).rstrip(".,);]")
        req_id = m.group(2)
        if _is_safe_sudo_url(url):
            return req_id, ProgressApproval(url=url)

    return None


def summarize_ipython_code(code: str) -> str:
    """Extract a concise human-readable step title from an ipython tool call."""
    for raw_line in code.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            comment = line.lstrip("#").strip()
            if comment:
                return _truncate_step(comment)
            continue
        return _truncate_step(line)
    return "Running code…"


def _truncate_step(text: str) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= MAX_STEP_TEXT_CHARS:
        return cleaned
    return cleaned[: MAX_STEP_TEXT_CHARS - 1] + "…"


class ProgressTracker:
    """Streams live tool steps and quartz sudo approvals for a single email turn."""

    def __init__(
        self,
        sink: StatusClient,
        *,
        rfc_message_id: str,
        agent_name: str = "Quartz",
        agent_email: str = "",
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
        sudo_poll_interval_s: float = DEFAULT_SUDO_POLL_INTERVAL_S,
        sudo_status_fn: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._sink = sink
        self._rfc_message_id = rfc_message_id.strip()
        self._agent_name = agent_name
        self._agent_email = agent_email
        self._flush_interval_s = max(0.05, flush_interval_s)
        self._sudo_poll_interval_s = max(0.05, sudo_poll_interval_s)
        self._sudo_status_fn = sudo_status_fn or (
            lambda req_id: _sudo_ipc_call_sync(DEFAULT_SUDO_REQ_SOCK, {"action": "status", "request_id": req_id})
        )
        self._sudo_list_pending_fn = lambda: _sudo_ipc_call_sync(DEFAULT_SUDO_REQ_SOCK, {"action": "list_pending"})

        self._steps: list[ProgressStep] = []
        self._step_index: dict[str, int] = {}
        self._status_line = "Working…"
        self._approval: ProgressApproval | None = None
        self._approval_req_id = ""
        self._seen_sudo: set[str] = set()
        self._resolved_sudo: set[str] = set()
        self._sync_watcher_on = False

        self._last_flush = 0.0
        self._dirty = False
        self._closed = False
        self._flush_task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()
        self._in_flight: set[asyncio.Task[None]] = set()
        self._watcher_tasks: set[asyncio.Task[None]] = set()

    @property
    def pending_approval_req_id(self) -> str:
        return self._approval_req_id if self._approval is not None else ""

    def start(self) -> None:
        if self._closed or not self._rfc_message_id:
            return
        self._schedule_flush(immediate=True)

    def record_tool_call(self, tool_call_id: str, code: str) -> None:
        if self._closed or not self._rfc_message_id:
            return
        key = tool_call_id or f"step-{len(self._steps) + 1}"
        title = summarize_ipython_code(code)
        if key in self._step_index:
            step = self._steps[self._step_index[key]]
            step.state = "active"
            step.text = title
        else:
            self._step_index[key] = len(self._steps)
            self._steps.append(ProgressStep(state="active", text=title))
        self._dirty = True
        self._schedule_flush(immediate=False)
        lower = code.lower()
        if not self._sync_watcher_on and "sudo req" in lower and "--async" not in lower:
            self._sync_watcher_on = True
            task = asyncio.create_task(self._watch_sync_sudo())
            self._watcher_tasks.add(task)
            task.add_done_callback(self._watcher_tasks.discard)

    async def _watch_sync_sudo(self) -> None:
        try:
            await asyncio.sleep(0.35)
            while not self._closed:
                res = await asyncio.to_thread(self._sudo_list_pending_fn)
                if res and res.get("ok"):
                    for item in res.get("requests") or ():
                        if not isinstance(item, dict):
                            continue
                        rid = str(item.get("request_id") or "").strip()
                        url = str(item.get("url") or "").strip()
                        if rid and _is_safe_sudo_url(url):
                            app = ProgressApproval(url=url)
                            _enrich_approval(app, item)
                            self._activate_sudo_approval(rid, app)
                            return
                if not any(s.state == "active" for s in self._steps):
                    return
                await asyncio.sleep(self._sudo_poll_interval_s)
        finally:
            self._sync_watcher_on = False

    def record_tool_result(self, tool_call_id: str, *, ok: bool, output: str = "") -> None:
        if self._closed or not self._rfc_message_id:
            return
        if tool_call_id in self._step_index:
            self._steps[self._step_index[tool_call_id]].state = "done" if ok else "error"
            self._dirty = True
            self._schedule_flush(immediate=False)

        if output:
            detected = detect_sudo_approval(output)
            if detected is not None:
                req_id, approval = detected
                self._activate_sudo_approval(req_id, approval)

    def _activate_sudo_approval(self, req_id: str, approval: ProgressApproval) -> None:
        if self._closed or req_id in self._seen_sudo or req_id in self._resolved_sudo:
            return
        self._seen_sudo.add(req_id)
        task = asyncio.create_task(self._enrich_and_watch_sudo(req_id, approval))
        self._watcher_tasks.add(task)
        task.add_done_callback(self._watcher_tasks.discard)

    async def _enrich_and_watch_sudo(self, req_id: str, approval: ProgressApproval) -> None:
        info = await asyncio.to_thread(self._sudo_status_fn, req_id)
        if info:
            st = str(info.get("status") or "")
            if st and st != "pending":
                self._resolved_sudo.add(req_id)
                return
            _enrich_approval(approval, info)

        if self._closed:
            return
        self._approval = approval
        self._approval_req_id = req_id
        self._status_line = "Waiting for biometric approval"
        self._dirty = True
        self._schedule_flush(immediate=True)

        while not self._closed:
            await asyncio.sleep(self._sudo_poll_interval_s)
            if self._closed:
                return
            res = await asyncio.to_thread(self._sudo_status_fn, req_id)
            if not res:
                continue
            st = str(res.get("status") or "")
            if (st and st != "pending") or (res.get("ok") is False):
                self._resolved_sudo.add(req_id)
                if self._approval_req_id == req_id:
                    self._approval = None
                    self._approval_req_id = ""
                    self._status_line = "Working…"
                    self._dirty = True
                    self._schedule_flush(immediate=True)
                return

    def _build_payload(self) -> dict[str, Any]:
        status = "qz-needs-approval" if self._approval is not None else "qz-running"
        if not self._steps:
            steps = [{"state": "active", "text": "Processing your request…"}]
        elif len(self._steps) <= MAX_VISIBLE_STEPS:
            steps = [{"state": s.state, "text": s.text} for s in self._steps]
        else:
            trimmed = len(self._steps) - (MAX_VISIBLE_STEPS - 1)
            steps = [{"state": "done", "text": f"Completed {trimmed} earlier step(s)"}]
            steps.extend({"state": s.state, "text": s.text} for s in self._steps[trimmed:])

        payload: dict[str, Any] = {
            "rfc_message_id": self._rfc_message_id,
            "agent_name": self._agent_name,
            "agent_email": self._agent_email,
            "status_line": self._status_line,
            "status": status,
            "steps": steps,
        }
        if self._approval is not None:
            payload["approval"] = self._approval.to_dict()
        return payload

    def _schedule_flush(self, *, immediate: bool) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if immediate or (now - self._last_flush >= self._flush_interval_s and self._flush_task is None):
            if self._flush_task is not None and not self._flush_task.done():
                self._flush_task.cancel()
                self._flush_task = None
            self._spawn_flush()
            return
        if self._flush_task is None or self._flush_task.done():
            wait = max(0.05, self._flush_interval_s - (now - self._last_flush))
            self._flush_task = asyncio.create_task(self._delayed_flush(wait))

    async def _delayed_flush(self, wait_s: float) -> None:
        try:
            await asyncio.sleep(wait_s)
        except asyncio.CancelledError:
            return
        self._flush_task = None
        if self._dirty and not self._closed:
            self._spawn_flush()

    def _spawn_flush(self) -> None:
        if self._closed:
            return
        payload = self._build_payload()
        self._dirty = False
        self._last_flush = time.monotonic()
        task = asyncio.create_task(self._do_flush(payload))
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _do_flush(self, payload: dict[str, Any]) -> None:
        async with self._flush_lock:
            try:
                await self._sink.upsert_progress(payload)
            except Exception:
                logger.warning("channels: progress upsert failed for %s", self._rfc_message_id, exc_info=True)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        for task in list(self._watcher_tasks):
            if not task.done():
                task.cancel()
        for task in list(self._watcher_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in list(self._in_flight):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def format_sudo_resolution_prompt(req_id: str, res: dict[str, Any]) -> str:
    """Build the automatic continuation prompt when a post-turn quartz sudo request resolves."""
    status = str(res.get("status") or "resolved")
    raw_result = res.get("result")
    result_map: dict[str, Any] = raw_result if isinstance(raw_result, dict) else res
    ec = result_map.get("exit_code")
    header = f"[quartz-sudo] Request {req_id} resolved with status: {status}"
    if ec is not None:
        header += f" (exit_code={ec})"
    lines = [header]
    stdout = str(result_map.get("stdout") or "").strip()
    stderr = str(result_map.get("stderr") or "").strip()
    err = str(result_map.get("error") or "").strip()
    if stdout:
        lines.append(f"stdout:\n{stdout}")
    if stderr:
        lines.append(f"stderr:\n{stderr}")
    if err:
        lines.append(f"error: {err}")
    lines.append("\nContinue automatically with any remaining steps or report the final result.")
    return "\n".join(lines)


def spawn_post_turn_approval_watcher(
    sink: StatusClient,
    *,
    rfc_message_id: str,
    req_id: str,
    poll_interval_s: float = DEFAULT_SUDO_POLL_INTERVAL_S,
    timeout_s: float = 360.0,
    sudo_status_fn: Callable[[str], dict[str, Any] | None] | None = None,
    on_resolved: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> asyncio.Task[None]:
    """Keep qz-needs-approval alive after a turn ends until approved/denied/expired."""
    status_fn = sudo_status_fn or (
        lambda rid: _sudo_ipc_call_sync(DEFAULT_SUDO_REQ_SOCK, {"action": "status", "request_id": rid})
    )

    async def _watch() -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval_s)
            res = await asyncio.to_thread(status_fn, req_id)
            if not res:
                continue
            st = str(res.get("status") or "")
            if (st and st != "pending") or (res.get("ok") is False):
                try:
                    await sink.delete_progress(rfc_message_id)
                except Exception:
                    logger.warning(
                        "channels: post-approval delete_progress failed for %s", rfc_message_id, exc_info=True
                    )
                if on_resolved is not None:
                    try:
                        await on_resolved(req_id, res)
                    except Exception:
                        logger.warning("channels: post-approval auto-resume failed for %s", req_id, exc_info=True)
                    return
                next_status = "qz-error" if st in ("denied", "expired", "failed") else "qz-done"
                try:
                    await sink.set_status(rfc_message_id, next_status)
                except Exception:
                    logger.warning("channels: post-approval set_status failed for %s", rfc_message_id, exc_info=True)
                return

    return asyncio.create_task(_watch(), name=f"channel-sudo-watch-{req_id}")
