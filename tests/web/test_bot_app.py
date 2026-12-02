"""Tests for the dedicated port 8766 `quartz bot` FastAPI app."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from quartz.web.bot_app import create_bot_app
from quartz.web.bot_executor import ApprovalGateBridge


def _dummy_build(_session_id, cwd=None, *, sandbox=None):
    raise AssertionError("No runtime needed for route tests")


def test_approval_gate_bridge_translates_decisions() -> None:
    bridge = ApprovalGateBridge()
    ws = MagicMock()
    bridge.register("apr-1", ws, "perm-1")
    assert bridge.resolve("apr-1", "always_allow") is True
    ws.resolve_permission.assert_called_once_with("perm-1", "allow_once")

    bridge.register("apr-2", ws, "perm-2")
    assert bridge.resolve("apr-2", "deny") is True
    ws.resolve_permission.assert_called_with("perm-2", "reject")

    assert bridge.resolve("missing", "allow_once") is False


def test_bot_app_group_and_profile_routes(tmp_path: Path) -> None:
    app = create_bot_app(
        build=_dummy_build,
        cwd=tmp_path,
        bots_dir=tmp_path,
        enable_bot_runner=False,
    )
    with TestClient(app) as client:
        # Create two bots with profile fields
        r1 = client.post(
            "/api/bots",
            json={
                "id": "mina",
                "name": "Mina",
                "identity": {"goal": "Research"},
                "profile": {"avatar": "sparkles", "color": "#10b981", "bio": "Researcher"},
            },
        )
        assert r1.status_code == 201
        assert r1.json()["bot"]["profile"]["avatar"] == "sparkles"

        r2 = client.post(
            "/api/bots",
            json={
                "id": "devon",
                "name": "Devon",
                "identity": {"goal": "Code"},
                "profile": {"avatar": "terminal", "color": "#3b82f6", "bio": "Coder"},
            },
        )
        assert r2.status_code == 201

        # Create a group chat
        g_res = client.post(
            "/api/groups",
            json={"name": "Launch Team", "bot_ids": ["mina", "devon"]},
        )
        assert g_res.status_code == 201
        group_id = g_res.json()["group"]["group_id"]

        # List groups
        list_res = client.get("/api/groups")
        assert list_res.status_code == 200
        assert len(list_res.json()["groups"]) == 1

        # Pause & resume
        p_res = client.post(f"/api/groups/{group_id}/pause", json={})
        assert p_res.status_code == 200
        assert p_res.json()["group"]["paused"] is True

        res_res = client.post(f"/api/groups/{group_id}/resume", json={})
        assert res_res.status_code == 200
        assert res_res.json()["group"]["paused"] is False

        # Delete group
        d_res = client.delete(f"/api/groups/{group_id}")
        assert d_res.status_code == 200
