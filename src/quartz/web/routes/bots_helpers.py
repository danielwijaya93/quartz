"""Serialization, spec merging, and webhook verification helpers for `/api/bots*`."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict
from typing import cast

from quartz.bots import (
    ApprovalBroker,
    ApprovalRequest,
    BotIdentity,
    BotProfile,
    BotSecretStore,
    BotSnapshot,
    BotSpec,
    BotStore,
    BotWakeupRun,
    ModelConfig,
    PermissionPolicy,
    QuartzChannelConfig,
    TelegramChannelConfig,
    ToolsConfig,
    TriggerConfig,
    WakeUpsConfig,
    WorkspaceConfig,
    generate_bot_id,
)
from quartz.web.context import AppContext
from quartz.web.schemas import BotCreateRequest, BotPatchRequest
from quartz.web.types import (
    BotApprovalPayload,
    BotSnapshotPayload,
    BotWakeupRunPayload,
    SerializedBotPayload,
)


def _normalize_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _serialize_bot(bot: BotSpec, secret_names: list[str] | None = None) -> SerializedBotPayload:
    return cast(
        SerializedBotPayload,
        {
            **bot.to_dict(),
            "secretNames": list(secret_names or []),
        },
    )


def _serialize_snapshot(snap: BotSnapshot) -> BotSnapshotPayload:
    return cast(
        BotSnapshotPayload,
        {
            "id": snap.id,
            "bot_id": snap.bot_id,
            "spec": json.loads(snap.spec_json),
            "memory_md": snap.memory_md,
            "reason": snap.reason,
            "actor": snap.actor,
            "created_at": snap.created_at,
        },
    )


def _serialize_run(run: BotWakeupRun) -> BotWakeupRunPayload:
    return cast(BotWakeupRunPayload, asdict(run))


def _serialize_approval(req: ApprovalRequest) -> BotApprovalPayload:
    return cast(BotApprovalPayload, asdict(req))


def _spec_from_create(req: BotCreateRequest) -> BotSpec:
    bot_id = req.id.strip() if req.id and req.id.strip() else generate_bot_id(req.name)
    return BotSpec(
        id=bot_id,
        name=req.name.strip(),
        enabled=req.enabled,
        identity=BotIdentity(
            goal=req.identity.goal,
            responsibility=req.identity.responsibility,
        ),
        profile=BotProfile(
            avatar=req.profile.avatar.strip() or "bot",
            color=req.profile.color.strip() or "#6366f1",
            bio=req.profile.bio.strip(),
        ),
        model=ModelConfig(
            provider=_normalize_optional_str(req.model.provider),
            model=_normalize_optional_str(req.model.model),
            effort=_normalize_optional_str(req.model.effort),
        ),
        wakeups=WakeUpsConfig(
            quartz=QuartzChannelConfig(
                enabled=req.wakeups.quartz.enabled,
                allow_mentions=req.wakeups.quartz.allow_mentions,
            ),
            telegram=TelegramChannelConfig(
                enabled=req.wakeups.telegram.enabled,
                allowed_user_ids=list(req.wakeups.telegram.allowed_user_ids),
                notify_chat_id=req.wakeups.telegram.notify_chat_id,
            ),
            triggers=[
                TriggerConfig(
                    id=t.id,
                    type=t.type,
                    instruction=t.instruction,
                    expression=t.expression,
                    timezone=t.timezone,
                    secret_name=t.secret_name,
                    event_filter=t.event_filter,
                    poll_url=t.poll_url,
                    interval_seconds=t.interval_seconds,
                )
                for t in req.wakeups.triggers
            ],
            notify_target=req.wakeups.notify_target,
            quiet_runs=req.wakeups.quiet_runs,
        ),
        tools=ToolsConfig(
            allowed_skills=[s.strip() for s in req.tools.allowed_skills if s.strip()],
            allowed_mcps=[m.strip() for m in req.tools.allowed_mcps if m.strip()],
        ),
        workspace=WorkspaceConfig(
            allowed_paths=[p.strip() for p in req.workspace.allowed_paths if p.strip()],
            use_worktree=req.workspace.use_worktree,
        ),
        permissions=PermissionPolicy(
            auto_allow=[a.strip() for a in req.permissions.auto_allow if a.strip()],
            require_approval=[r.strip() for r in req.permissions.require_approval if r.strip()],
        ),
    )


def _merge_patch(existing: BotSpec, req: BotPatchRequest) -> BotSpec:
    model = existing.model
    if req.model is not None:
        mfields = req.model.model_fields_set
        model = ModelConfig(
            provider=(
                _normalize_optional_str(req.model.provider)
                if "provider" in mfields
                else existing.model.provider
            ),
            model=(
                _normalize_optional_str(req.model.model)
                if "model" in mfields
                else existing.model.model
            ),
            effort=(
                _normalize_optional_str(req.model.effort)
                if "effort" in mfields
                else existing.model.effort
            ),
        )

    wakeups = existing.wakeups
    if req.wakeups is not None:
        wakeups = WakeUpsConfig(
            quartz=QuartzChannelConfig(
                enabled=req.wakeups.quartz.enabled,
                allow_mentions=req.wakeups.quartz.allow_mentions,
            ),
            telegram=TelegramChannelConfig(
                enabled=req.wakeups.telegram.enabled,
                allowed_user_ids=list(req.wakeups.telegram.allowed_user_ids),
                notify_chat_id=req.wakeups.telegram.notify_chat_id,
            ),
            triggers=[
                TriggerConfig(
                    id=t.id,
                    type=t.type,
                    instruction=t.instruction,
                    expression=t.expression,
                    timezone=t.timezone,
                    secret_name=t.secret_name,
                    event_filter=t.event_filter,
                    poll_url=t.poll_url,
                    interval_seconds=t.interval_seconds,
                )
                for t in req.wakeups.triggers
            ],
            notify_target=req.wakeups.notify_target,
            quiet_runs=req.wakeups.quiet_runs,
        )

    tools = existing.tools
    if req.tools is not None:
        tools = ToolsConfig(
            allowed_skills=[s.strip() for s in req.tools.allowed_skills if s.strip()],
            allowed_mcps=[m.strip() for m in req.tools.allowed_mcps if m.strip()],
        )

    workspace = existing.workspace
    if req.workspace is not None:
        workspace = WorkspaceConfig(
            allowed_paths=[p.strip() for p in req.workspace.allowed_paths if p.strip()],
            use_worktree=req.workspace.use_worktree,
        )

    permissions = existing.permissions
    if req.permissions is not None:
        permissions = PermissionPolicy(
            auto_allow=[a.strip() for a in req.permissions.auto_allow if a.strip()],
            require_approval=[r.strip() for r in req.permissions.require_approval if r.strip()],
        )

    identity = existing.identity
    if req.identity is not None:
        identity = BotIdentity(
            goal=req.identity.goal,
            responsibility=req.identity.responsibility,
        )

    profile = existing.profile
    if req.profile is not None:
        pfields = req.profile.model_fields_set
        profile = BotProfile(
            avatar=(
                req.profile.avatar.strip() or "bot"
                if "avatar" in pfields
                else existing.profile.avatar
            ),
            color=(
                req.profile.color.strip() or "#6366f1"
                if "color" in pfields
                else existing.profile.color
            ),
            bio=req.profile.bio.strip() if "bio" in pfields else existing.profile.bio,
        )

    return BotSpec(
        id=existing.id,
        name=req.name.strip() if req.name is not None else existing.name,
        enabled=req.enabled if req.enabled is not None else existing.enabled,
        identity=identity,
        profile=profile,
        model=model,
        wakeups=wakeups,
        tools=tools,
        workspace=workspace,
        permissions=permissions,
        created_at=existing.created_at,
        updated_at=existing.updated_at,
    )


def _verify_github_signature(secret: str, raw_body: bytes, sig_header: str | None) -> bool:
    if not sig_header or not sig_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig_header, expected)


def _get_bot_services(ctx: AppContext) -> tuple[BotStore, BotSecretStore, ApprovalBroker]:
    store = ctx.bot_store if ctx.bot_store is not None else BotStore()
    secrets = ctx.bot_secret_store if ctx.bot_secret_store is not None else BotSecretStore(store.db)
    approvals = ctx.approval_broker if ctx.approval_broker is not None else ApprovalBroker(store.db)
    return store, secrets, approvals
