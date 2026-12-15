"""System prompt assembly: AGENTS.md/CLAUDE.md discovery, skills, helpers, and MCP servers."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

from quartz.core.meter import METER_PROMPT_NOTE
from quartz.kernel.helpers import discover_skills, format_helpers_for_prompt, load_helpers
from quartz.mcp.config import load_mcp_servers, load_mcp_tool_cache
from quartz.settings import DEFAULT_AGENTS_PROFILE, load_settings

# Default variant "A": aggressive batching in one cell (pre-0.74 wording).
PROMPT_CORE = """You are Quartz, a minimal coding agent.

You have one tool: ipython, a stateless Python 3.14 REPL. Each cell is fresh — variables, chdir, and env do not persist. Write files to keep state. Harness messages start with [kind] (e.g. `[bash-done]`—never poll).

Chain aggressively in ONE cell: run sequential steps in one Python block. One call per step wastes a turn and re-sends context — prefer 1 big cell over 5 small ones. Helpers are synchronous (never `await`/`gather`); reserve `await` / `gather` for `bash()`, `wait_job()`, and `mcp.*`.

Prefer the built-in helpers below over re-solving the same problem; add reusable custom helpers in `~/.quartz/helpers.py` (global) or `.quartz/helpers.py` (project).

Skills and MCP servers below extend you. If the user names one, go straight there; otherwise load a SKILL.md or schema only when needed."""

# Opt-in efficient variant "B": surgical-edit routing (0.74 wording).
PROMPT_CORE_EFFICIENT = """You are Quartz, a minimal coding agent.

You have one tool: ipython, a stateless Python 3.14 REPL. Each cell is fresh — variables, chdir, and env do not persist. Write files to keep state. Harness messages start with [kind] (e.g. `[bash-done]`—never poll).

Batch sequential steps in one cell. Change files surgically: `edit()` for existing files, `write()` only for new files; never rewrite a whole file in code for a small change. After failure, smallest fix only; do not resend the whole cell.

Prefer the built-in helpers below over re-solving the same problem; add reusable custom helpers in `~/.quartz/helpers.py` (global) or `.quartz/helpers.py` (project).

