"""Settings resolution, caching on hot paths, and precedence governance.

Merged from `test_settings.py`, `test_settings_cache_and_hotpaths.py`, `test_settings_governance.py`.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from quartz.core.commands.settings_cmds import cmd_settings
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

# --- from test_settings.py ---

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


def test_efficient_mode_roundtrip_and_coercion(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    save_settings(Settings(efficient_mode=True), path=path)
    assert load_settings(path).efficient_mode is True
    save_settings(Settings(efficient_mode=False), path=path)
    assert load_settings(path).efficient_mode is False
    for raw, expected in [("on", True), ("true", True), ("off", False), ("bogus", False), (1, False), (True, True)]:
        path.write_text(json.dumps({"efficient_mode": raw}), encoding="utf-8")
        assert load_settings(path).efficient_mode is expected, raw


def test_invalid_json_is_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert load_settings(path) == Settings()


def test_update_config_json_refuses_to_overwrite_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        update_config_json(lambda d: d.update({"theme": "dark"}), path=path)
    assert path.read_text(encoding="utf-8") == "{not valid json"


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
        "agents_profile": "default",
        "efficient_mode": False,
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


# --- from test_settings_cache_and_hotpaths.py ---

def test_load_settings_hits_memory_cache_without_rereading_disk(tmp_path: Path) -> None:
    from quartz.settings import clear_settings_cache

    cfg = tmp_path / "config.json"
    save_settings(Settings(compact_reserve_tokens=20_000), path=cfg)
    clear_settings_cache()

    read_calls = 0
    real_read_text = Path.read_text

    def _counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal read_calls
        if self.resolve() == cfg.resolve():
            read_calls += 1
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(Path, "read_text", _counting_read_text):
        first = load_settings(cfg)
        second = load_settings(cfg)
        third = load_settings(cfg)

    assert first.compact_reserve_tokens == 20_000
    assert second is first
    assert third is first
    assert read_calls == 1


def test_save_settings_and_update_config_json_invalidate_cache_immediately(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    save_settings(Settings(compact_reserve_tokens=18_000), path=cfg)
    assert load_settings(cfg).compact_reserve_tokens == 18_000

    # Same-ms write via save_settings must be visible immediately
    save_settings(Settings(compact_reserve_tokens=24_000), path=cfg)
    assert load_settings(cfg).compact_reserve_tokens == 24_000

    # Direct update_config_json mutation must also invalidate cache immediately
    update_config_json(lambda d: d.update({"progress_every": 12}), path=cfg)
    assert load_settings(cfg).progress_every == 12


def test_external_edit_invalidates_stat_cache(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"progress_every": 5}), encoding="utf-8")
    assert load_settings(cfg).progress_every == 5

    # Simulate external process atomic replace (new inode + new mtime/size)
    tmp = tmp_path / "ext.tmp"
    tmp.write_text(json.dumps({"progress_every": 19, "keep_recent_tokens": 4000}), encoding="utf-8")
    os.replace(tmp, cfg)

    reloaded = load_settings(cfg)
    assert reloaded.progress_every == 19
    assert reloaded.keep_recent_tokens == 4000


def test_missing_and_corrupt_config_do_not_poison_cache(tmp_path: Path) -> None:
    cfg = tmp_path / "missing-config.json"
    default_s = load_settings(cfg)
    assert default_s == Settings()

    # Corrupt file falls back cleanly to defaults
    cfg.write_text("{not valid json", encoding="utf-8")
    corrupt_s = load_settings(cfg)
    assert corrupt_s == Settings()

    # Repairing file (even with same size/mtime forced) recovers cleanly because corrupt reads are not cached
    st = cfg.stat()
    cfg.write_text('{"progress_every":3}', encoding="utf-8")
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns))
    recovered = load_settings(cfg)
    assert recovered.progress_every == 3


def test_failed_update_config_json_leaves_cache_consistent(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    save_settings(Settings(progress_every=7), path=cfg)
    assert load_settings(cfg).progress_every == 7

    def _boom(_data: dict[str, object]) -> None:
        raise RuntimeError("disk boom")

    with pytest.raises(RuntimeError, match="disk boom"):
        update_config_json(_boom, path=cfg)

    assert load_settings(cfg).progress_every == 7


def test_concurrent_load_and_save_settings_is_thread_safe(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    save_settings(Settings(progress_every=1), path=cfg)
    errors: list[BaseException] = []

    def _reader() -> None:
        try:
            for _ in range(40):
                s = load_settings(cfg)
                assert isinstance(s.progress_every, int)
        except BaseException as exc:
            errors.append(exc)

    def _writer() -> None:
        try:
            for i in range(1, 15):
                save_settings(Settings(progress_every=i), path=cfg)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_reader) for _ in range(4)] + [threading.Thread(target=_writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# --- from test_settings_governance.py ---

class _FakeRuntime:
    def __init__(self, cwd: Path | None = None) -> None:
        self.compact_reserve_tokens = 16_384
        self.keep_recent_tokens = 32_000
        self.progress_every = 5
        self.notifications = True
        self.efficient_mode = False
        self.headless = False
        self.kernel = SimpleNamespace(configure=lambda **_kw: None)
        self.cwd = cwd or Path(".")
        self.system_prompt = ""
        self.base_system_prompt = ""
        self.system_prompt_append = ""
        self.active_session = SimpleNamespace(id="sess-test", cwd=self.cwd)

    def close(self) -> None:
        return None


def _fake_runtime(cwd: Path | None = None) -> Any:
    return _FakeRuntime(cwd=cwd)


def test_tui_settings_command_updates_cadence_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    rt = _fake_runtime()

    overview = cmd_settings(rt, "")
    assert overview is not None
    assert "progress_every" in overview.body

    r_progress = cmd_settings(rt, "progress 9")
    assert r_progress is not None and r_progress.kind != "error"
    loaded = load_settings(path=cfg)
    assert loaded.progress_every == 9

    r_bad = cmd_settings(rt, "progress -1")
    assert r_bad is not None and r_bad.kind == "error"

    r_notify = cmd_settings(rt, "notifications off")
    assert r_notify is not None and r_notify.kind != "error"
    assert load_settings(path=cfg).notifications is False

    r_tokens = cmd_settings(rt, "reserve 8189")
    assert r_tokens is not None and r_tokens.kind != "error"
    assert load_settings(path=cfg).compact_reserve_tokens == 8189

    save_settings(load_settings(path=cfg), path=cfg)


def test_agents_profile_discovery_resolution_and_settings_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.core.prompt import (
        build_system_prompt,
        list_global_agents_profiles,
        resolve_global_agents_path,
    )

    home = tmp_path / "home"
    qdir = home / ".quartz"
    qdir.mkdir(parents=True)
    (qdir / "AGENTS.md").write_text("DEFAULT_STYLE_RULE", encoding="utf-8")
    (qdir / "AGENTS.frontier.md").write_text("FRONTIER_STYLE_RULE", encoding="utf-8")
    (qdir / "AGENTS.minimal.md").write_text("MINIMAL_STYLE_RULE", encoding="utf-8")

    cfg = qdir / "config.json"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("QUARTZ_AGENTS_FILE", raising=False)

    assert list_global_agents_profiles() == ["default", "frontier", "minimal", "off"]
    assert resolve_global_agents_path() == (qdir / "AGENTS.md").resolve()
    assert resolve_global_agents_path(profile="frontier") == (qdir / "AGENTS.frontier.md").resolve()
    assert resolve_global_agents_path(profile="off") is None

    work = tmp_path / "work"
    work.mkdir()
    rt = _fake_runtime(cwd=work)
    rt.system_prompt = build_system_prompt(work)
    assert "DEFAULT_STYLE_RULE" in rt.system_prompt

    res = cmd_settings(rt, "agents frontier")
    assert res is not None and res.kind != "error"
    assert load_settings(path=cfg).agents_profile == "frontier"
    assert "FRONTIER_STYLE_RULE" in rt.system_prompt
    assert "DEFAULT_STYLE_RULE" not in rt.system_prompt

    res_off = cmd_settings(rt, "agents off")
    assert res_off is not None and res_off.kind != "error"
    assert load_settings(path=cfg).agents_profile == "off"
    assert "FRONTIER_STYLE_RULE" not in rt.system_prompt
    assert "DEFAULT_STYLE_RULE" not in rt.system_prompt

    res_bad = cmd_settings(rt, "agents nope")
    assert res_bad is not None and res_bad.kind == "error"

    res_reset = cmd_settings(rt, "reset")
    assert res_reset is not None and res_reset.kind != "error"
    assert load_settings(path=cfg).agents_profile == "default"
    assert "DEFAULT_STYLE_RULE" in rt.system_prompt


def test_settings_efficient_toggles_prompt_variant_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.core.prompt import build_system_prompt

    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    work = tmp_path / "work"
    work.mkdir()
    rt = _fake_runtime(cwd=work)
    rt.system_prompt = build_system_prompt(work, efficient_mode=False)
    assert "Chain aggressively in ONE cell" in rt.system_prompt

    res = cmd_settings(rt, "efficient on")
    assert res is not None and res.kind == "text"
    assert "efficient_mode = on" in res.body
    assert "next message" in res.body
    assert rt.efficient_mode is True
    assert load_settings(path=cfg).efficient_mode is True
    # Rebuilt prompt carries variant B, not A: the next turn sees the toggle.
    assert "Change files surgically" in rt.system_prompt
    assert "Chain aggressively in ONE cell" not in rt.system_prompt

    res_off = cmd_settings(rt, "efficient off")
    assert res_off is not None and res_off.kind == "text"
    assert "efficient_mode = off" in res_off.body
    assert rt.efficient_mode is False
    assert load_settings(path=cfg).efficient_mode is False
    assert "Chain aggressively in ONE cell" in rt.system_prompt
    assert "Change files surgically" not in rt.system_prompt

    res_bad = cmd_settings(rt, "efficient bogus")
    assert res_bad is not None and res_bad.kind == "error"
    assert rt.efficient_mode is False


def test_settings_model_sets_the_whole_new_session_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.providers.registry import discover_model_efforts, load_model_config

    monkeypatch.setattr(
        "quartz.providers.registry.discover_model_efforts", lambda *a, **kw: (None, None)
    )
    del discover_model_efforts  # referenced for the monkeypatch target name
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    rt = _fake_runtime()
    rt.provider_name = "deepseek"
    rt.model = "deepseek-flash"
    rt.effort = "high"

    # One command writes one coherent triple; the session is untouched.
    res = cmd_settings(rt, "model openai/o4-mini low")
    assert res is not None and res.kind == "text"
    assert load_model_config() == {"provider": "openai", "model": "o4-mini", "effort": "low"}
    assert (rt.provider_name, rt.model, rt.effort) == ("deepseek", "deepseek-flash", "high")

    # Model-only form infers the provider and resolves that model's effort.
    res_infer = cmd_settings(rt, "model anthropic/claude-sonnet-4")
    assert res_infer is not None and res_infer.kind == "text"
    assert load_model_config() == {
        "provider": "openrouter",
        "model": "anthropic/claude-sonnet-4",
        "effort": "medium",
    }

    # An effort the model does not support falls back with a note, atomically.
    res_bad_effort = cmd_settings(rt, "model openai/gpt-4.1 minimal")
    assert res_bad_effort is not None and res_bad_effort.kind == "text"
    assert "not supported" in res_bad_effort.body
    assert load_model_config() == {"provider": "openai", "model": "gpt-4.1", "effort": "medium"}

    # Bare form lists the current default without changing it.
    res_bare = cmd_settings(rt, "model")
    assert res_bare is not None and res_bare.kind == "text"
    assert "openai / gpt-4.1" in res_bare.body
    assert load_model_config()["model"] == "gpt-4.1"

    # Unknown providers are rejected by the atomic writer.
    from quartz.core.commands.settings_cmds import apply_settings_default_model

    res_bad = apply_settings_default_model(rt, "nope", "x", "low")
    assert res_bad.kind == "error"

    # An unrelated save must not leak the session's triple into the default.
    res_theme = cmd_settings(rt, "theme quartz-ansi")
    assert res_theme is not None and res_theme.kind == "text"
    assert load_model_config()["provider"] == "openai"

    overview = cmd_settings(rt, "")
    assert overview is not None
    assert "default_model: openai / gpt-4.1" in overview.body
