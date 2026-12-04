"""Persistent bot config, AGENTS.md, and MEMORY.md under ~/.quartz/bot/."""

from __future__ import annotations

import dataclasses
import json
import os
import re
from pathlib import Path
from typing import Any

DEFAULT_BOT_NAME = "Imu"

DEFAULT_AGENTS_MD = """# Bot Identity & Rules

- You are a personal AI assistant running inside Quartz.
- Be concise, practical, and proactive in helping the user.
- Check `INDEX.md` and use `search_history(query)` / `read_session(session_id)` in `ipython` to recall past conversations, facts, and decisions across all chats.
- When a new topic, preference, or decision comes up, append a concise 1-line pointer (`- YYYY-MM-DD | [session: <id>] | <topic>`) to `INDEX.md` instead of summarizing details.
"""

DEFAULT_INDEX_MD = """# History Index

_Lightweight topic pointers (`YYYY-MM-DD | [session: <id>] | <topic>`). Use `search_history()` for details._
"""

DEFAULT_MEMORY_MD = """# Memory

_Notes and preferences remembered across chats._
"""


def default_bot_dir() -> Path:
    """Return the global bot directory (~/.quartz/bot or QUARTZ_BOT_DIR)."""
    override = os.getenv("QUARTZ_BOT_DIR")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "bot").resolve()


def _clean_str_list(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            s = item.strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


@dataclasses.dataclass
class BotConfig:
    """Configuration for the user's personal bot."""

    name: str = DEFAULT_BOT_NAME
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    rich_ui: bool = True
    push_notifications: bool = True
    allowed_mcps: list[str] | None = None
    allowed_skills: list[str] | None = None
    session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "rich_ui": self.rich_ui,
            "push_notifications": self.push_notifications,
            "allowed_mcps": self.allowed_mcps,
            "allowed_skills": self.allowed_skills,
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BotConfig:
        raw_name = raw.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else DEFAULT_BOT_NAME
        provider = raw.get("provider")
        model = raw.get("model")
        effort = raw.get("effort")
        session_id = raw.get("session_id")
        return cls(
            name=name,
            provider=provider.strip() if isinstance(provider, str) and provider.strip() else None,
            model=model.strip() if isinstance(model, str) and model.strip() else None,
            effort=effort.strip() if isinstance(effort, str) and effort.strip() else None,
            rich_ui=bool(raw.get("rich_ui", True)),
            push_notifications=bool(raw.get("push_notifications", True)),
            allowed_mcps=_clean_str_list(raw.get("allowed_mcps")),
            allowed_skills=_clean_str_list(raw.get("allowed_skills")),
            session_id=session_id.strip() if isinstance(session_id, str) and session_id.strip() else None,
        )


def is_bot_mention(text: str, bot_name: str) -> bool:
    """Return True if *text* mentions @<bot_name> as a standalone token."""
    cleaned = bot_name.strip().lstrip("@")
    if not cleaned or not text:
        return False
    pattern = rf"(?<![\w@])@{re.escape(cleaned)}(?![\w])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


class BotStore:
    """Manages config.json, AGENTS.md, and MEMORY.md inside a bot directory."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or default_bot_dir()).resolve()

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def agents_path(self) -> Path:
        return self.root / "AGENTS.md"

    @property
    def index_path(self) -> Path:
        return self.root / "INDEX.md"

    @property
    def memory_path(self) -> Path:
        return self.root / "MEMORY.md"

    def ensure_initialized(self) -> None:
        """Ensure bot directory and starter AGENTS.md / INDEX.md / MEMORY.md / config.json exist."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.agents_path.exists():
            self.agents_path.write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
        if not self.index_path.exists():
            self.index_path.write_text(DEFAULT_INDEX_MD, encoding="utf-8")
        if not self.memory_path.exists():
            self.memory_path.write_text(DEFAULT_MEMORY_MD, encoding="utf-8")
        if not self.config_path.exists():
            self.save_config(BotConfig())

    def load_config(self) -> BotConfig:
        self.ensure_initialized()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return BotConfig()
        if not isinstance(raw, dict):
            return BotConfig()
        return BotConfig.from_dict(raw)

    def save_config(self, config: BotConfig) -> BotConfig:
        self.root.mkdir(parents=True, exist_ok=True)
        cleaned = BotConfig.from_dict(config.to_dict())
        self.config_path.write_text(json.dumps(cleaned.to_dict(), indent=2) + "\n", encoding="utf-8")
        return cleaned

    def read_agents(self) -> str:
        self.ensure_initialized()
        return self.agents_path.read_text(encoding="utf-8")

    def write_agents(self, content: str) -> None:
        self.ensure_initialized()
        self.agents_path.write_text(content, encoding="utf-8")

    def read_index(self) -> str:
        self.ensure_initialized()
        return self.index_path.read_text(encoding="utf-8")

    def write_index(self, content: str) -> None:
        self.ensure_initialized()
        self.index_path.write_text(content, encoding="utf-8")

    def read_memory(self) -> str:
        self.ensure_initialized()
        return self.memory_path.read_text(encoding="utf-8")

    def write_memory(self, content: str) -> None:
        self.ensure_initialized()
        self.memory_path.write_text(content, encoding="utf-8")
