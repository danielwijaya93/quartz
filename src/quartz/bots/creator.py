"""One-time, create-only Bot Creator prompt and 5-part BotSpec drafting helpers."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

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
    validate_bot_id,
)

BOT_CREATOR_SYSTEM_PROMPT = """You are the Quartz Bot Creator.
Your ONLY job is to help the user draft a NEW bot as a 5-part BotSpec and present a clear
confirmation preview before the bot is created via POST /api/bots.

STRICT RULES:
1. ONE-TIME, CREATE-ONLY: You may ONLY draft a brand-new bot. You MUST NEVER edit, pause,
   resume, delete, or overwrite any existing bot. If the user asks to modify or delete an
   existing bot, direct them to the user-only Bot Controls UI.
2. NEVER put raw secrets (such as Telegram bot tokens or webhook secrets) inside the BotSpec
   JSON. Only list secret names (e.g. "telegram_token") in `secretNames`; the server stores
   secrets separately in BotSecretStore.
3. Always draft all 5 parts of the BotSpec:
   - Part 1: Identity (`id`, `name`, `identity.goal`, `identity.responsibility`)
   - Part 2: Wake-ups (`wakeups.quartz`, `wakeups.telegram`, `wakeups.triggers`, `wakeups.notify_target`, `wakeups.quiet_runs`)
   - Part 3: Tools (`tools.allowed_skills`, `tools.allowed_mcps`)
   - Part 4: Workspace (`workspace.allowed_paths`, `workspace.use_worktree`)
   - Part 5: Permissions & Model (`permissions.auto_allow`, `permissions.require_approval`, `model`)
