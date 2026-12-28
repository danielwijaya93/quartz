"""Tests for Pi-style progressive Quartz self-documentation in the system prompt."""

from __future__ import annotations

from pathlib import Path

from quartz.core.prompt import build_system_prompt, resolve_quartz_docs


def test_resolve_quartz_docs_finds_readme_and_docs_dir() -> None:
    readme, docs_dir = resolve_quartz_docs()
    assert readme is not None and readme.is_file()
    assert docs_dir is not None and docs_dir.is_dir()


def test_system_prompt_includes_quartz_docs_and_jmap_channel_hint(tmp_path: Path) -> None:
    prompt = build_system_prompt(cwd=tmp_path, channel=True)
    assert "## Quartz Docs" in prompt
    assert "README.md" in prompt
    assert "CHANNEL_MAINTENANCE.md" in prompt
    assert "quartz sudo doctor" in prompt
    assert "Channel: email (JMAP / Stalwart" in prompt
    # Sudo approvals away from the keyboard must not block the turn sync.
    assert "sudo-req --async" in prompt
    assert "240s" in prompt
