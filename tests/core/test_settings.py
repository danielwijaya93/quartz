"""Tests for JSON-backed user-preference settings (agent/settings.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quartz.settings import (
    DEFAULT_COMPACT_RESERVE_TOKENS,
    DEFAULT_KEEP_RECENT_TOKENS,
    Settings,
    load_settings,
    save_settings,
    settings_as_dict,
    update_config_json,
    validate_tokens,
)


def test_load_defaults_from_missing_file(tmp_path: Path) -> None:
    settings = load_settings(tmp_path / "config.json")
    assert settings == Settings()
    assert settings.compact_reserve_tokens == DEFAULT_COMPACT_RESERVE_TOKENS
    assert settings.keep_recent_tokens == DEFAULT_KEEP_RECENT_TOKENS


def test_roundtrip_save_load(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    save_settings(Settings(compact_reserve_tokens=32768, keep_recent_tokens=50000), path=path)
    loaded = load_settings(path)
    assert loaded.compact_reserve_tokens == 32768
    assert loaded.keep_recent_tokens == 50000


def test_invalid_json_is_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert load_settings(path) == Settings()


def test_non_int_and_out_of_range_fall_back_to_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "compact_reserve_tokens": "not-a-number",
                "keep_recent_tokens": 5,  # below minimum
            }
        ),
        encoding="utf-8",
    )
    settings = load_settings(path)
    assert settings.compact_reserve_tokens == DEFAULT_COMPACT_RESERVE_TOKENS
    assert settings.keep_recent_tokens == DEFAULT_KEEP_RECENT_TOKENS


def test_validate_tokens() -> None:
    assert validate_tokens(16384) is True
    assert validate_tokens(256) is True
    assert validate_tokens(255) is False
    assert validate_tokens(0) is False
    assert validate_tokens(-5) is False
    assert validate_tokens(10_000_001) is False


def test_save_preserves_provider_model_effort(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"provider": "openrouter", "model": "meta/muse-ember", "effort": "max"}),
        encoding="utf-8",
    )
    save_settings(Settings(compact_reserve_tokens=9999, keep_recent_tokens=8888), path=path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["provider"] == "openrouter"
    assert data["model"] == "meta/muse-ember"
    assert data["effort"] == "max"
    assert data["compact_reserve_tokens"] == 9999


def test_settings_as_dict() -> None:
    assert settings_as_dict(
        Settings(
            compact_reserve_tokens=1_000,
            keep_recent_tokens=2_000,
            progress_every=7,
        )
    ) == {
        "compact_reserve_tokens": 1_000,
        "keep_recent_tokens": 2_000,
        "progress_every": 7,
        "headless_inline_wait_s": 120,
        "notifications": True,
        "theme": "quartz-ansi",
    }


def test_load_settings_ignores_compaction_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy COMPACT_* env vars are silently ignored (decision 2B)."""
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("COMPACT_RESERVE_TOKENS", "999")
    monkeypatch.setenv("COMPACT_KEEP_RECENT_TOKENS", "111")
    loaded = load_settings()
    assert loaded.compact_reserve_tokens == DEFAULT_COMPACT_RESERVE_TOKENS
    assert loaded.keep_recent_tokens == DEFAULT_KEEP_RECENT_TOKENS


def test_load_settings_reads_config_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"compact_reserve_tokens": 12345, "keep_recent_tokens": 23456}),
        encoding="utf-8",
    )
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    loaded = load_settings()
    assert (loaded.compact_reserve_tokens, loaded.keep_recent_tokens) == (12345, 23456)


def test_update_config_json_is_atomic_and_creates_parents(tmp_path: Path) -> None:
    cfg = tmp_path / "nested" / "dir" / "config.json"

    def _set_a(data: dict) -> None:
        data["provider"] = "openai"

    update_config_json(_set_a, path=cfg)
    update_config_json(lambda d: {**d, "model": "gpt-5"}, path=cfg)

    assert json.loads(cfg.read_text(encoding="utf-8")) == {"provider": "openai", "model": "gpt-5"}
    assert [p.name for p in cfg.parent.iterdir()] == ["config.json"]


def test_load_settings_prunes_keys_for_removed_features(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "progress_every": 9,
                "provider": "openrouter",
                "sandbox": False,
                "background_check_every": 300,
                "watcher_model": "gemini-2.5-flash",
                "rich_ui": True,
                "stt_model": "whisper",
                "bot_max_usd_per_day": 5,
                "kernel_max_mem_mb": 2048,
                "model_pricing": {"m": 1},
                "trusted_projects": ["/tmp/x"],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_settings(cfg)
    assert loaded.progress_every == 9

    rewritten = json.loads(cfg.read_text(encoding="utf-8"))
    assert rewritten == {"progress_every": 9, "provider": "openrouter"}

    # A second load is a no-op: nothing left to prune.
    before = cfg.stat().st_mtime_ns
    assert load_settings(cfg).progress_every == 9
    assert cfg.stat().st_mtime_ns == before