Skills and MCP servers below extend you. If the user names one, go straight there; otherwise load a SKILL.md or schema only when needed."""


def _ancestor_dirs(cwd: Path) -> list[Path]:
    """Return directories from filesystem/git root down to cwd."""
    resolved = cwd.resolve()
    chain = [resolved, *resolved.parents]
    # Stop at git root if inside a git repo, otherwise keep up to root
    trimmed: list[Path] = []
    for p in chain:
        trimmed.append(p)
        if (p / ".git").exists():
            break
    trimmed.reverse()
    return trimmed


def list_global_agents_profiles(agents_dir: Path | None = None) -> list[str]:
    """Return selectable global AGENTS.md profiles: `default`, any `AGENTS.<name>.md`, and `off`."""
    base_dir = (agents_dir or (Path.home() / ".quartz")).expanduser()
    extras: list[str] = []
    if base_dir.is_dir():
        for entry in sorted(base_dir.iterdir()):
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith("AGENTS.") and name.endswith(".md") and len(name) > len("AGENTS..md"):
                profile = name[len("AGENTS.") : -len(".md")]
                if profile.lower() not in ("default", "off"):
                    extras.append(profile)
    return [DEFAULT_AGENTS_PROFILE, *extras, "off"]


def resolve_global_agents_path(
    global_agents_path: Path | None = None,
    *,
    profile: str | None = None,
) -> Path | None:
    """Return the resolved path to the active global AGENTS.md profile, or `None` when disabled."""
    if global_agents_path is not None:
        return global_agents_path.resolve()
    env_global = os.getenv("QUARTZ_AGENTS_FILE")
    if env_global:
        return Path(env_global).expanduser().resolve()
    active = (profile if profile is not None else load_settings().agents_profile).strip()
    if active.lower() == "off":
        return None
    base_dir = Path.home() / ".quartz"
    if not active or active.lower() == DEFAULT_AGENTS_PROFILE:
        return (base_dir / "AGENTS.md").resolve()
    return (base_dir / f"AGENTS.{active}.md").resolve()


def discover_context_files(
    cwd: Path, global_agents_path: Path | None = None
) -> list[tuple[Path, str]]:
    """Find global ~/.quartz/AGENTS.md plus AGENTS.md/CLAUDE.md from repo/root down to cwd."""
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    g_path = resolve_global_agents_path(global_agents_path)
    if g_path is not None and g_path.is_file():
        seen.add(g_path)
        try:
            text = g_path.read_text(encoding="utf-8").strip()
            if text:
                found.append((g_path, text))
        except OSError:
            pass

    for directory in _ancestor_dirs(cwd):
        for filename in ("AGENTS.md", "CLAUDE.md"):
            candidate = (directory / filename).resolve()
            if candidate.is_file() and candidate not in seen:
                seen.add(candidate)
                try:
                    text = candidate.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if text:
                    found.append((candidate, text))
    return found


# discover_skills is re-exported from quartz.kernel.helpers for backwards compatibility.


def _mcp_tool_counts() -> dict[str, int]:
    """Per-server tool counts from the on-disk schema cache, so the prompt can skip a discovery call."""
    cache = load_mcp_tool_cache()
    return {
        server: len([t for t in tools if isinstance(t, dict) and t.get("name")])
        for server, tools in cache.items()
        if isinstance(tools, list)
    }


def build_system_prompt(
    cwd: Path | None = None,
    *,
    skills_dir: Path | None = None,
    global_agents_path: Path | None = None,
    global_helpers_path: Path | None = None,
    project_helpers_path: Path | None = None,
    headless: bool = False,
    efficient_mode: bool | None = None,
    meter: bool = True,
) -> str:
    """Assemble the static prompt plus dynamic environment, skills, and context files.

    ``efficient_mode=None`` inherits the persisted setting (default variant A);
    ``True`` selects the surgical-edit variant B for this build only.
    """
    work_dir = (cwd or Path.cwd()).resolve()
    loaded_helpers = load_helpers(
        cwd=work_dir,
        global_helpers_path=global_helpers_path,
        project_helpers_path=project_helpers_path,
    )
    helpers_block = format_helpers_for_prompt(loaded_helpers, headless=headless)
    efficient = load_settings().efficient_mode if efficient_mode is None else efficient_mode
    core = PROMPT_CORE_EFFICIENT if efficient else PROMPT_CORE
    if meter:
        core = f"{core}\n\n{METER_PROMPT_NOTE}"
    prompt_base = f"{core}\n\n{helpers_block}"
    sections = [prompt_base]

    env_block = (
        "## Environment\n\n"
        f"Cwd: `{work_dir}` | {platform.system()} {platform.release()} | Python {sys.version.split()[0]}"
    )
    sections.append(env_block)

    if not headless:
        workflow_block = (
            "## Workflow\n\n"
            "Explore and Analyze > Plan > Wait for Approval > Work\n"
            "- **Explore**: Read/inspect only—no edits, installs, or mutating commands.\n"
            "- **Plan & Wait for Approval**: Present your plan, then **STOP—end your turn with no `ipython` calls** and wait for the user's reply. Never implement in the same turn.\n"
            "- **Work**: After approval, execute the plan. **ALWAYS** use `update_todo` as you work, even for simple multi-step tasks."
        )
        sections.append(workflow_block)

    mcp_servers = load_mcp_servers(work_dir)
    if mcp_servers:
        counts = _mcp_tool_counts()
        catalog = ", ".join(
            f"`{name}`" + (f" ({counts[name]} tools)" if counts.get(name) else "")
            for name in sorted(mcp_servers)
        )
        sections.append(
            "## MCP Servers\n\n"
            f"{len(mcp_servers)} configured: {catalog}. Call "
            "`await mcp.<server>.<tool>(...)` or `await mcp.call_tool(server, tool, arguments={...})`; "
            "`await mcp.list_tools(server)` shows names."
        )

    skills = discover_skills(skills_dir=skills_dir, cwd=cwd if skills_dir is None else None)
    if skills:
        names = ", ".join(f"`{name}`" for name, _, _ in sorted(skills))
        sections.append(
            "## Skills\n\n"
            f"{len(skills)} installed; `find_skills(query)` matches name/description, `read(path)` loads the "
            f"`SKILL.md`.\n{names}"
        )

    context_files = discover_context_files(work_dir, global_agents_path=global_agents_path)
    if context_files:
        ctx_parts = ["## Project Instructions"]
        for path, text in context_files:
            ctx_parts.append(f"### `{path}`\n\n{text}")
        sections.append("\n\n".join(ctx_parts))

    if headless:
        sections.append(
            "## Headless Mode\n\n"
            "This is a single-turn non-interactive `-p` run. Execute the requested task directly "
            "without pausing to ask for plan approval."
        )

    return "\n\n".join(sections)
