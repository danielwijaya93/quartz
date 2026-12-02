"""Unit tests for Quartz Bots v2 models and validation."""

from __future__ import annotations

import pytest

from quartz.bots.models import (
    BotIdentity,
    BotSpec,
    BotValidationError,
    ModelConfig,
    PermissionPolicy,
    QuartzChannelConfig,
    TelegramChannelConfig,
    ToolsConfig,
    TriggerConfig,
    WakeUpsConfig,
    WorkspaceConfig,
)


def test_bot_spec_roundtrip_and_validation() -> None:
    spec = BotSpec(
        id="inbox-triage",
        name="Inbox Triage",
        identity=BotIdentity(goal="Triage urgent emails", responsibility="Never auto-send"),
        model=ModelConfig(provider="google", model="gemini-2.5-flash", effort="medium"),
        wakeups=WakeUpsConfig(
            quartz=QuartzChannelConfig(enabled=True, allow_mentions=True),
            telegram=TelegramChannelConfig(enabled=True, allowed_user_ids=[12345], notify_chat_id=12345),
            triggers=[TriggerConfig(id="morning", type="cron", expression="0 9 * * 1-5")],
            notify_target="telegram:12345",
            quiet_runs=True,
        ),
        tools=ToolsConfig(allowed_skills=["summarize"], allowed_mcps=["gmail"]),
        workspace=WorkspaceConfig(allowed_paths=["~/notes/triage"], use_worktree=False),
        permissions=PermissionPolicy(auto_allow=["read_email"], require_approval=["send_email"]),
    )
    spec.validate()
    rehydrated = BotSpec.from_dict(spec.to_dict())
    assert rehydrated.id == "inbox-triage"
    assert rehydrated.wakeups.telegram.allowed_user_ids == [12345]
    assert rehydrated.tools.allowed_mcps == ["gmail"]
    assert rehydrated.wakeups.quiet_runs is True


@pytest.mark.parametrize("bad_id", ["", "-bad", "has space", "a/b"])
def test_invalid_bot_id_rejected(bad_id: str) -> None:
    spec = BotSpec(id=bad_id, name="X", identity=BotIdentity(goal="G"))
    with pytest.raises(BotValidationError):
        spec.validate()


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080/api",
        "http://localhost/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/internal",
        "file:///etc/passwd",
    ],
)
def test_poll_url_blocks_ssrf(bad_url: str) -> None:
    spec = BotSpec(
        id="poller",
        name="Poller",
        identity=BotIdentity(goal="Poll external API"),
        wakeups=WakeUpsConfig(
            triggers=[TriggerConfig(id="p1", type="poll", poll_url=bad_url, interval_seconds=120)]
        ),
    )
    with pytest.raises(BotValidationError):
        spec.validate()


def test_poll_interval_below_60s_rejected() -> None:
    spec = BotSpec(
        id="fast-poller",
        name="Fast Poller",
        identity=BotIdentity(goal="Poll"),
        wakeups=WakeUpsConfig(
            triggers=[
                TriggerConfig(
                    id="p1", type="poll", poll_url="https://api.github.com", interval_seconds=30
                )
            ]
        ),
    )
    with pytest.raises(BotValidationError):
        spec.validate()
