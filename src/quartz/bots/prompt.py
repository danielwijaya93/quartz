"""Bot prompt formatting and sandbox configuration helpers."""

from __future__ import annotations

from quartz.bots.store import BotConfig, BotStore
from quartz.kernel.sandbox import DEFAULT_ALLOW_RO_PATHS, SandboxConfig


def format_bot_prompt_section(store: BotStore, config: BotConfig) -> str:
    """Build the Bot Identity & Memory prompt section for a bot turn."""
    agents_text = store.read_agents().strip()
    memory_text = store.read_memory().strip()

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
        f"### Bot Memory (`{store.memory_path}`)\n\n"
        f"Your persistent memory file is `{store.memory_path}` (writable in this turn). "
        "When the user shares important preferences, personal facts, ongoing goals, or asks you "
        "to remember or forget something, update that file cleanly using `ipython` (keep it concise, "
        "organized by topic, and avoid duplicates).\n\n"
        f"Current `MEMORY.md`:\n```markdown\n{memory_text}\n```"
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
    """Return a SandboxConfig that exposes Bot AGENTS.md (ro) and MEMORY.md (rw)."""
    ro_paths = list(base.allow_ro_paths or DEFAULT_ALLOW_RO_PATHS)
    agents_str = str(store.agents_path)
    if agents_str not in ro_paths:
        ro_paths.append(agents_str)

    rw_paths = list(base.allow_rw_paths)
    memory_str = str(store.memory_path)
    if memory_str not in rw_paths:
        rw_paths.append(memory_str)

    allowed_skills = (
        tuple(config.allowed_skills) if config.allowed_skills is not None else base.allowed_skills
    )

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
