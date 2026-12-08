"""Red-first tests for stat-validated settings cache and batched async hot paths."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from quartz.settings import Settings, load_settings, save_settings, update_config_json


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
