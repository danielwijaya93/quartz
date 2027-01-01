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
    assert "## On demand — load only when the task touches it" in prompt
    assert "README.md" in prompt
    assert "CHANNEL_MAINTENANCE.md" in prompt
    assert "quartz sudo doctor" in prompt
    assert "docs/SUDO_APPROVAL.md" in prompt
    assert "Channel: email (JMAP / Stalwart" in prompt
    # Sudo approvals away from the keyboard run sync-in-detached-bash so
    # [bash-done] wakes the agent; detail lives in the runbook, not the prompt.
    assert "timeout=600, detach=True" in prompt
    assert "`[bash-done]` wakes you" in prompt


def test_system_prompt_has_no_standing_wake_or_meta_lines(tmp_path: Path) -> None:
    prompt = build_system_prompt(cwd=tmp_path, channel=True)
    assert "Background wakes continue work" not in prompt
    assert "always send a brief report" not in prompt
    assert "end your turn with the exact" not in prompt
    assert "sudo-req --async" not in prompt
    assert "Guidance first" not in prompt
    # Size guard (quality-first prompt, but no unbounded growth).
    assert len(prompt) // 4 < 2600