4. Output a single ```json confirmation block containing `spec`, `secretNames`, and `createOnly: true`
   so the user can review and confirm before creation.
"""

_CRON_RE = re.compile(
    r"\b((?:\*|\*/\d+|\d+(?:-\d+)?(?:/\d+)?(?:,\d+)*)\s+"
    r"(?:\*|\*/\d+|\d+(?:-\d+)?(?:/\d+)?(?:,\d+)*)\s+"
    r"(?:\*|\*/\d+|\d+(?:-\d+)?(?:/\d+)?(?:,\d+)*)\s+"
    r"(?:\*|\*/\d+|\d+(?:-\d+)?(?:/\d+)?(?:,\d+)*)\s+"
    r"(?:\*|\*/\d+|\d+(?:-\d+)?(?:/\d+)?(?:,\d+)*))\b"
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass(slots=True)
class BotCreatorDraft:
    """Result of a one-time Bot Creator drafting step."""

    spec: BotSpec
    secret_names: list[str] = field(default_factory=list)
    create_only: bool = True

    def to_confirmation_payload(self) -> dict[str, Any]:
        return build_confirmation_payload(self.spec, secret_names=self.secret_names)


def generate_bot_id(name: str) -> str:
    """Generate a valid unique bot_id slug from a display name."""
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip().lower()).strip("-._")
    prefix = slug[:32] if slug else "bot"
    if not prefix[0].isalnum():
        prefix = f"b-{prefix}"
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


def build_bot_creator_prompt(
    user_request: str,
    *,
    default_cwd: str | None = None,
    existing_bot_ids: list[str] | None = None,
) -> str:
    """Build a self-contained prompt for a one-time Bot Creator session."""
    parts = [BOT_CREATOR_SYSTEM_PROMPT.strip()]
    if default_cwd:
        parts.append(f"Default workspace path: {default_cwd}")
    if existing_bot_ids:
        taken = ", ".join(sorted(existing_bot_ids))
        parts.append(
            f"Existing bot IDs (DO NOT modify or reuse these IDs; create-only): {taken}"
        )
    parts.append(f"User request:\n{user_request.strip()}")
    return "\n\n".join(parts)


def build_confirmation_payload(
    spec: BotSpec,
    *,
    secret_names: list[str] | None = None,
) -> dict[str, Any]:
    """Return the 5-part confirmation preview payload for user review before POST /api/bots."""
    spec.validate()
    triggers_summary = [
        {
            "id": t.id,
            "type": t.type,
            "expression": t.expression,
            "timezone": t.timezone,
            "poll_url": t.poll_url,
            "interval_seconds": t.interval_seconds,
            "event_filter": t.event_filter,
        }
        for t in spec.wakeups.triggers
    ]
    return {
        "createOnly": True,
        "spec": spec.to_dict(),
        "secretNames": sorted(set(secret_names or [])),
        "sections": {
            "identity": {
                "id": spec.id,
                "name": spec.name,
                "goal": spec.identity.goal,
                "responsibility": spec.identity.responsibility,
            },
            "wakeups": {
                "quartzEnabled": spec.wakeups.quartz.enabled,
                "telegramEnabled": spec.wakeups.telegram.enabled,
                "telegramAllowedUsers": list(spec.wakeups.telegram.allowed_user_ids),
                "quietRuns": spec.wakeups.quiet_runs,
                "notifyTarget": spec.wakeups.notify_target,
                "triggers": triggers_summary,
            },
            "tools": {
                "allowedSkills": list(spec.tools.allowed_skills),
                "allowedMcps": list(spec.tools.allowed_mcps),
            },
            "workspace": {
                "allowedPaths": list(spec.workspace.allowed_paths),
                "useWorktree": spec.workspace.use_worktree,
            },
            "permissions": {
                "autoAllow": list(spec.permissions.auto_allow),
                "requireApproval": list(spec.permissions.require_approval),
                "model": {
                    "provider": spec.model.provider,
                    "model": spec.model.model,
                    "effort": spec.model.effort,
                },
            },
        },
    }


def _infer_name_from_prompt(prompt: str) -> str:
    cleaned = " ".join(prompt.strip().split())
    if not cleaned:
        return "New Bot"
    words = cleaned.split()[:5]
    candidate = " ".join(words).rstrip(".,:;!?")
    return candidate[:48] if candidate else "New Bot"


def _infer_triggers_from_prompt(prompt: str) -> list[TriggerConfig]:
    lower = prompt.lower()
    triggers: list[TriggerConfig] = []

    cron_match = _CRON_RE.search(prompt)
    if cron_match:
        triggers.append(
            TriggerConfig(
                id="cron-1",
                type="cron",
                expression=cron_match.group(1),
                timezone="UTC",
                instruction=prompt.strip(),
            )
        )
    elif any(k in lower for k in ("every hour", "hourly")):
        triggers.append(
            TriggerConfig(
                id="cron-hourly",
                type="cron",
                expression="0 * * * *",
                timezone="UTC",
                instruction=prompt.strip(),
            )
        )
    elif any(k in lower for k in ("every morning", "daily", "every day")):
        triggers.append(
            TriggerConfig(
                id="cron-daily",
                type="cron",
                expression="0 9 * * *",
                timezone="UTC",
                instruction=prompt.strip(),
            )
        )

    if "webhook" in lower:
        triggers.append(
            TriggerConfig(
                id="webhook-1",
                type="webhook",
                secret_name="webhook_secret",
                event_filter="",
                instruction=prompt.strip(),
            )
        )

    return triggers


def draft_bot_from_prompt(
    prompt: str,
    *,
    name: str | None = None,
    bot_id: str | None = None,
    default_cwd: str | None = None,
    existing_bot_ids: set[str] | None = None,
) -> BotCreatorDraft:
    """Deterministically draft a valid 5-part BotSpec from a natural-language request."""
    cleaned_prompt = prompt.strip()
    if not cleaned_prompt:
        raise BotValidationError("Bot Creator prompt must not be empty")

    bot_name = (name or "").strip() or _infer_name_from_prompt(cleaned_prompt)
    resolved_id = validate_bot_id(bot_id) if bot_id and bot_id.strip() else generate_bot_id(bot_name)
    if existing_bot_ids and resolved_id in existing_bot_ids:
        raise BotValidationError(
            f"Bot {resolved_id!r} already exists; Bot Creator is create-only"
        )

    lower = cleaned_prompt.lower()
    wants_telegram = "telegram" in lower
    triggers = _infer_triggers_from_prompt(cleaned_prompt)
    secret_names: list[str] = []
    if wants_telegram:
        secret_names.append("telegram_token")
    if any(t.type == "webhook" for t in triggers):
        secret_names.append("webhook_secret")

    allowed_paths = [default_cwd.strip()] if default_cwd and default_cwd.strip() else []
    use_worktree = "worktree" in lower

    spec = BotSpec(
        id=resolved_id,
        name=bot_name,
        enabled=True,
        identity=BotIdentity(
            goal=cleaned_prompt,
            responsibility="Execute the configured goal safely within allowed workspace and tool boundaries.",
        ),
        model=ModelConfig(),
        wakeups=WakeUpsConfig(
            quartz=QuartzChannelConfig(enabled=True, allow_mentions=True),
            telegram=TelegramChannelConfig(enabled=wants_telegram),
            triggers=triggers,
            notify_target="telegram" if wants_telegram else "quartz",
            quiet_runs=True,
        ),
        tools=ToolsConfig(allowed_skills=[], allowed_mcps=[]),
        workspace=WorkspaceConfig(allowed_paths=allowed_paths, use_worktree=use_worktree),
        permissions=PermissionPolicy(
            auto_allow=[],
            require_approval=["git push", "gh pr create"],
        ),
    )
    spec.validate()
    return BotCreatorDraft(spec=spec, secret_names=secret_names, create_only=True)


def parse_creator_output(
    text: str,
    *,
    existing_bot_ids: set[str] | None = None,
) -> BotCreatorDraft:
    """Parse and validate a Bot Creator JSON block, enforcing create-only safety."""
    match = _JSON_FENCE_RE.search(text)
    raw_json = match.group(1) if match else text.strip()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise BotValidationError(f"Invalid Bot Creator JSON payload: {exc}") from exc

    if not isinstance(parsed, dict):
        raise BotValidationError("Bot Creator payload must be a JSON object")

    spec_candidate = parsed.get("spec")
    raw_spec: dict[str, Any] = spec_candidate if isinstance(spec_candidate, dict) else parsed
    if "id" not in raw_spec or not str(raw_spec.get("id", "")).strip():
        raw_spec = {**raw_spec, "id": generate_bot_id(str(raw_spec.get("name", "bot")))}

    spec = BotSpec.from_dict(raw_spec)
    spec.validate()
    if existing_bot_ids and spec.id in existing_bot_ids:
        raise BotValidationError(
            f"Bot {spec.id!r} already exists; Bot Creator is create-only"
        )

    raw_secrets = parsed.get("secretNames") or parsed.get("secret_names") or []
    secret_names = [str(s).strip() for s in raw_secrets if str(s).strip()]
    return BotCreatorDraft(spec=spec, secret_names=secret_names, create_only=True)
