"""Persistent bot config and AGENTS.md under ~/.quartz/bots/<id>/."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

DEFAULT_BOT_ID = "default"
DEFAULT_BOT_NAME = "Imu"

DEFAULT_AGENTS_MD = """# Bot Identity & Rules

- You are a personal AI assistant running inside Quartz.
- Be concise, practical, and proactive in helping the user.
"""


def default_bot_dir() -> Path:
    """Return the legacy single-bot directory (~/.quartz/bot or QUARTZ_BOT_DIR)."""
    override = os.getenv("QUARTZ_BOT_DIR")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "bot").resolve()


def default_bots_dir() -> Path:
    """Return the multi-bot root directory (~/.quartz/bots or QUARTZ_BOTS_DIR)."""
    override = os.getenv("QUARTZ_BOTS_DIR")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    legacy_override = os.getenv("QUARTZ_BOT_DIR")
    if legacy_override and legacy_override.strip():
        return (Path(legacy_override).expanduser().resolve().parent / "bots").resolve()
    return (Path.home() / ".quartz" / "bots").resolve()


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


def _slugify_bot_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:32] or "bot"


@dataclasses.dataclass
class BotConfig:
    """Configuration for a personal bot."""

    name: str = DEFAULT_BOT_NAME
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    rich_ui: bool = True
    push_notifications: bool = True
    allowed_mcps: list[str] | None = None
    allowed_skills: list[str] | None = None
    session_id: str | None = None
    id: str = DEFAULT_BOT_ID

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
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
    def from_dict(cls, raw: dict[str, Any], *, default_id: str = DEFAULT_BOT_ID) -> BotConfig:
        raw_id = raw.get("id")
        bot_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else default_id
        raw_name = raw.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else DEFAULT_BOT_NAME
        provider = raw.get("provider")
        model = raw.get("model")
        effort = raw.get("effort")
        session_id = raw.get("session_id")
        return cls(
            id=bot_id,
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
    """Manages config.json and AGENTS.md inside a single bot directory."""

    def __init__(self, root: Path | None = None, *, bot_id: str | None = None) -> None:
        self.root = (root or default_bot_dir()).resolve()
        self.bot_id = (bot_id or self.root.name or DEFAULT_BOT_ID).strip() or DEFAULT_BOT_ID

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def agents_path(self) -> Path:
        return self.root / "AGENTS.md"

    def ensure_initialized(self) -> None:
        """Ensure bot directory and starter AGENTS.md / config.json exist."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.agents_path.exists():
            self.agents_path.write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
        if not self.config_path.exists():
            self.save_config(BotConfig(id=self.bot_id))

    def load_config(self) -> BotConfig:
        self.ensure_initialized()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return BotConfig(id=self.bot_id)
        if not isinstance(raw, dict):
            return BotConfig(id=self.bot_id)
        return BotConfig.from_dict(raw, default_id=self.bot_id)

    def save_config(self, config: BotConfig) -> BotConfig:
        self.root.mkdir(parents=True, exist_ok=True)
        cleaned = BotConfig.from_dict(config.to_dict(), default_id=self.bot_id)
        cleaned.id = self.bot_id
        self.config_path.write_text(json.dumps(cleaned.to_dict(), indent=2) + "\n", encoding="utf-8")
        return cleaned

    def read_agents(self) -> str:
        self.ensure_initialized()
        return self.agents_path.read_text(encoding="utf-8")

    def write_agents(self, content: str) -> None:
        self.ensure_initialized()
        self.agents_path.write_text(content, encoding="utf-8")


_INIT_LOCK = threading.Lock()


