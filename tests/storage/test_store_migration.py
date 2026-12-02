"""Red-first tests for SQLite-backed operational stores and legacy JSON auto-import."""

from __future__ import annotations

import json
from pathlib import Path

from quartz.web.attachments import AttachedFileRegistry
from quartz.web.push import PushStore
from quartz.web.sidebar import SidebarStore


class TestWebStoresSqliteMigration:
    def test_sidebar_imports_legacy_json_once_and_persists_in_sqlite(self, tmp_path: Path) -> None:
        legacy = tmp_path / "sidebar.json"
        legacy.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hiddenSessions": ["s-old"],
                    "importedSessions": ["s-imp"],
                    "pinnedSessions": ["s-pin"],
                    "renames": {"s-pin": "Pinned"},
                    "workspaces": [{"cwd": "/tmp/ws", "label": "ws"}],
                }
            ),
            encoding="utf-8",
        )
        store = SidebarStore(legacy)
        assert store.state.hidden_sessions == {"s-old"}
        assert store.state.pinned_sessions == ["s-pin"]

        # Unhide in SQLite; reload must NOT re-import legacy JSON
        store.restore("s-old")
        reloaded = SidebarStore(legacy)
        assert reloaded.state.hidden_sessions == set()
        assert reloaded.state.pinned_sessions == ["s-pin"]
        # Backup stays intact
        assert legacy.is_file()

    def test_attachments_imports_legacy_json_once(self, tmp_path: Path) -> None:
        doc = tmp_path / "note.txt"
        doc.write_text("hello", encoding="utf-8")
        legacy = tmp_path / "web-files.json"
        legacy.write_text(
            json.dumps(
                {
                    "abcdef123456": {
                        "path": str(doc),
                        "name": "note.txt",
                        "mimeType": "text/plain",
                        "size": 5,
                    }
                }
            ),
            encoding="utf-8",
        )
        reg = AttachedFileRegistry(legacy)
        found = reg.get("abcdef123456")
        assert found is not None
        assert found["name"] == "note.txt"
        assert legacy.is_file()

    def test_push_store_imports_legacy_json_once_and_preserves_vapid(self, tmp_path: Path) -> None:
        # Generate a real VAPID keypair via a temporary store, write it as legacy JSON
        from quartz.web.push import _generate_vapid

        priv, pub = _generate_vapid()
        legacy = tmp_path / "push.json"
        sub = {
            "endpoint": "https://push.example.com/legacy/1",
            "keys": {"p256dh": "BKey", "auth": "ASecret"},
        }
        legacy.write_text(
            json.dumps(
                {
                    "vapid_private_pem": priv,
                    "vapid_public_key": pub,
                    "subscriptions": [sub],
                }
            ),
            encoding="utf-8",
        )

        store = PushStore(legacy)
        assert store.public_key == pub
        assert store.subscription_count() == 1

        # Unsubscribe in SQLite; reload must NOT re-import legacy sub
        assert store.unsubscribe(sub["endpoint"]) is True
        reloaded = PushStore(legacy)
        assert reloaded.public_key == pub
        assert reloaded.subscription_count() == 0
        assert legacy.is_file()
