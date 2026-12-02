"""Idempotent multi-channel approval broker for Quartz Bots v2."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable

from quartz.bots.models import ApprovalDecision, ApprovalRequest, validate_bot_id
from quartz.storage.db import QuartzDB

ApprovalListener = Callable[[ApprovalRequest], None]
DEFAULT_APPROVAL_TTL_SECONDS = 900.0  # 15 minutes


class ApprovalBroker:
    """SQLite-backed idempotent approval broker shared across Quartz UI and Telegram."""

    def __init__(self, db: QuartzDB) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._listeners: list[ApprovalListener] = []
        self._waiters: dict[str, threading.Event] = {}

    def add_listener(self, listener: ApprovalListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: ApprovalListener) -> None:
        with self._lock:
            self._listeners = [fn for fn in self._listeners if fn is not listener]

    def _notify(self, req: ApprovalRequest) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            fn(req)

    def create_request(
        self,
        *,
        bot_id: str,
        channel: str,
        thread_key: str,
        action: str,
        ttl_seconds: float = DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> ApprovalRequest:
        cleaned_id = validate_bot_id(bot_id)
        now = time.time()
        req = ApprovalRequest(
            request_id=uuid.uuid4().hex,
            bot_id=cleaned_id,
            channel=channel,
            thread_key=thread_key,
            action=action,
            status="pending",
            expires_at=now + max(0.001, ttl_seconds),
            created_at=now,
        )
        with self._lock:
            self._waiters[req.request_id] = threading.Event()
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO bot_approvals
                    (request_id, bot_id, channel, thread_key, action, status, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    req.request_id,
                    req.bot_id,
                    req.channel,
                    req.thread_key,
                    req.action,
                    req.expires_at,
                    req.created_at,
                ),
            )
        return req

    def get_request(self, request_id: str) -> ApprovalRequest | None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT request_id, bot_id, channel, thread_key, action, status,
                       decision, actor, expires_at, created_at, resolved_at
                FROM bot_approvals WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
        if row is None:
            return None
        return ApprovalRequest(
            request_id=str(row[0]),
            bot_id=str(row[1]),
            channel=str(row[2]),
            thread_key=str(row[3]),
            action=str(row[4]),
            status=row[5],
            decision=row[6],
            actor=str(row[7]) if row[7] is not None else None,
            expires_at=float(row[8]),
            created_at=float(row[9]),
            resolved_at=float(row[10]) if row[10] is not None else None,
        )

    def list_pending(self, bot_id: str | None = None) -> list[ApprovalRequest]:
        now = time.time()
        with self._db.read_connection() as conn:
            if bot_id is not None:
                rows = conn.execute(
                    """
                    SELECT request_id, bot_id, channel, thread_key, action, status,
                           decision, actor, expires_at, created_at, resolved_at
                    FROM bot_approvals
                    WHERE bot_id = ? AND status = 'pending' AND expires_at > ?
                    ORDER BY created_at ASC
                    """,
                    (validate_bot_id(bot_id), now),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT request_id, bot_id, channel, thread_key, action, status,
                           decision, actor, expires_at, created_at, resolved_at
                    FROM bot_approvals
                    WHERE status = 'pending' AND expires_at > ?
                    ORDER BY created_at ASC
                    """,
                    (now,),
                ).fetchall()
        return [
            ApprovalRequest(
                request_id=str(r[0]),
                bot_id=str(r[1]),
                channel=str(r[2]),
                thread_key=str(r[3]),
                action=str(r[4]),
                status=r[5],
                decision=r[6],
                actor=str(r[7]) if r[7] is not None else None,
                expires_at=float(r[8]),
                created_at=float(r[9]),
                resolved_at=float(r[10]) if r[10] is not None else None,
            )
            for r in rows
        ]

    def resolve(self, request_id: str, decision: ApprovalDecision, actor: str) -> bool:
        """Idempotently resolve a pending approval. Returns True only for the winning caller."""
        now = time.time()
        with self._db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE bot_approvals
                SET status = 'resolved', decision = ?, actor = ?, resolved_at = ?
                WHERE request_id = ? AND status = 'pending' AND expires_at > ?
                """,
                (decision, actor, now, request_id, now),
            )
            won = cur.rowcount == 1
        if won:
            with self._lock:
                ev = self._waiters.get(request_id)
            if ev is not None:
                ev.set()
            req = self.get_request(request_id)
            if req is not None:
                self._notify(req)
        return won

    def wait_for_resolution(
        self, request_id: str, *, timeout: float | None = None
    ) -> ApprovalRequest | None:
        with self._lock:
            ev = self._waiters.setdefault(request_id, threading.Event())
        req = self.get_request(request_id)
        if req is not None and req.status != "pending":
            return req
        remaining = timeout
        if remaining is None and req is not None:
            remaining = max(0.0, req.expires_at - time.time())
        ev.wait(timeout=remaining)
        updated = self.get_request(request_id)
        if updated is not None and updated.status == "pending" and time.time() >= updated.expires_at:
            with self._db.write_transaction() as conn:
                conn.execute(
                    """
                    UPDATE bot_approvals SET status = 'expired'
                    WHERE request_id = ? AND status = 'pending'
                    """,
                    (request_id,),
                )
            updated = self.get_request(request_id)
        return updated
