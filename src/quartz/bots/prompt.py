"""Bot prompt formatting and sandbox configuration helpers."""

from __future__ import annotations

from quartz.bots.store import BotConfig, BotStore
from quartz.kernel.sandbox import DEFAULT_ALLOW_RO_PATHS, SandboxConfig


def format_bot_prompt_section(store: BotStore, config: BotConfig) -> str:
    """Build the Bot Identity and History Search prompt section for a bot turn."""
    agents_text = store.read_agents().strip()

    parts: list[str] = [
        f"## Bot Mode ({config.name})",
        (
            f"You are responding as **{config.name}**, the user's personal bot. "
            "You inherit Quartz's capabilities and tools."
        ),
    ]

    if agents_text:
        parts.append(f"### Bot Instructions (`{store.agents_path}`)\n\n{agents_text}")

    parts.append(
        "### History Search\n\n"
        "Use these `ipython` helpers to browse and search past Quartz conversations across all workspaces:\n"
        "- `list_sessions(limit=20, offset=0, cwd=None)`: list recent sessions sorted newest-first (`sessionId`, `title`, `updatedAt`, `cwd`, `origin`).\n"
        "- `search_history(query, limit=10)`: full-text FTS5 search across all transcripts (`sessionId`, `title`, `updatedAt`, `cwd`, `snippet`).\n"
        "- `read_session(session_id, limit=40, offset=0)`: load exact conversation turns from a session."
    )

    parts.append(
        "### Proactive Schedules & Heartbeats\n\n"
        "When the user asks to check something on a recurring schedule in plain English "
        "(e.g. 'every weekday at 9am' or 'every 30 minutes'), manage schedules via `quartz.bots.schedules` in `ipython`:\n"
        "- `from quartz.bots.schedules import list_bot_schedules, create_bot_schedule, toggle_bot_schedule, delete_bot_schedule`\n"
        "- `create_bot_schedule(name, schedule, prompt='', script='')` parses plain English or 5-field cron and runs automatically in `quartz web`.\n"
        "- For polling checks (CI, alerts, inbox, APIs), prefer a zero-token `script`: Python code executed in the kernel (with `run()`, `mcp`, etc.) that calls `trigger('...')` only when LLM attention is needed. If `trigger()` is not called, zero tokens are spent."
    )

    if config.allowed_mcps is not None:
        allowed_str = (
            ", ".join(f"`{m}`" for m in config.allowed_mcps) if config.allowed_mcps else "none"
        )
        parts.append(
            f"### Bot Tool Restrictions\n\n"
            f"Only use these MCP servers when acting as {config.name}: {allowed_str}."
        )

    return "\n\n".join(parts)


def build_bot_sandbox_config(
    base: SandboxConfig,
    store: BotStore,
    config: BotConfig,
) -> SandboxConfig:
    """Return a SandboxConfig that exposes Bot AGENTS.md (ro)."""
    ro_paths = list(base.allow_ro_paths or DEFAULT_ALLOW_RO_PATHS)
    agents_str = str(store.agents_path)
    if agents_str not in ro_paths:
        ro_paths.append(agents_str)

    allowed_skills = (
        tuple(config.allowed_skills) if config.allowed_skills is not None else base.allowed_skills
    )

    rw_paths = list(base.allow_rw_paths)
    bot_root_str = str(store.root)
    if bot_root_str not in rw_paths:
        rw_paths.append(bot_root_str)

    return SandboxConfig(
        enabled=base.enabled,
        network=base.network,
        deny_write=base.deny_write,
        mask_dirs=base.mask_dirs,
        allow_ro_paths=tuple(ro_paths),
        allow_rw_paths=tuple(rw_paths),
        mask_files=base.mask_files,
        env_passthrough=base.env_passthrough,
        scratch_tmp_dir=base.scratch_tmp_dir,
        cache_dir=base.cache_dir,
        allowed_skills=allowed_skills,
    )
