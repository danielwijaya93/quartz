"""Unit tests for ChannelStore, InboundGuard, and channel formatting helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from quartz.channels.format import (
    extract_email_address,
    format_inbound_prompt,
    is_no_reply,
    normalize_session_title,
    render_markdown_html,
)
from quartz.channels.guard import ControlIntent, GuardAction, InboundGuard
from quartz.channels.store import ChannelStore
from quartz.channels.types import InboundMessage


def _msg(
    *,
    sender: str = "owner@example.com",
    subject: str = "Hello",
    text: str = "Run checks",
    headers: dict[str, str] | None = None,
    is_authenticated: bool = True,
    is_spam: bool = False,
    message_id: str = "m1",
    thread_id: str = "t1",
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
        headers=headers or {},
        is_authenticated=is_authenticated,
        is_spam=is_spam,
    )


class TestChannelStore:
    def test_claim_inbound_idempotency(self, tmp_path: Path) -> None:
        store = ChannelStore(tmp_path / "state.db")
        try:
            assert store.claim_inbound("email", "m1", "t1", "owner@example.com") is True
            assert store.claim_inbound("email", "m1", "t1", "owner@example.com") is False
            assert store.claim_inbound("email", "m2", "t1", "owner@example.com") is True
            store.update_inbound_status("email", "m1", "processed")
        finally:
            store.close()

    def test_thread_upsert_lookup_status_and_list(self, tmp_path: Path) -> None:
        store = ChannelStore(tmp_path / "state.db")
        try:
            assert store.get_thread("email", "t1") is None
            rec = store.upsert_thread("email", "t1", "sess-1", "Deploy", last_message_id="m1", status="idle")
            assert rec.session_id == "sess-1"
            assert rec.last_message_id == "m1"
            store.set_thread_status("email", "t1", "working", last_message_id="m2")
            loaded = store.get_thread("email", "t1")
            assert loaded is not None
            assert loaded.status == "working"
            assert loaded.last_message_id == "m2"
            assert len(store.list_threads("email")) == 1
        finally:
            store.close()

    def test_outbound_rate_window_counting(self, tmp_path: Path) -> None:
        store = ChannelStore(tmp_path / "state.db")
        try:
            store.record_outbound("email", "t1", "m1", "p1", sent_at=1000.0)
            store.record_outbound("email", "t1", "m2", "p2", sent_at=4500.0)
            store.record_outbound("email", "t1", "m3", "p3", sent_at=4600.0)
            assert store.count_recent_outbound("email", "t1", window_s=3600.0, now=4700.0) == 2
            assert store.count_recent_outbound("email", "t2", window_s=3600.0, now=4700.0) == 0
        finally:
            store.close()

    def test_migration_adds_last_sender_column(self, tmp_path: Path) -> None:
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE threads (
                channel TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                last_message_id TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel, thread_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO threads VALUES ('email', 't1', 's1', 'Legacy', 'm0', 'idle', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
        conn.close()

        store = ChannelStore(db_path)
        try:
            rec = store.get_thread("email", "t1")
            assert rec is not None
            assert rec.last_sender is None
            store.set_thread_status("email", "t1", "working", last_sender="owner@example.com")
            updated = store.get_thread_by_session_id("s1")
            assert updated is not None
            assert updated.last_sender == "owner@example.com"
        finally:
            store.close()

    def test_channel_meta_and_startup_recovery_helpers(self, tmp_path: Path) -> None:
        store = ChannelStore(tmp_path / "state.db")
        try:
            assert store.is_channel_initialized("email") is False
            store.mark_channel_initialized("email")
            assert store.is_channel_initialized("email") is True

            store.upsert_thread("email", "t1", "s1", "Sub", status="working", last_sender="a@b.com")
            store.upsert_thread("email", "t2", "s2", "Sub2", status="idle")
            assert store.reset_stale_working_threads("email") == 1
            rec = store.get_thread("email", "t1")
            assert rec is not None and rec.status == "idle"
            assert rec.last_sender == "a@b.com"

            store.claim_inbound("email", "m-queued", "t1", "owner@example.com", status="queued")
            store.claim_inbound("email", "m-done", "t1", "owner@example.com", status="processed")
            assert store.is_inbound_known("email", "m-queued") is True
            assert store.is_inbound_known("email", "m-missing") is False
            assert store.reset_queued_inbound("email") == 1
            assert store.is_inbound_known("email", "m-queued") is False
            assert store.is_inbound_known("email", "m-done") is True
        finally:
            store.close()

    def test_filter_unknown_inbound_indexes_and_outbox_pruning(self, tmp_path: Path) -> None:
        store = ChannelStore(tmp_path / "state.db")
        try:
            store.claim_inbound("email", "m1", "t1", "owner@example.com")
            store.claim_inbound("email", "m3", "t1", "owner@example.com")
            assert store.filter_unknown_inbound("email", ["m1", "m2", "m3", "m4"]) == ["m2", "m4"]
            assert store.filter_unknown_inbound("email", []) == []

            indexes = {
                str(r[0]) for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert "idx_threads_channel_session" in indexes
            assert "idx_inbound_channel_status" in indexes

            # Outbox pruning deletes rows older than 7 days while preserving recent ones
            now = 1_000_000.0
            store.record_outbound("email", "t1", "m1", "p1", sent_at=now - (8 * 86400.0))
            store.record_outbound("email", "t1", "m2", "p2", sent_at=now - 100.0)
            deleted = store.prune_old_outbox(now=now)
            assert deleted == 1
            assert store.count_recent_outbound("email", "t1", window_s=3600.0, now=now) == 1
        finally:
            store.close()


class TestInboundGuard:
    def _guard(self, *, require_auth: bool = True, max_replies_per_hour: int = 3) -> InboundGuard:
        return InboundGuard(
            self_address="quartz@agentmail.to",
            allowlist=["owner@example.com"],
            require_auth=require_auth,
            max_replies_per_hour=max_replies_per_hour,
        )

    def test_allows_authenticated_allowlisted_sender(self) -> None:
        decision = self._guard().check_inbound(_msg(sender="User <owner@example.com>"))
        assert decision.allowed is True
        assert decision.action is GuardAction.ALLOW

    def test_ignores_self(self) -> None:
        decision = self._guard().check_inbound(_msg(sender="Quartz <quartz@agentmail.to>"))
        assert decision.allowed is False
        assert decision.action is GuardAction.IGNORE_SELF

    def test_ignores_auto_headers_and_system_senders(self) -> None:
        guard = self._guard()
        for msg in (
            _msg(headers={"Auto-Submitted": "auto-replied"}),
            _msg(headers={"Precedence": "bulk"}),
            _msg(headers={"X-Autoreply": "yes"}),
            _msg(headers={"X-Auto-Response-Suppress": "All"}),
            _msg(headers={"List-Id": "<dev.example.com>"}),
            _msg(sender="mailer-daemon@example.com"),
            _msg(sender="no-reply@example.com"),
            _msg(sender="bounce@example.com"),
            _msg(sender="donotreply@example.com"),
            _msg(sender="do-not-reply@example.com"),
        ):
            decision = guard.check_inbound(msg)
            assert decision.allowed is False
            assert decision.action is GuardAction.IGNORE_AUTO

        ok = guard.check_inbound(
            _msg(headers={"Auto-Submitted": "no", "X-Autoreply": "no", "X-Auto-Response-Suppress": "None"})
        )
        assert ok.allowed is True

    def test_rejects_spoofed_reply_to(self) -> None:
        guard = self._guard()
        spoofed = guard.check_inbound(_msg(headers={"Reply-To": "Attacker <attacker@evil.com>"}))
        assert spoofed.allowed is False
        assert spoofed.action is GuardAction.REJECT_UNTRUSTED
        assert "attacker@evil.com" in spoofed.reason

        allowed = guard.check_inbound(_msg(headers={"Reply-To": "Owner <owner@example.com>"}))
        assert allowed.allowed is True

        multi_spoofed = guard.check_inbound(
            _msg(headers={"Reply-To": "Owner <owner@example.com>, Evil <evil@attacker.test>"})
        )
        assert multi_spoofed.allowed is False
        assert multi_spoofed.action is GuardAction.REJECT_UNTRUSTED
        assert "evil@attacker.test" in multi_spoofed.reason

    def test_rejects_spam(self) -> None:
        decision = self._guard().check_inbound(_msg(is_spam=True))
        assert decision.allowed is False
        assert decision.action is GuardAction.REJECT_SPAM

    def test_auth_requirement(self) -> None:
        strict = self._guard(require_auth=True).check_inbound(_msg(is_authenticated=False))
        assert strict.allowed is False
        assert strict.action is GuardAction.REJECT_UNAUTHENTICATED

        relaxed = self._guard(require_auth=False).check_inbound(_msg(is_authenticated=False))
        assert relaxed.allowed is True

    def test_rejects_untrusted_sender(self) -> None:
        decision = self._guard().check_inbound(_msg(sender="stranger@example.com"))
        assert decision.allowed is False
        assert decision.action is GuardAction.REJECT_UNTRUSTED

    def test_rate_limit(self) -> None:
        guard = self._guard(max_replies_per_hour=2)
        assert guard.check_outbound_rate(0).allowed is True
        assert guard.check_outbound_rate(1).allowed is True
        limited = guard.check_outbound_rate(2)
        assert limited.allowed is False
        assert limited.action is GuardAction.RATE_LIMITED

    def test_classify_mid_turn(self) -> None:
        guard = self._guard()
        assert guard.classify_mid_turn("stop") is ControlIntent.ABORT
        assert guard.classify_mid_turn("Cancel!") is ControlIntent.ABORT
        assert guard.classify_mid_turn("/stop") is ControlIntent.ABORT
        assert guard.classify_mid_turn("/abort") is ControlIntent.ABORT
        assert guard.classify_mid_turn("stop\n\n--\nSent from my iPhone") is ControlIntent.ABORT
        assert guard.classify_mid_turn("cancel\nGet Outlook for iOS") is ControlIntent.ABORT
        assert guard.classify_mid_turn("stop\n\n___\nMobile sig") is ControlIntent.ABORT
        assert guard.classify_mid_turn("/stop\n\n> unstripped quoted reply") is ControlIntent.ABORT
        assert guard.classify_mid_turn("stop\n\nOn Tue, Apr 1 Alice wrote:\n> old msg") is ControlIntent.ABORT
        assert guard.classify_mid_turn("abort\n\n-----Original Message-----\nFrom: a@b.com") is ControlIntent.ABORT
        assert guard.classify_mid_turn("stop the server and restart it") is ControlIntent.NORMAL
        assert guard.classify_mid_turn("stop\nplease also check logs") is ControlIntent.NORMAL
        assert guard.classify_mid_turn("any update?") is ControlIntent.NORMAL

    def test_default_circuit_breaker_is_10_per_5m(self) -> None:
        guard = InboundGuard(self_address="bot@example.com", allowlist=["owner@example.com"])
        assert guard.max_replies_per_window == 10
        assert guard.max_replies_per_hour == 10
        assert guard.rate_limit_window_s == 300.0
        decision = guard.check_outbound_rate(10)
        assert decision.action is GuardAction.RATE_LIMITED
        assert "10/10 per 5m" in decision.reason


class TestFormatHelpers:
    def test_is_no_reply(self) -> None:
        assert is_no_reply(None) is True
        assert is_no_reply("") is True
        assert is_no_reply("   \n  ") is True
        assert is_no_reply("NO_REPLY") is True
        assert is_no_reply("  `NO_REPLY`  ") is True
        assert is_no_reply("All done.") is False

    def test_extract_email_address(self) -> None:
        assert extract_email_address("User <user@example.com>") == "user@example.com"
        assert extract_email_address("  USER@DOMAIN.ORG ") == "user@domain.org"

    def test_normalize_session_title(self) -> None:
        assert normalize_session_title("Re: Fwd:  fw: Hello   world") == "Hello world"
        assert normalize_session_title("Re: ") == "Email thread"
        assert len(normalize_session_title("A" * 100, max_chars=20)) <= 20

    def test_render_markdown_html_safe_and_rich(self) -> None:
        md = (
            "# Title\n\n"
            "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
            "```diff\n+added line\n-removed line\n@@ -1 +1 @@\n```\n\n"
            "> quote\n\n"
            "<script>alert(1)</script>"
        )
        html = render_markdown_html(md, footer="session: s1 · 4s · quartz -r s1")
        assert '<div style="overflow-x:auto"><table style="' in html
        assert '<pre style="' in html
        assert '<blockquote style="' in html
        assert "prefers-color-scheme: dark" in html
        assert 'class="diff-add"' in html
        assert 'class="diff-del"' in html
        assert "session: s1 · 4s · quartz -r s1" in html
        assert "<script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    def test_format_inbound_prompt(self, tmp_path: Path) -> None:
        msg = _msg(subject="Build report", text="Check logs")
        prompt = format_inbound_prompt(
            msg,
            downloaded_files=[tmp_path / "a.csv"],
            skipped_attachments=["huge.bin (exceeds 50 MB limit)"],
            is_first_turn=True,
        )
        assert '[channel:email from:owner@example.com subject:"Build report"]' in prompt
        assert "Check logs" in prompt
        assert str(tmp_path / "a.csv") in prompt
        assert "[Note: Attachment(s) skipped: huge.bin (exceeds 50 MB limit)]" in prompt


def test_channels_package_lazy_exports() -> None:
    import quartz.channels as ch

    for name in ch.__all__:
        assert getattr(ch, name) is not None
