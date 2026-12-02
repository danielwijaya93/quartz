"""Unit tests for the one-time, create-only Bot Creator helpers."""

from __future__ import annotations

import json

import pytest

from quartz.bots import (
    BOT_CREATOR_SYSTEM_PROMPT,
    BotValidationError,
    build_bot_creator_prompt,
    build_confirmation_payload,
    draft_bot_from_prompt,
    parse_creator_output,
)


def test_creator_system_prompt_enforces_create_only_and_five_parts() -> None:
    assert "CREATE-ONLY" in BOT_CREATOR_SYSTEM_PROMPT
    assert "NEVER edit, pause" in BOT_CREATOR_SYSTEM_PROMPT
    assert "BotSecretStore" in BOT_CREATOR_SYSTEM_PROMPT
    for part in ("Part 1: Identity", "Part 2: Wake-ups", "Part 3: Tools", "Part 4: Workspace", "Part 5: Permissions"):
        assert part in BOT_CREATOR_SYSTEM_PROMPT


def test_build_bot_creator_prompt_includes_existing_ids_and_cwd() -> None:
    prompt = build_bot_creator_prompt(
        "Watch PRs every morning",
        default_cwd="/tmp/repo",
        existing_bot_ids=["pr-bot", "ops-bot"],
    )
    assert "/tmp/repo" in prompt
    assert "ops-bot, pr-bot" in prompt
    assert "Watch PRs every morning" in prompt


def test_draft_bot_from_prompt_builds_valid_five_part_spec() -> None:
    draft = draft_bot_from_prompt(
        "Check CI every morning and notify me on Telegram in a worktree",
        name="CI Morning Bot",
        default_cwd="/tmp/project",
    )
    assert draft.create_only is True
    assert draft.spec.name == "CI Morning Bot"
    assert draft.spec.wakeups.telegram.enabled is True
    assert "telegram_token" in draft.secret_names
    assert draft.spec.workspace.allowed_paths == ["/tmp/project"]
    assert draft.spec.workspace.use_worktree is True
    assert any(t.type == "cron" and t.expression == "0 9 * * *" for t in draft.spec.wakeups.triggers)

    confirmation = draft.to_confirmation_payload()
    assert confirmation["createOnly"] is True
    assert set(confirmation["sections"].keys()) == {
        "identity",
        "wakeups",
        "tools",
        "workspace",
        "permissions",
    }
    assert "telegram_token" not in json.dumps(confirmation["spec"])


def test_draft_bot_from_prompt_rejects_existing_id_and_empty_prompt() -> None:
    with pytest.raises(BotValidationError, match="must not be empty"):
        draft_bot_from_prompt("   ")

    with pytest.raises(BotValidationError, match="create-only"):
        draft_bot_from_prompt(
            "Check issues",
            bot_id="existing-bot",
            existing_bot_ids={"existing-bot"},
        )


def test_parse_creator_output_extracts_fenced_json_and_blocks_existing_id() -> None:
    draft = draft_bot_from_prompt("Monitor repo every hour", bot_id="hourly-bot")
    payload = build_confirmation_payload(draft.spec, secret_names=["telegram_token"])
    fenced = f"Here is your bot:\n```json\n{json.dumps(payload)}\n```"

    parsed = parse_creator_output(fenced)
    assert parsed.spec.id == "hourly-bot"
    assert parsed.secret_names == ["telegram_token"]
    assert parsed.create_only is True

    with pytest.raises(BotValidationError, match="create-only"):
        parse_creator_output(fenced, existing_bot_ids={"hourly-bot"})
