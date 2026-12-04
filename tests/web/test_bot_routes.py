"""Tests for /api/bot endpoints and bot turn preparation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


def test_bot_routes_get_put_reset(
    app_client: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUARTZ_BOT_DIR", str(tmp_path / "bot-home"))

    res = app_client.client.get("/api/bot")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["config"]["name"] == "Imu"
    assert body["config"]["richUi"] is True
    assert body["config"]["pushNotifications"] is True
    from quartz.core.session import Session

    first_sid = body["config"]["sessionId"]
    assert isinstance(first_sid, str) and first_sid
    loaded_sess, loaded_msgs = Session.load(first_sid)
    assert loaded_sess.id == first_sid
    assert loaded_msgs == []

    upd = app_client.client.put(
        "/api/bot",
        json={
            "name": "@ImuBot",
            "provider": "google",
            "model": "gemini-2.5-flash",
            "effort": "high",
            "richUi": False,
            "pushNotifications": False,
            "allowedMcps": ["exa"],
            "allowedSkills": ["my-skill"],
            "agentsMd": "# Rules\nBe concise.",
            "indexMd": "# History Index\n- 2026-04-20 | [session: s1] | Coffee",
        },
    )
    assert upd.status_code == 200, upd.text
    ubody = upd.json()
    assert ubody["config"]["name"] == "ImuBot"
    assert ubody["config"]["provider"] == "google"
    assert ubody["config"]["model"] == "gemini-2.5-flash"
    assert ubody["config"]["effort"] == "high"
    assert ubody["config"]["richUi"] is False
    assert ubody["config"]["pushNotifications"] is False
    assert ubody["config"]["allowedMcps"] == ["exa"]
    assert ubody["config"]["allowedSkills"] == ["my-skill"]
    assert ubody["agentsMd"] == "# Rules\nBe concise."
    assert ubody["indexMd"] == "# History Index\n- 2026-04-20 | [session: s1] | Coffee"

    rst = app_client.client.post("/api/bot/reset", json={})
    assert rst.status_code == 200, rst.text
    rbody = rst.json()
    assert rbody["config"]["sessionId"] != first_sid
    assert rbody["agentsMd"] == "# Rules\nBe concise."
    assert rbody["indexMd"] == "# History Index\n- 2026-04-20 | [session: s1] | Coffee"
