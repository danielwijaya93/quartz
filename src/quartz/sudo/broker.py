"""Privileged root sudo broker daemon (``quartz-sudo-broker.service``).

Runs as ``root`` with ``PrivateNetwork=yes`` (zero network access).
Responsibilities:
- Accept command requests on ``req.sock`` (verifying ``SO_PEERCRED`` uid).
- Validate binary path, arguments, and snapshot non-root file-argument SHA-256s.
- Maintain a single in-memory pending request (restart fails closed) with
  monotonic expiry, attempt cap, cooldown on deny/lockout, and hourly rate cap.
- Generate WebAuthn challenges cryptographically bound to the exact command hash.
- Verify WebAuthn (Passkey) assertions itself against ``credentials.json``.
- Re-verify binary ownership and file-argument hashes immediately before ``execve``.
- Execute with no shell, ``/root`` cwd, minimal env, ``/dev/null`` stdin, bounded
  64 KiB stdout/stderr tails, process-group timeout kill, and ``RLIMIT_*`` caps.
- Write a structured JSONL audit log (never logging challenges or secrets).
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import json
import logging
import os
import resource
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quartz.sudo.protocol import (
    AUDIT_LOG,
    CONFIG_FILE,
    CREDENTIALS_FILE,
    CTRL_SOCK,
    DEFAULT_CMD_TIMEOUT_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_EXEC_CWD,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_HASH_FILE_BYTES,
    DEFAULT_MAX_REQUESTS_PER_HOUR,
    DEFAULT_OUTPUT_TAIL_BYTES,
    DEFAULT_PORT,
    DEFAULT_TIMEOUT_SECONDS,
    DENY_COOLDOWN_SECONDS,
    MAX_PENDING_REQUESTS,
    REQ_SOCK,
    TRUSTED_BIN_DIRS,
    ValidationError,
    canonical_command_hash,
    recv_json_line,
    send_json_line,
    snapshot_file_arguments,
    validate_command,
    verify_file_snapshots,
)
from quartz.sudo.webauthn import (
    SUPPORTED_COSE_ALGS,
    WebAuthnError,
    b64url_encode,
    load_credentials,
    save_credentials,
    verify_assertion,
    verify_registration,
)

log = logging.getLogger("quartz.sudo.broker")

FIXED_ENV: dict[str, str] = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
    "PAGER": "cat",
    "SYSTEMD_PAGER": "cat",
    "GIT_PAGER": "cat",
    "NO_COLOR": "1",
}


@dataclass
class BrokerConfig:
    rp_id: str
    origin: str
    allowed_uids: list[int]
    req_sock: Path = REQ_SOCK
    ctrl_sock: Path = CTRL_SOCK
    credentials_file: Path = CREDENTIALS_FILE
    audit_log: Path = AUDIT_LOG
    request_timeout_s: int = DEFAULT_TIMEOUT_SECONDS
    cmd_timeout_s: int = DEFAULT_CMD_TIMEOUT_SECONDS
    cooldown_s: int = DEFAULT_COOLDOWN_SECONDS
    deny_cooldown_s: int = DENY_COOLDOWN_SECONDS
    max_pending: int = MAX_PENDING_REQUESTS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    max_requests_per_hour: int = DEFAULT_MAX_REQUESTS_PER_HOUR
    output_tail_bytes: int = DEFAULT_OUTPUT_TAIL_BYTES
    max_hash_file_bytes: int = DEFAULT_MAX_HASH_FILE_BYTES
    trusted_dirs: tuple[str, ...] = TRUSTED_BIN_DIRS
    check_root_ownership: bool = True
    exec_cwd: str = DEFAULT_EXEC_CWD
    web_group: str = "sudobroker"
    req_group: str = ""

    @classmethod
    def from_file(cls, path: Path) -> BrokerConfig:
        data = json.loads(path.read_text(encoding="utf-8"))
        rp_id = str(data["rp_id"])
        port = int(data.get("port", DEFAULT_PORT))
        origin = str(data.get("origin") or f"https://{rp_id}:{port}")
        return cls(
            rp_id=rp_id,
            origin=origin,
            allowed_uids=[int(u) for u in data.get("allowed_uids", [])],
            req_sock=Path(data.get("req_sock", REQ_SOCK)),
            ctrl_sock=Path(data.get("ctrl_sock", CTRL_SOCK)),
            credentials_file=Path(data.get("credentials_file", CREDENTIALS_FILE)),
            audit_log=Path(data.get("audit_log", AUDIT_LOG)),
            request_timeout_s=int(data.get("request_timeout_s", DEFAULT_TIMEOUT_SECONDS)),
            cmd_timeout_s=int(data.get("cmd_timeout_s", DEFAULT_CMD_TIMEOUT_SECONDS)),
            cooldown_s=int(data.get("cooldown_s", DEFAULT_COOLDOWN_SECONDS)),
            deny_cooldown_s=int(data.get("deny_cooldown_s", DENY_COOLDOWN_SECONDS)),
            max_pending=int(data.get("max_pending", MAX_PENDING_REQUESTS)),
            max_attempts=int(data.get("max_attempts", DEFAULT_MAX_ATTEMPTS)),
            max_requests_per_hour=int(data.get("max_requests_per_hour", DEFAULT_MAX_REQUESTS_PER_HOUR)),
            output_tail_bytes=int(data.get("output_tail_bytes", DEFAULT_OUTPUT_TAIL_BYTES)),
            max_hash_file_bytes=int(data.get("max_hash_file_bytes", DEFAULT_MAX_HASH_FILE_BYTES)),
            trusted_dirs=tuple(data.get("trusted_dirs", TRUSTED_BIN_DIRS)),
            check_root_ownership=bool(data.get("check_root_ownership", True)),
            exec_cwd=str(data.get("exec_cwd", DEFAULT_EXEC_CWD)),
            web_group=str(data.get("web_group", "sudobroker")),
            req_group=str(data.get("req_group", "")),
        )


@dataclass
class PendingRequest:
    request_id: str
    caller_uid: int
    caller_pid: int
    reason: str
    resolved_binary: str
    argv: list[str]
    file_snapshots: dict[str, dict[str, Any]]
    command_hash: str
    challenge_b64: str
    created_wall: float
    expires_mono: float
    cwd: str = DEFAULT_EXEC_CWD
    status: str = "pending"  # pending | approved | running | completed | denied | expired | failed
    attempts: int = 0
    approved_by_cred: str | None = None
    result: dict[str, Any] | None = None
    done_event: threading.Event = field(default_factory=threading.Event)

    def public_view(self) -> dict[str, Any]:
        remaining = max(0, int(self.expires_mono - time.monotonic()))
        return {
            "request_id": self.request_id,
            "status": self.status,
            "caller_uid": self.caller_uid,
            "caller_pid": self.caller_pid,
            "reason": self.reason,
            "resolved_binary": self.resolved_binary,
            "argv": self.argv,
            "file_snapshots": self.file_snapshots,
            "command_hash": self.command_hash,
            "cwd": self.cwd,
            "expires_in": remaining,
            "attempts": self.attempts,
            "created_at": self.created_wall,
        }


@dataclass
class PendingEnrollment:
    token: str
    challenge_b64: str
    label: str
    expires_mono: float
    done_event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None


def _unpack_macos_xucred(raw: bytes) -> tuple[int, int]:
    """Unpack macOS ``struct xucred`` (version, uid, ngroups, groups[16]) -> ``(uid, gid)``."""
    _version, uid, ngroups = struct.unpack_from("IIh", raw, 0)
    # 2 bytes padding before cr_groups[16] (unsigned ints) on 64-bit Darwin.
    gid = struct.unpack_from("I", raw, 12)[0] if ngroups > 0 and len(raw) >= 16 else 0
    return int(uid), int(gid)


def _get_peer_cred(conn: socket.socket) -> tuple[int, int, int]:
    """Return ``(pid, uid, gid)`` of the connected Unix domain socket peer (Linux & macOS)."""
    if sys.platform == "darwin":
        sol_local = 0
        local_peercred = 0x001
        local_peerpid = 0x002
        raw_cred = conn.getsockopt(sol_local, local_peercred, 76)
        uid, gid = _unpack_macos_xucred(raw_cred)
        raw_pid = conn.getsockopt(sol_local, local_peerpid, struct.calcsize("i"))
        pid = struct.unpack("i", raw_pid)[0]
        return pid, uid, gid
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    pid, uid, gid = struct.unpack("iII", creds)
    return pid, uid, gid


def _drain_stream_tail(stream: Any, max_bytes: int, out_holder: list[bytes]) -> None:
    """Drain a pipe completely while retaining only the last ``max_bytes``."""
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                del buf[: len(buf) - max_bytes]
                truncated = True
    except OSError:
        pass
    finally:
        prefix = b"[...output truncated...]\n" if truncated else b""
        out_holder.append(prefix + bytes(buf))


def _apply_child_rlimits(cmd_timeout_s: int) -> None:
    """Apply conservative resource limits to the executed child process."""
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CPU, (cmd_timeout_s + 10, cmd_timeout_s + 15))
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024 * 1024, 512 * 1024 * 1024))
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 2048))


_MAX_PENDING = MAX_PENDING_REQUESTS
_STATUS_TAIL_CHARS = 16_384


def _bound_tail(text: Any, limit: int = _STATUS_TAIL_CHARS) -> str:
    if not text:
        return ""
    raw = str(text)
    if len(raw) <= limit:
        return raw
    return "[...truncated...]\n" + raw[-limit:]


class SudoBroker:
    """Core state machine and executor for the privileged sudo broker."""

    def __init__(self, cfg: BrokerConfig) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._pending: collections.OrderedDict[str, PendingRequest] = collections.OrderedDict()
        self._history: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self._cooldown_until_mono: float = 0.0
        self._request_timestamps: collections.deque[float] = collections.deque()
        self._enrollment: PendingEnrollment | None = None
        self._notify_cond = threading.Condition(self._lock)
        self._notify_queue: collections.deque[dict[str, Any]] = collections.deque()

    # ------------------------------------------------------------------
    # Audit logging
    # ------------------------------------------------------------------

    def _audit(self, event: str, **fields: Any) -> None:
        record = {"ts": time.time(), "event": event, **fields}
        line = json.dumps(record, separators=(",", ":")) + "\n"
        try:
            self.cfg.audit_log.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.cfg.audit_log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:
            log.error("Failed to write audit log: %s", exc)

    # ------------------------------------------------------------------
    # Pending request expiry & history helpers
    # ------------------------------------------------------------------

    def _expire_if_needed_locked(self) -> None:
        now = time.monotonic()
        expired_ids = [rid for rid, req in self._pending.items() if req.status == "pending" and now >= req.expires_mono]
        for rid in expired_ids:
            req = self._pending.pop(rid)
            req.status = "expired"
            req.result = {"ok": False, "status": "expired", "error": "Approval request timed out"}
            self._record_history_locked(req)
            self._audit("request_expired", request_id=req.request_id, caller_uid=req.caller_uid)
            req.done_event.set()

        if self._enrollment is not None and now >= self._enrollment.expires_mono:
            enr = self._enrollment
            enr.result = {"ok": False, "error": "Enrollment token expired"}
            enr.done_event.set()
            self._enrollment = None

    def _record_history_locked(self, req: PendingRequest) -> None:
        self._history[req.request_id] = {
            "request_id": req.request_id,
            "status": req.status,
            "result": req.result,
            "command_hash": req.command_hash,
            "created_at": req.created_wall,
        }
        while len(self._history) > 64:
            self._history.popitem(last=False)

    # ------------------------------------------------------------------
    # Client request submission (from req.sock)
    # ------------------------------------------------------------------

    def submit_request(
        self,
        *,
        caller_uid: int,
        caller_pid: int,
        argv: list[str],
        reason: str,
        wait: bool = True,
    ) -> dict[str, Any]:
        if self.cfg.allowed_uids and caller_uid not in self.cfg.allowed_uids:
            self._audit("request_rejected_uid", caller_uid=caller_uid, caller_pid=caller_pid)
            return {"ok": False, "error": f"UID {caller_uid} is not allowed to submit sudo requests"}

        try:
            resolved_bin, clean_argv = validate_command(
                argv,
                reason,
                trusted_dirs=self.cfg.trusted_dirs,
                check_root_ownership=self.cfg.check_root_ownership,
            )
            file_snaps = snapshot_file_arguments(clean_argv, max_file_bytes=self.cfg.max_hash_file_bytes)
        except ValidationError as exc:
            self._audit("request_rejected_validation", caller_uid=caller_uid, error=str(exc))
            return {"ok": False, "error": str(exc)}

        try:
            creds = load_credentials(self.cfg.credentials_file)
        except Exception as exc:
            self._audit("request_rejected_creds_corrupt", error=str(exc))
            return {"ok": False, "error": "Credentials store is unreadable or corrupt; fix in terminal"}

        if not creds:
            return {"ok": False, "error": "No passkey enrolled. Run `sudo quartz sudo enroll` first."}

        now = time.monotonic()
        with self._lock:
            self._expire_if_needed_locked()

            if now < self._cooldown_until_mono:
                wait_s = int(self._cooldown_until_mono - now) + 1
                self._audit("request_rejected_cooldown", caller_uid=caller_uid, wait_s=wait_s)
                return {"ok": False, "error": f"Broker in cooldown; retry in {wait_s}s"}

            # Hourly cap
            cutoff = now - 3600.0
            while self._request_timestamps and self._request_timestamps[0] < cutoff:
                self._request_timestamps.popleft()
            if len(self._request_timestamps) >= self.cfg.max_requests_per_hour:
                self._audit("request_rejected_rate_limit", caller_uid=caller_uid)
                return {"ok": False, "error": "Hourly request limit reached"}

            max_pending = max(1, int(self.cfg.max_pending))
            if len(self._pending) >= max_pending:
                pending_ids = list(self._pending.keys())
                return {
                    "ok": False,
                    "error": f"Too many pending requests (max {max_pending})",
                    "pending_request_id": pending_ids[0],
                    "pending_request_ids": pending_ids,
                }

            request_id = secrets.token_urlsafe(12)
            cmd_hash = canonical_command_hash(request_id, resolved_bin, clean_argv, file_snaps)
            nonce = secrets.token_bytes(32)
            # Cryptographically bind WebAuthn challenge to nonce + exact command hash!
            challenge_bytes = hashlib.sha256(nonce + cmd_hash.encode("ascii")).digest()
            challenge_b64 = b64url_encode(challenge_bytes)

            req = PendingRequest(
                request_id=request_id,
                caller_uid=caller_uid,
                caller_pid=caller_pid,
                reason=reason,
                resolved_binary=resolved_bin,
                argv=clean_argv,
                file_snapshots=file_snaps,
                command_hash=cmd_hash,
                challenge_b64=challenge_b64,
                created_wall=time.time(),
                expires_mono=now + self.cfg.request_timeout_s,
                cwd=self.cfg.exec_cwd,
            )
            self._pending[request_id] = req
            self._request_timestamps.append(now)
            self._notify_queue.append(
                {
                    "type": "approval_needed",
                    "request_id": request_id,
                    "reason": reason,
                    "binary": resolved_bin,
                    "url": f"{self.cfg.origin}/r/{request_id}",
                    "expires_in": self.cfg.request_timeout_s,
                }
            )
            self._notify_cond.notify_all()
            self._audit(
                "request_created",
                request_id=request_id,
                caller_uid=caller_uid,
                caller_pid=caller_pid,
                binary=resolved_bin,
                argv=clean_argv,
                command_hash=cmd_hash,
                file_count=len(file_snaps),
            )

        if not wait:
            return {
                "ok": True,
                "status": "pending",
                "request_id": req.request_id,
                "url": f"{self.cfg.origin}/r/{req.request_id}",
                "expires_in": self.cfg.request_timeout_s,
            }

        # Blocking mode: wait for approval + command execution (or expiry/deny)
        req.done_event.wait(timeout=self.cfg.request_timeout_s + self.cfg.cmd_timeout_s + 15)
        with self._lock:
            self._expire_if_needed_locked()
            if req.result is not None:
                return req.result
        return {"ok": False, "status": "expired", "error": "Request timed out"}

    def get_status(self, request_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is not None:
                return {"ok": True, **req.public_view()}
            if request_id in self._history:
                hist = self._history[request_id]
                return {"ok": True, **hist}
        return {"ok": False, "error": "Unknown request_id"}

    # ------------------------------------------------------------------
    # Control RPCs (from quartz-sudo-web over ctrl.sock)
    # ------------------------------------------------------------------

    def ctrl_list_pending(self) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            items = [req.public_view() for req in self._pending.values()]
        return {"ok": True, "requests": items}

    def ctrl_get_request(self, request_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is not None:
                view = req.public_view()
                view["cwd"] = self.cfg.exec_cwd
                return {"ok": True, "request": view}
            if request_id in self._history:
                return {"ok": True, "request": self._history[request_id]}
        return {"ok": False, "error": "Request not found or expired"}

    def ctrl_get_status(self, request_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is not None:
                remaining = max(0, int(req.expires_mono - time.monotonic()))
                res = req.result or {}
                return {
                    "ok": True,
                    "request_id": req.request_id,
                    "status": req.status,
                    "exit_code": res.get("exit_code"),
                    "duration_ms": res.get("duration_ms"),
                    "stdout_tail": _bound_tail(res.get("stdout")),
                    "stderr_tail": _bound_tail(res.get("stderr")),
                    "error": res.get("error"),
                    "expires_in": remaining,
                }
            hist = self._history.get(request_id)
            if hist is not None:
                res = hist.get("result") or {}
                dur_ms = res.get("duration_ms")
                if dur_ms is None and res.get("duration_s") is not None:
                    dur_ms = round(float(res["duration_s"]) * 1000)
                return {
                    "ok": True,
                    "request_id": request_id,
                    "status": hist.get("status", "finished"),
                    "exit_code": res.get("exit_code"),
                    "duration_ms": dur_ms,
                    "stdout_tail": _bound_tail(res.get("stdout")),
                    "stderr_tail": _bound_tail(res.get("stderr")),
                    "error": res.get("error"),
                    "expires_in": 0,
                }
        return {"ok": False, "error": "Request not found or expired"}

    def ctrl_get_auth_options(self, request_id: str) -> dict[str, Any]:
        try:
            creds = load_credentials(self.cfg.credentials_file)
        except Exception as exc:
            return {"ok": False, "error": f"Credentials error: {exc}"}
        if not creds:
            return {"ok": False, "error": "No enrolled passkeys"}

        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is None or req.status != "pending":
                return {"ok": False, "error": "Request is no longer pending"}
            options = {
                "challenge": req.challenge_b64,
                "rpId": self.cfg.rp_id,
                "timeout": max(15_000, int((req.expires_mono - time.monotonic()) * 1000)),
                "userVerification": "required",
                "allowCredentials": [
                    {"type": "public-key", "id": c.credential_id, "transports": c.transports} for c in creds
                ],
            }
            return {"ok": True, "options": options, "command_hash": req.command_hash}

    def _run_approved_request(self, req: PendingRequest) -> None:
        exec_res = self._execute_command(req)
        with self._lock:
            req.status = "completed" if exec_res.get("ok") else "failed"
            req.result = exec_res
            self._record_history_locked(req)
            self._pending.pop(req.request_id, None)
            req.done_event.set()

    def ctrl_submit_assertion(
        self,
        request_id: str,
        assertion: dict[str, Any],
        command_hash: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is None or req.status != "pending":
                return {"ok": False, "error": "Request is no longer pending"}

            if command_hash is not None and command_hash != req.command_hash:
                return {"ok": False, "error": "Command hash mismatch"}

            try:
                creds = load_credentials(self.cfg.credentials_file)
            except Exception as exc:
                self._audit("auth_failed_creds_corrupt", request_id=request_id, error=str(exc))
                return {"ok": False, "error": "Credentials store corrupt"}

            try:
                matched = verify_assertion(
                    response_json=assertion,
                    credentials=creds,
                    expected_challenge_b64=req.challenge_b64,
                    expected_rp_id=self.cfg.rp_id,
                    expected_origin=self.cfg.origin,
                )
            except WebAuthnError as exc:
                req.attempts += 1
                self._audit(
                    "auth_failed",
                    request_id=request_id,
                    attempts=req.attempts,
                    error=str(exc),
                )
                if req.attempts >= self.cfg.max_attempts:
                    req.status = "failed"
                    req.result = {"ok": False, "status": "locked_out", "error": "Too many failed verification attempts"}
                    self._cooldown_until_mono = time.monotonic() + self.cfg.cooldown_s
                    self._record_history_locked(req)
                    self._audit("request_locked_out", request_id=request_id)
                    req.done_event.set()
                    self._pending.pop(request_id, None)
                    return {"ok": False, "status": 429, "error": "Too many failed attempts; request cancelled"}
                status_code = 404 if "Unknown credential" in str(exc) else 401
                return {"ok": False, "status": status_code, "error": str(exc)}

            # Persist updated sign_count atomically BEFORE executing the command.
            try:
                save_credentials(self.cfg.credentials_file, creds)
            except OSError as exc:
                self._audit("creds_save_failed", request_id=request_id, error=str(exc))
                return {"ok": False, "error": "Failed to persist credential counter"}

            req.status = "running"
            req.approved_by_cred = matched.credential_id
            self._audit(
                "request_approved",
                request_id=request_id,
                credential_id=matched.credential_id,
                sign_count=matched.sign_count,
            )

        threading.Thread(target=self._run_approved_request, args=(req,), daemon=True).start()
        return {
            "ok": True,
            "auth_ok": True,
            "status": "running",
            "request_id": request_id,
        }

    def ctrl_deny_request(self, request_id: str, *, pause: bool = False) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            req = self._pending.get(request_id)
            if req is None or req.status != "pending":
                return {"ok": False, "error": "Request is no longer pending"}
            cooldown = self.cfg.cooldown_s if pause else self.cfg.deny_cooldown_s
            req.status = "denied"
            req.result = {"ok": False, "status": "denied", "error": "Request denied by user"}
            self._cooldown_until_mono = time.monotonic() + cooldown
            self._record_history_locked(req)
            self._audit("request_denied", request_id=request_id, cooldown_s=cooldown, pause=pause)
            req.done_event.set()
            self._pending.pop(request_id, None)
        return {"ok": True, "status": "denied", "cooldown_s": cooldown}

    # ------------------------------------------------------------------
    # One-time Passkey enrollment
    # ------------------------------------------------------------------

    def ctrl_begin_enroll(self, label: str = "Phone Passkey", ttl_s: int = 180) -> dict[str, Any]:
        token = secrets.token_urlsafe(24)
        challenge_b64 = b64url_encode(secrets.token_bytes(32))
        enr = PendingEnrollment(
            token=token,
            challenge_b64=challenge_b64,
            label=label,
            expires_mono=time.monotonic() + ttl_s,
        )
        with self._lock:
            prev = self._enrollment
            if prev is not None:
                prev.result = {"ok": False, "error": "Superseded by a newer enrollment"}
                prev.done_event.set()
            self._enrollment = enr
            self._audit("enroll_started", label=label, ttl_s=ttl_s)
        return {
            "ok": True,
            "token": token,
            "url": f"{self.cfg.origin}/enroll/{token}",
            "expires_in": ttl_s,
        }

    def ctrl_wait_enroll(self, token: str, timeout_s: float = 185.0) -> dict[str, Any]:
        with self._lock:
            enr = self._enrollment
        if enr is None or enr.token != token:
            return {"ok": False, "error": "No matching active enrollment"}
        enr.done_event.wait(timeout=timeout_s)
        with self._lock:
            self._expire_if_needed_locked()
            if enr.result is not None:
                return enr.result
        return {"ok": False, "error": "Enrollment timed out"}

    def ctrl_get_enroll_options(self, token: str) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            enr = self._enrollment
            if enr is None or not secrets.compare_digest(enr.token, token):
                return {"ok": False, "error": "Invalid or expired enrollment token"}
            try:
                creds = load_credentials(self.cfg.credentials_file)
            except Exception as exc:
                return {"ok": False, "error": f"Credentials store unreadable: {exc}"}
            options = {
                "challenge": enr.challenge_b64,
                "rp": {"id": self.cfg.rp_id, "name": "Quartz Sudo Broker"},
                "user": {
                    "id": b64url_encode(b"quartz-sudo-approver"),
                    "name": "approver@quartz-sudo",
                    "displayName": "Quartz Sudo Approver",
                },
                "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in SUPPORTED_COSE_ALGS],
                "excludeCredentials": [
                    {"type": "public-key", "id": c.credential_id, "transports": c.transports} for c in creds
                ],
                "authenticatorSelection": {
                    "residentKey": "required",
                    "requireResidentKey": True,
                    "userVerification": "required",
                },
                "timeout": max(15_000, int((enr.expires_mono - time.monotonic()) * 1000)),
                "attestation": "none",
            }
            return {"ok": True, "options": options, "label": enr.label}

    def ctrl_complete_enroll(self, token: str, response_json: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            enr = self._enrollment
            if enr is None or not secrets.compare_digest(enr.token, token):
                return {"ok": False, "error": "Invalid or expired enrollment token"}
            try:
                cred = verify_registration(
                    response_json=response_json,
                    expected_challenge_b64=enr.challenge_b64,
                    expected_rp_id=self.cfg.rp_id,
                    expected_origin=self.cfg.origin,
                    label=enr.label,
                )
            except WebAuthnError as exc:
                self._audit("enroll_failed", error=str(exc))
                return {"ok": False, "error": str(exc)}

            try:
                creds = load_credentials(self.cfg.credentials_file)
            except Exception as exc:
                return {"ok": False, "error": f"Credentials store unreadable: {exc}"}
            if any(c.credential_id == cred.credential_id for c in creds):
                return {"ok": False, "error": "Passkey already enrolled"}
            creds.append(cred)
            save_credentials(self.cfg.credentials_file, creds)
            self._audit("enroll_succeeded", credential_id=cred.credential_id, alg=cred.alg, label=cred.label)
            enr.result = {"ok": True, "credential_id": cred.credential_id, "alg": cred.alg, "label": cred.label}
            enr.done_event.set()
            self._enrollment = None
            return enr.result

    def ctrl_wait_notify(self, timeout_s: float = 25.0) -> dict[str, Any]:
        with self._notify_cond:
            if not self._notify_queue:
                self._notify_cond.wait(timeout=timeout_s)
            if self._notify_queue:
                return {"ok": True, "event": self._notify_queue.popleft()}
        return {"ok": True, "event": None}

    # ------------------------------------------------------------------
    # Command execution (root, no shell, TOCTOU re-check)
    # ------------------------------------------------------------------

    def _execute_command(self, req: PendingRequest) -> dict[str, Any]:
        started = time.monotonic()
        try:
            # Re-verify binary ownership/permissions and file-argument hashes right before execve.
            validate_command(
                req.argv,
                req.reason,
                trusted_dirs=self.cfg.trusted_dirs,
                check_root_ownership=self.cfg.check_root_ownership,
            )
            verify_file_snapshots(req.file_snapshots)
        except ValidationError as exc:
            elapsed = time.monotonic() - started
            self._audit("exec_blocked_toctou", request_id=req.request_id, error=str(exc))
            return {
                "ok": False,
                "status": "blocked_toctou",
                "error": str(exc),
                "exit_code": 126,
                "duration_s": round(elapsed, 3),
                "duration_ms": round(elapsed * 1000),
            }

        argv_exec = [req.resolved_binary, *req.argv[1:]]
        proc: subprocess.Popen[bytes] | None = None
        stdout_holder: list[bytes] = []
        stderr_holder: list[bytes] = []
        timed_out = False
        try:
            proc = subprocess.Popen(
                argv_exec,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cfg.exec_cwd,
                env={**FIXED_ENV, "HOME": self.cfg.exec_cwd},
                start_new_session=True,
                close_fds=True,
                preexec_fn=lambda: _apply_child_rlimits(self.cfg.cmd_timeout_s),
            )
            t_out = threading.Thread(
                target=_drain_stream_tail,
                args=(proc.stdout, self.cfg.output_tail_bytes, stdout_holder),
                daemon=True,
            )
            t_err = threading.Thread(
                target=_drain_stream_tail,
                args=(proc.stderr, self.cfg.output_tail_bytes, stderr_holder),
                daemon=True,
            )
            t_out.start()
            t_err.start()

            try:
                exit_code = proc.wait(timeout=self.cfg.cmd_timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                exit_code = proc.wait()

            t_out.join(timeout=5.0)
            t_err.join(timeout=5.0)
        except Exception as exc:
            elapsed = time.monotonic() - started
            self._audit("exec_error", request_id=req.request_id, error=str(exc))
            return {
                "ok": False,
                "status": "exec_error",
                "error": str(exc),
                "exit_code": 127,
                "duration_s": round(elapsed, 3),
                "duration_ms": round(elapsed * 1000),
            }
        finally:
            if proc is not None:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5.0)
                if proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()
                if proc.stderr is not None:
                    with contextlib.suppress(OSError):
                        proc.stderr.close()

        elapsed = time.monotonic() - started
        duration = round(elapsed, 3)
        duration_ms = round(elapsed * 1000)
        stdout_text = (stdout_holder[0] if stdout_holder else b"").decode("utf-8", errors="replace")
        stderr_text = (stderr_holder[0] if stderr_holder else b"").decode("utf-8", errors="replace")
        self._audit(
            "exec_finished",
            request_id=req.request_id,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_s=duration,
        )
        return {
            "ok": not timed_out,
            "status": "timed_out" if timed_out else "completed",
            "exit_code": exit_code,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "duration_s": duration,
            "duration_ms": duration_ms,
            **({"error": f"Command timed out after {self.cfg.cmd_timeout_s}s"} if timed_out else {}),
        }

    # ------------------------------------------------------------------
    # Socket dispatchers
    # ------------------------------------------------------------------

    def handle_req_conn(self, conn: socket.socket) -> None:
        try:
            pid, uid, _gid = _get_peer_cred(conn)
            conn.settimeout(10.0)
            msg = recv_json_line(conn)
            action = msg.get("action", "request")
            if action == "request":
                resp = self.submit_request(
                    caller_uid=uid,
                    caller_pid=pid,
                    argv=msg.get("argv", []),
                    reason=str(msg.get("reason", "")),
                    wait=bool(msg.get("wait", True)),
                )
            elif action == "status":
                if self.cfg.allowed_uids and uid not in self.cfg.allowed_uids:
                    resp = {"ok": False, "error": f"UID {uid} is not allowed to query sudo status"}
                else:
                    resp = self.get_status(str(msg.get("request_id", "")))
            elif action == "ping":
                resp = {"ok": True, "service": "quartz-sudo-broker"}
            else:
                resp = {"ok": False, "error": f"Unknown action: {action!r}"}
            send_json_line(conn, resp)
        except Exception as exc:
            with contextlib.suppress(OSError):
                send_json_line(conn, {"ok": False, "error": str(exc)})
        finally:
            conn.close()

    def _dispatch_ctrl(self, uid: int, msg: dict[str, Any]) -> dict[str, Any]:
        action = msg.get("action")
        if action == "list_pending":
            return self.ctrl_list_pending()
        if action == "get_request":
            return self.ctrl_get_request(str(msg.get("request_id", "")))
        if action == "get_status":
            return self.ctrl_get_status(str(msg.get("request_id", "")))
        if action == "get_auth_options":
            return self.ctrl_get_auth_options(str(msg.get("request_id", "")))
        if action == "submit_assertion":
            return self.ctrl_submit_assertion(
                str(msg.get("request_id", "")),
                msg.get("assertion", {}),
                msg.get("command_hash"),
            )
        if action == "deny_request":
            return self.ctrl_deny_request(str(msg.get("request_id", "")), pause=bool(msg.get("pause", False)))
        if action == "begin_enroll":
            if uid != 0 and os.geteuid() == 0:
                return {"ok": False, "error": "Only root may start passkey enrollment"}
            return self.ctrl_begin_enroll(
                label=str(msg.get("label", "Phone Passkey")),
                ttl_s=int(msg.get("ttl_s", 180)),
            )
        if action == "wait_enroll":
            if uid != 0 and os.geteuid() == 0:
                return {"ok": False, "error": "Only root may wait for enrollment"}
            return self.ctrl_wait_enroll(
                str(msg.get("token", "")),
                timeout_s=float(msg.get("timeout_s", 185.0)),
            )
        if action == "get_enroll_options":
            return self.ctrl_get_enroll_options(str(msg.get("token", "")))
        if action == "complete_enroll":
            return self.ctrl_complete_enroll(str(msg.get("token", "")), msg.get("response", {}))
        if action == "wait_notify":
            return self.ctrl_wait_notify(timeout_s=float(msg.get("timeout_s", 25.0)))
        if action == "ping":
            return {"ok": True, "service": "quartz-sudo-broker"}
        return {"ok": False, "error": f"Unknown ctrl action: {action!r}"}

    def handle_ctrl_conn(self, conn: socket.socket) -> None:
        try:
            _pid, uid, _gid = _get_peer_cred(conn)
            conn.settimeout(15.0)
            msg = recv_json_line(conn)
            resp = self._dispatch_ctrl(uid, msg)
            send_json_line(conn, resp)
        except Exception as exc:
            with contextlib.suppress(OSError):
                send_json_line(conn, {"ok": False, "error": str(exc)})
        finally:
            conn.close()


def _bind_unix_socket(path: Path, mode: int, group_name: str = "") -> socket.socket:
    import grp

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o077)
    try:
        sock.bind(str(path))
    finally:
        os.umask(old_umask)
    if group_name and os.geteuid() == 0:
        try:
            gid = grp.getgrnam(group_name).gr_gid
            os.chown(path, 0, gid)
        except KeyError:
            log.warning("Group %r not found; leaving socket group as default", group_name)
    os.chmod(path, mode)
    sock.listen(16)
    return sock


def serve_broker(cfg: BrokerConfig, *, stop_event: threading.Event | None = None) -> None:
    broker = SudoBroker(cfg)
    req_sock = _bind_unix_socket(cfg.req_sock, 0o660, cfg.req_group)
    ctrl_sock = _bind_unix_socket(cfg.ctrl_sock, 0o660, cfg.web_group)
    stop_ev = stop_event if stop_event is not None else threading.Event()
    conn_sem = threading.Semaphore(32)

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_ev.set()
        with contextlib.suppress(OSError):
            req_sock.close()
        with contextlib.suppress(OSError):
            ctrl_sock.close()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    def _run_conn(handler: Any, conn: socket.socket) -> None:
        try:
            handler(conn)
        finally:
            conn_sem.release()

    def _accept_loop(sock: socket.socket, handler: Any) -> None:
        sock.settimeout(0.5)
        while not stop_ev.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not conn_sem.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    conn.close()
                continue
            threading.Thread(target=_run_conn, args=(handler, conn), daemon=True).start()

    t_req = threading.Thread(target=_accept_loop, args=(req_sock, broker.handle_req_conn), daemon=True)
    t_ctrl = threading.Thread(target=_accept_loop, args=(ctrl_sock, broker.handle_ctrl_conn), daemon=True)
    t_req.start()
    t_ctrl.start()
    log.info("quartz-sudo-broker listening on %s and %s", cfg.req_sock, cfg.ctrl_sock)

    try:
        while not stop_ev.is_set():
            stop_ev.wait(timeout=0.5)
    finally:
        with contextlib.suppress(OSError):
            req_sock.close()
        with contextlib.suppress(OSError):
            ctrl_sock.close()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Quartz privileged sudo broker daemon")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="Path to config.json")
    args = parser.parse_args(argv)
    cfg = BrokerConfig.from_file(args.config)
    serve_broker(cfg)


if __name__ == "__main__":
    main(sys.argv[1:])
