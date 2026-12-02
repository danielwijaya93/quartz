"""Unit tests for per-bot permission allowlist and push-on-park notifications."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from quartz.bots.models import BotIdentity, BotSpec, PermissionPolicy
from quartz.bots.store import BotStore
from quartz.web.bot_permissions import (
    add_auto_allow_rule,
    evaluate_bot_command,
    notify_bot_parked,
)
from quartz.web.push import PushStore


def _make_bot(bot_id: str = "bot-1", name: str = "Triage Bot") -> BotSpec:
    return BotSpec(
        id=bot_id,
        name=name,
        identity=BotIdentity(goal="Check issues"),
        permissions=PermissionPolicy(
            auto_allow=["git status", "git pull"],
            require_approval=["git push", "gh pr create"],
        ),
    )


def test_evaluate_bot_command_allows_matching_prefix() -> None:
    policy = PermissionPolicy(
        auto_allow=["git pull", "pytest"],
        require_approval=["git push"],
    )
    assert evaluate_bot_command(policy, "git pull origin main") == "allow"
    assert evaluate_bot_command(policy, "git pull") == "allow"
    assert evaluate_bot_command(policy, "  git   pull  origin  main ") == "allow"
    assert evaluate_bot_command(policy, "pytest -q") == "allow"


def test_evaluate_bot_command_respects_word_boundary() -> None:
    policy = PermissionPolicy(auto_allow=["git pull"], require_approval=[])
    assert evaluate_bot_command(policy, "git pullx") == "ask"
    assert evaluate_bot_command(policy, "git pull-request") == "ask"


def test_evaluate_bot_command_require_approval_takes_precedence() -> None:
    policy = PermissionPolicy(
        auto_allow=["git", "git push"],
        require_approval=["git push", "gh pr create"],
    )
    assert evaluate_bot_command(policy, "git push origin main") == "ask"
    assert evaluate_bot_command(policy, "git push") == "ask"
    assert evaluate_bot_command(policy, "git status") == "allow"


def test_evaluate_bot_command_asks_when_unlisted() -> None:
    policy = PermissionPolicy(auto_allow=["git status"], require_approval=["git push"])
    assert evaluate_bot_command(policy, "rm -rf /tmp/foo") == "ask"


def test_evaluate_bot_command_asks_on_empty_or_whitespace() -> None:
    policy = PermissionPolicy(auto_allow=["", "git status"], require_approval=[])
    assert evaluate_bot_command(policy, "") == "ask"
    assert evaluate_bot_command(policy, "   \t\n  ") == "ask"
    assert evaluate_bot_command(policy, "echo hello") == "ask"


def test_evaluate_bot_command_asks_on_shell_chaining_unless_exact_match() -> None:
    policy = PermissionPolicy(
        auto_allow=["git status", "ls | head -n 5"],
        require_approval=["git push"],
    )
    assert evaluate_bot_command(policy, "git status && rm -rf /") == "ask"
    assert evaluate_bot_command(policy, "git status; whoami") == "ask"
    assert evaluate_bot_command(policy, "git status | cat") == "ask"
    assert evaluate_bot_command(policy, "git status || true") == "ask"
    assert evaluate_bot_command(policy, "git status $(whoami)") == "ask"
    assert evaluate_bot_command(policy, "git status `whoami`") == "ask"
    assert evaluate_bot_command(policy, "ls | head -n 5") == "allow"
    assert evaluate_bot_command(policy, "ls | head -n 5 && whoami") == "ask"


def test_add_auto_allow_rule_persists_and_deduplicates(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    bot = _make_bot()
    store.create_bot(bot)

    updated = add_auto_allow_rule(store, bot.id, "  uv   run pytest  ")
    assert "uv run pytest" in updated.permissions.auto_allow

    reloaded = store.get_bot(bot.id)
    assert reloaded is not None
    assert reloaded.permissions.auto_allow.count("uv run pytest") == 1
    assert evaluate_bot_command(reloaded.permissions, "uv run pytest -q") == "allow"

    deduped = add_auto_allow_rule(store, bot.id, "uv run pytest")
    assert deduped.permissions.auto_allow.count("uv run pytest") == 1


def test_add_auto_allow_rule_rejects_empty_and_missing_bot(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    bot = _make_bot()
    store.create_bot(bot)

    with pytest.raises(ValueError):
        add_auto_allow_rule(store, bot.id, "   ")

    with pytest.raises(KeyError):
        add_auto_allow_rule(store, "missing-bot", "git status")


def test_notify_bot_parked_sends_push_with_session_deep_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    push_store = PushStore(path=tmp_path / "push.json")
    mock_send_all = MagicMock(return_value=2)
    monkeypatch.setattr(push_store, "send_all", mock_send_all)

    sent = notify_bot_parked(push_store, _make_bot(), "sess-42", "git push origin main")
    assert sent == 2
    payload = mock_send_all.call_args[0][0]
    assert "Triage Bot" in payload["title"]
    assert "git push origin main" in payload["body"]
    assert payload["url"] == "/?session=sess-42"
