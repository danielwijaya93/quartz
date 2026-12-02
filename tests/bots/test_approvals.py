"""Unit tests for idempotent multi-channel ApprovalBroker."""

from __future__ import annotations

from pathlib import Path

from quartz.bots.approvals import ApprovalBroker

from quartz.bots.models import ApprovalRequest
from quartz.storage.db import QuartzDB


def test_approval_broker_idempotent_first_wins(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    broker = ApprovalBroker(db)

    seen: list[ApprovalRequest] = []
    broker.add_listener(seen.append)

    req = broker.create_request(
        bot_id="alpha",
        channel="telegram",
        thread_key="chat:42",
        action="git push origin main",
        ttl_seconds=60.0,
    )
    assert len(broker.list_pending("alpha")) == 1

    # First resolver wins (e.g. Telegram button)
    assert broker.resolve(req.request_id, "allow_once", "telegram:42") is True
    # Second resolver loses (e.g. Quartz UI clicked 100ms later)
    assert broker.resolve(req.request_id, "deny", "quartz:user") is False

    resolved = broker.get_request(req.request_id)
    assert resolved is not None
    assert resolved.status == "resolved"
    assert resolved.decision == "allow_once"
    assert resolved.actor == "telegram:42"
    assert broker.list_pending("alpha") == []
    assert len(seen) == 1
    db.close()


def test_approval_broker_expiry(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    broker = ApprovalBroker(db)

    req = broker.create_request(
        bot_id="alpha",
        channel="quartz",
        thread_key="sess-1",
        action="rm -rf build",
        ttl_seconds=0.01,
    )
    # Wait past expiry
    out = broker.wait_for_resolution(req.request_id, timeout=0.05)
    assert out is not None
    assert out.status == "expired"
    assert broker.resolve(req.request_id, "allow_once", "quartz:user") is False
    db.close()