class BotRegistry:
    """Manages multiple bots under ~/.quartz/bots/<bot_id>/ with legacy migration."""

    def __init__(
        self,
        bots_dir: Path | None = None,
        *,
        legacy_dir: Path | None = None,
    ) -> None:
        self.bots_dir = (bots_dir or default_bots_dir()).resolve()
        self.legacy_dir = (legacy_dir or default_bot_dir()).resolve()

    def _migrate_or_seed(self) -> None:
        marker = self.bots_dir / ".initialized"
        if marker.is_file():
            return
        with _INIT_LOCK:
            if marker.is_file():
                return
            already_populated = self.bots_dir.is_dir() and any(
                p.is_dir() and (p / "config.json").is_file()
                for p in self.bots_dir.iterdir()
            )
            self.bots_dir.mkdir(parents=True, exist_ok=True)
            if not already_populated:
                default_dir = self.bots_dir / DEFAULT_BOT_ID
                legacy_files = ("config.json", "AGENTS.md", "schedules.json")
                if self.legacy_dir.is_dir() and any((self.legacy_dir / f).exists() for f in legacy_files):
                    default_dir.mkdir(parents=True, exist_ok=True)
                    for fname in legacy_files:
                        src = self.legacy_dir / fname
                        dst = default_dir / fname
                        if src.is_file() and not dst.exists():
                            shutil.copy2(src, dst)
                    store = BotStore(default_dir, bot_id=DEFAULT_BOT_ID)
                    cfg = store.load_config()
                    store.save_config(cfg)
                else:
                    BotStore(default_dir, bot_id=DEFAULT_BOT_ID).ensure_initialized()
            marker.write_text("1\n", encoding="utf-8")

    def _iter_bot_dirs(self) -> list[Path]:
        self._migrate_or_seed()
        if not self.bots_dir.is_dir():
            return []
        dirs = [
            p for p in self.bots_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and (p / "config.json").is_file()
        ]
        dirs.sort(key=lambda p: (0 if p.name == DEFAULT_BOT_ID else 1, p.name.lower()))
        return dirs

    def list_bots(self) -> list[tuple[BotStore, BotConfig]]:
        out: list[tuple[BotStore, BotConfig]] = []
        for d in self._iter_bot_dirs():
            store = BotStore(d, bot_id=d.name)
            out.append((store, store.load_config()))
        return out

    def get_bot(self, bot_id: str) -> tuple[BotStore, BotConfig] | None:
        cleaned = bot_id.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
            return None
        self._migrate_or_seed()
        target = (self.bots_dir / cleaned).resolve()
        if target.parent != self.bots_dir or not (target / "config.json").is_file():
            return None
        store = BotStore(target, bot_id=cleaned)
        return store, store.load_config()

    def get_default_or_first(self) -> tuple[BotStore, BotConfig] | None:
        bots = self.list_bots()
        if not bots:
            return None
        for store, cfg in bots:
            if store.bot_id == DEFAULT_BOT_ID:
                return store, cfg
        return bots[0]

    def validate_unique_name(self, name: str, *, exclude_bot_id: str | None = None) -> str:
        cleaned = name.strip().lstrip("@").strip()
        if not cleaned:
            raise ValueError("Bot name cannot be empty.")
        key = cleaned.casefold()
        for store, cfg in self.list_bots():
            if exclude_bot_id is not None and store.bot_id == exclude_bot_id:
                continue
            if cfg.name.strip().casefold() == key:
                raise ValueError(f"A bot named '@{cfg.name}' already exists.")
        return cleaned

    def create_bot(
        self,
        *,
        name: str,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        rich_ui: bool = True,
        push_notifications: bool = True,
        allowed_mcps: list[str] | None = None,
        allowed_skills: list[str] | None = None,
        agents_md: str | None = None,
    ) -> tuple[BotStore, BotConfig]:
        cleaned_name = self.validate_unique_name(name)
        base_id = _slugify_bot_id(cleaned_name)
        bot_id = base_id
        while (self.bots_dir / bot_id).exists():
            bot_id = f"{base_id}-{uuid.uuid4().hex[:6]}"
        bot_dir = self.bots_dir / bot_id
        store = BotStore(bot_dir, bot_id=bot_id)
        cfg = BotConfig(
            id=bot_id,
            name=cleaned_name,
            provider=provider.strip() if provider and provider.strip() else None,
            model=model.strip() if model and model.strip() else None,
            effort=effort.strip() if effort and effort.strip() else None,
            rich_ui=rich_ui,
            push_notifications=push_notifications,
            allowed_mcps=allowed_mcps,
            allowed_skills=allowed_skills,
        )
        saved = store.save_config(cfg)
        store.write_agents(agents_md if agents_md is not None else DEFAULT_AGENTS_MD)
        return store, saved

    def delete_bot(self, bot_id: str) -> bool:
        found = self.get_bot(bot_id)
        if found is None:
            return False
        store, _ = found
        shutil.rmtree(store.root, ignore_errors=False)
        return True

    def find_bot_for_turn(self, session_id: str, text: str) -> tuple[BotStore, BotConfig] | None:
        bots = self.list_bots()
        for store, cfg in bots:
            if cfg.session_id and session_id == cfg.session_id:
                return store, cfg
        for store, cfg in bots:
            if is_bot_mention(text, cfg.name):
                return store, cfg
        return None
