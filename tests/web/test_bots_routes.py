"""Unit tests for Quartz Bots v2 REST API routes (`/api/bots*`)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from quartz.bots import ApprovalBroker, BotSecretStore, BotWakeupRun
from quartz.web.app import create_app


def _make_client(tmp_path: Path) -> TestClient:
    def _build(_cwd: Path) -> Any:
        raise AssertionError("build should not be called in REST route tests")

    app = create_app(
        build=_build,
        cwd=tmp_path,
        bots_dir=tmp_path / "bots",
        enable_bot_runner=False,
    )
    return TestClient(app)


def _create_payload(bot_id: str = "triage-bot") -> dict[str, Any]:
    return {
        "id": bot_id,
        "name": "Triage Bot",
        "enabled": True,
        "identity": {
            "goal": "Triage incoming issues",
            "responsibility": "Label and summarize new issues",
        },
        "model": {"provider": "google", "model": "gemini-4-hydrogen", "effort": "medium"},
        "wakeups": {
            "quartz": {"enabled": True, "allowMentions": True},
            "telegram": {"enabled": True, "allowedUserIds": [12345], "notifyChatId": 12345},
            "triggers": [
                {
                    "id": "cron-1",
                    "type": "cron",
                    "expression": "0 9 * * *",
                    "timezone": "UTC",
                    "instruction": "Morning summary",
                }
            ],
            "notifyTarget": "telegram",
            "quietRuns": True,
        },
        "tools": {"allowedSkills": ["repo-audit"], "allowedMcps": ["github"]},
        "workspace": {"allowedPaths": ["/tmp/repo"], "useWorktree": True},
        "permissions": {"autoAllow": ["git status"], "requireApproval": ["git push"]},
        "secrets": {"telegram_token": "123456:ABC-DEF-SECRET"},
        "memoryMd": "# Notes\nInitial memory",
    }


def test_bot_crud_create_only_and_secrets_isolation(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    # Create
    resp = client.post("/api/bots", json=_create_payload())
    assert resp.status_code == 201
    bot = resp.json()["bot"]
    assert bot["id"] == "triage-bot"
    assert bot["secretNames"] == ["telegram_token"]
    # Secret value must NEVER appear in BotSpec response.
    assert "123456:ABC-DEF-SECRET" not in json.dumps(bot)

    # Verify secret is stored in BotSecretStore
    ctx = client.app.state.ctx
    secret_store: BotSecretStore = ctx.bot_secret_store
    assert secret_store.get_secret("triage-bot", "telegram_token") == "123456:ABC-DEF-SECRET"

    # Create-only: duplicate ID rejected with 409
    dup = client.post("/api/bots", json=_create_payload())
    assert dup.status_code == 409

    # List & Get
    listed = client.get("/api/bots")
    assert listed.status_code == 200
    assert len(listed.json()["bots"]) == 1

    fetched = client.get("/api/bots/triage-bot")
    assert fetched.status_code == 200
    assert fetched.json()["bot"]["name"] == "Triage Bot"

    # PATCH user edits: skills, MCPs, allowlists, permissions, model, enabled, workspace
    patched = client.patch(
        "/api/bots/triage-bot",
        json={
            "enabled": False,
            "tools": {"allowedSkills": ["lint-fix"], "allowedMcps": ["exa"]},
            "workspace": {"allowedPaths": ["/tmp/other"], "useWorktree": False},
            "permissions": {"autoAllow": ["pytest"], "requireApproval": ["git push", "rm"]},
            "model": {"provider": "anthropic", "model": "claude-sonnet", "effort": "high"},
            "wakeups": {
                "quartz": {"enabled": True, "allowMentions": False},
                "telegram": {"enabled": True, "allowedUserIds": [999], "notifyChatId": 999},
                "triggers": [],
                "notifyTarget": "quartz",
                "quietRuns": False,
            },
            "reason": "tighten scope",
        },
    )
    assert patched.status_code == 200
    updated = patched.json()["bot"]
    assert updated["enabled"] is False
    assert updated["tools"]["allowed_skills"] == ["lint-fix"]
    assert updated["tools"]["allowed_mcps"] == ["exa"]
    assert updated["workspace"]["allowed_paths"] == ["/tmp/other"]
    assert updated["permissions"]["auto_allow"] == ["pytest"]
    assert updated["model"]["provider"] == "anthropic"
    assert updated["wakeups"]["telegram"]["allowed_user_ids"] == [999]

    # Snapshots & Rollback
    snaps_resp = client.get("/api/bots/triage-bot/snapshots")
    assert snaps_resp.status_code == 200
    snaps = snaps_resp.json()["snapshots"]
    assert len(snaps) >= 2
    initial_snap_id = snaps[-1]["id"]

    rb = client.post(f"/api/bots/triage-bot/rollback/{initial_snap_id}", json={})
    assert rb.status_code == 200
    rolled = rb.json()["bot"]
    assert rolled["enabled"] is True
    assert rolled["tools"]["allowed_skills"] == ["repo-audit"]

    # Delete
    deleted = client.delete("/api/bots/triage-bot")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == "triage-bot"
    assert client.get("/api/bots/triage-bot").status_code == 404
    assert secret_store.get_secret("triage-bot", "telegram_token") is None


def test_bot_memory_and_wakeup_runs_routes(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    assert client.post("/api/bots", json=_create_payload("mem-bot")).status_code == 201

    mem_get = client.get("/api/bots/mem-bot/memory")
    assert mem_get.status_code == 200
    assert "Initial memory" in mem_get.json()["memoryMd"]

    mem_put = client.put(
        "/api/bots/mem-bot/memory",
        json={"memoryMd": "# Updated\nRemember PR #42"},
    )
    assert mem_put.status_code == 200
    assert "PR #42" in mem_put.json()["memoryMd"]

    # Record a wakeup run directly in BotStore and read via GET /api/bots/{id}/runs
    store = client.app.state.ctx.bot_store
    store.record_wakeup_run(
        BotWakeupRun(
            run_id="run-1",
            bot_id="mem-bot",
            source="cron",
            sender="cron:cron-1",
            trust_level="owner",
            status="ok",
            summary="Checked 3 PRs",
            created_at=100.0,
            finished_at=105.0,
        )
    )
    runs_resp = client.get("/api/bots/mem-bot/runs")
    assert runs_resp.status_code == 200
    runs = runs_resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["run_id"] == "run-1"
    assert runs[0]["summary"] == "Checked 3 PRs"


def test_approval_resolve_is_idempotent_and_always_allow_updates_policy(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    assert client.post("/api/bots", json=_create_payload("ap-bot")).status_code == 201

    broker: ApprovalBroker = client.app.state.ctx.approval_broker
    req = broker.create_request(
        bot_id="ap-bot",
        channel="telegram",
        thread_key="chat-1",
        action="uv run pytest",
    )

    pending = client.get("/api/bots/approvals", params={"bot_id": "ap-bot"})
    assert pending.status_code == 200
    assert len(pending.json()["approvals"]) == 1

    first = client.post(
        f"/api/bots/approvals/{req.request_id}/resolve",
        json={"decision": "always_allow", "actor": "user:web"},
    )
    assert first.status_code == 200
    assert first.json()["resolved"] is True
    assert first.json()["request"]["status"] == "resolved"

    # Second call is idempotent and returns resolved=False
    second = client.post(
        f"/api/bots/approvals/{req.request_id}/resolve",
        json={"decision": "deny", "actor": "user:telegram"},
    )
    assert second.status_code == 200
    assert second.json()["resolved"] is False
    assert second.json()["request"]["decision"] == "always_allow"

    # Auto-allow rule was persisted on the bot
    bot = client.get("/api/bots/ap-bot").json()["bot"]
    assert "uv run pytest" in bot["permissions"]["auto_allow"]


def test_bot_creator_draft_endpoint_and_webhook_secret_verification(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    draft_resp = client.post(
        "/api/bots/creator/draft",
        json={
            "prompt": "Receive GitHub webhook events and alert me on Telegram",
            "name": "Webhook Alert Bot",
            "id": "wh-bot",
            "defaultCwd": "/tmp/repo",
        },
    )
    assert draft_resp.status_code == 200
    body = draft_resp.json()
    assert body["createOnly"] is True
    assert "CREATE-ONLY" in body["systemPrompt"]
    assert body["spec"]["id"] == "wh-bot"
    assert "webhook_secret" in body["secretNames"]

    # Create the drafted bot with a webhook secret in BotSecretStore
    create_resp = client.post(
        "/api/bots",
        json={
            **body["spec"],
            "secrets": {"webhook_secret": "top-secret-hmac"},
        },
    )
    assert create_resp.status_code == 201

    # Drafting with existing ID fails with 409 (create-only)
    conflict_draft = client.post(
        "/api/bots/creator/draft",
        json={"prompt": "Another bot", "id": "wh-bot"},
    )
    assert conflict_draft.status_code == 409

    # Valid webhook signature succeeds; bad signature fails with 401
    raw = json.dumps({"action": "opened"}).encode("utf-8")
    good_sig = "sha256=" + hmac.new(b"top-secret-hmac", raw, hashlib.sha256).hexdigest()

    bad = client.post(
        "/api/bots/wh-bot/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert bad.status_code == 401

    ok = client.post(
        "/api/bots/wh-bot/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": good_sig,
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "deliv-1",
        },
    )
    assert ok.status_code == 200
    assert ok.json()["queued"] is True
