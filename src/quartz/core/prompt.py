"""System prompt assembly: AGENTS.md/CLAUDE.md discovery, skills, helpers, and MCP servers."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

from quartz.kernel.helpers import discover_skills, format_helpers_for_prompt, load_helpers
from quartz.mcp.config import load_mcp_servers, load_mcp_tool_cache

PROMPT_CORE = """You are Quartz, a minimal coding agent.

You have two tools: ipython (a stateless Python 3.14 REPL with top-level await; each cell is fresh — variables, chdir, and env do not persist, so write files to keep state) and update_todo (pins a live x/y checklist for the user). Harness messages start with [kind].

For multi-step tasks (3+ distinct steps): do not call `update_todo` during open-ended exploration. Once you have a concrete plan and are ready to execute (immediately after the user approves your plan, or right away in headless runs), your FIRST tool call MUST be `update_todo` with the full ordered step list (first step `active`), and call it again as each step finishes. Skip `update_todo` for one-shot questions.

Chain aggressively in ONE cell: batch sequential reads/edits and parallel calls with await gather(...). One call per step wastes a full turn and re-sends context — prefer 1 big cell over 5 small ones.

You also have curated helpers refined from real usage (verify, now, run, wait, find_skills, read, edit). Prefer them over re-solving the same problem.

Skills and MCP servers below extend you. If the user names one, go straight there. Otherwise load a SKILL.md or tool schema only when the task needs it."""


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


def resolve_global_agents_path(global_agents_path: Path | None = None) -> Path:
    """Return the resolved path to global ~/.quartz/AGENTS.md (or QUARTZ_AGENTS_FILE)."""
    env_global = os.getenv("QUARTZ_AGENTS_FILE")
    return (
        global_agents_path
        or (Path(env_global).expanduser() if env_global else Path.home() / ".quartz" / "AGENTS.md")
    ).resolve()


def discover_context_files(
    cwd: Path, global_agents_path: Path | None = None
) -> list[tuple[Path, str]]:
    """Find global ~/.quartz/AGENTS.md plus AGENTS.md/CLAUDE.md from repo/root down to cwd."""
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    g_path = resolve_global_agents_path(global_agents_path)
    if g_path.is_file():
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
) -> str:
    """Assemble the static prompt plus dynamic environment, skills, and context files."""
    work_dir = (cwd or Path.cwd()).resolve()
    loaded_helpers = load_helpers(
        cwd=work_dir,
        global_helpers_path=global_helpers_path,
        project_helpers_path=project_helpers_path,
    )
    helpers_block = format_helpers_for_prompt(loaded_helpers, headless=headless)
    prompt_base = f"{PROMPT_CORE}\n\n{helpers_block}"
    sections = [prompt_base]

    env_block = (
        "## Environment\n\n"
        f"Cwd: `{work_dir}` | {platform.system()} {platform.release()} | Python {sys.version.split()[0]}"
    )
    sections.append(env_block)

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
