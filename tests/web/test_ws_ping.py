"""Tests for WebSocket heartbeat ping/pong frames."""

from __future__ import annotations


def test_ws_ping_replies_with_pong(app_client) -> None:
    with app_client.client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "ping"})
        frame = ws.receive_json()
        assert frame == {"type": "pong"}
