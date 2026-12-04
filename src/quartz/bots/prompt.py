"""Bot prompt formatting and sandbox configuration helpers."""

from __future__ import annotations

from quartz.bots.store import DEFAULT_MEMORY_MD, BotConfig, BotStore
from quartz.kernel.sandbox import DEFAULT_ALLOW_RO_PATHS, SandboxConfig


def format_bot_prompt_section(store: BotStore, config: BotConfig) -> str:
    """Build the Bot Identity, History Search, and Index prompt section for a bot turn."""
    agents_text = store.read_agents().strip()
    index_text = store.read_index().strip()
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
        f"### History Search & Index (`{store.index_path}`)\n\n"
        "Prefer searching past transcripts over summarizing facts into static memory:\n"
        "- `search_history(query, limit=10)` in `ipython`: full-text search across all Quartz "
        "session transcripts (returns `sessionId`, `title`, `updatedAt`, `cwd`, `snippet`).\n"
        "- `read_session(session_id, limit=40, offset=0)` in `ipython`: load exact conversation "
        "turns from a session.\n"
        f"- Your topic index file is `{store.index_path}` (writable in this turn). When a new "
        "topic, preference, or decision comes up, append a concise 1-line pointer "
        "(`- YYYY-MM-DD | [session: <id>] | <topic/keywords>`) instead of storing long prose.\n\n"
        f"Current `INDEX.md`:\n```markdown\n{index_text}\n```"
    )

    if memory_text and memory_text != DEFAULT_MEMORY_MD.strip():
        parts.append(
            f"### Pinned Rules (`{store.memory_path}`)\n\n"
            f"```markdown\n{memory_text}\n```"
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
    """Return a SandboxConfig that exposes Bot AGENTS.md/MEMORY.md (ro) and INDEX.md (rw)."""
    ro_paths = list(base.allow_ro_paths or DEFAULT_ALLOW_RO_PATHS)
    for ro_path in (store.agents_path, store.memory_path):
        ro_str = str(ro_path)
        if ro_str not in ro_paths:
            ro_paths.append(ro_str)

    rw_paths = list(base.allow_rw_paths)
    index_str = str(store.index_path)
    if index_str not in rw_paths:
        rw_paths.append(index_str)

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
