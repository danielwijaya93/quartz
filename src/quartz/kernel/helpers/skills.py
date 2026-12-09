"""Skill discovery: parse `SKILL.md` frontmatter and match skills by query."""

from __future__ import annotations

import re
from pathlib import Path


def _parse_skill_frontmatter(skill_md: Path) -> tuple[str, str] | None:
    """Extract (name, description) from a SKILL.md YAML frontmatter block."""
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError:
        return None

    match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return None

    frontmatter = match.group(1)
    name = ""
    description = ""
    lines = frontmatter.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("name:"):
            name = line.split(":", 1)[1].strip().strip("\"'")
        elif line.startswith("description:"):
            raw_val = line.split(":", 1)[1].strip()
            if raw_val in (">", ">-", "|", "|-"):
                block_lines: list[str] = []
                idx += 1
                while idx < len(lines):
                    cont = lines[idx]
                    if cont and not cont[0].isspace():
                        idx -= 1
                        break
                    stripped = cont.strip()
                    if stripped:
                        block_lines.append(stripped)
                    idx += 1
                description = " ".join(block_lines)
            else:
                description = raw_val.strip("\"'")
        idx += 1
    if not name:
        name = skill_md.parent.name
    return (name, description)


def discover_skills(
    skills_dir: Path | None = None,
    *,
    cwd: str | Path | None = None,
) -> list[tuple[str, str, Path]]:
    """Discover SKILL.md files from global ``~/.agents/skills`` and project ``<cwd>/.agents/skills``."""
    roots: list[Path] = []
    if skills_dir is not None:
        roots.append(skills_dir.expanduser())
    else:
        roots.append((Path.home() / ".agents" / "skills").expanduser())
        base = Path(cwd) if cwd is not None else Path.cwd()
        roots.append(base / ".agents" / "skills")
    if skills_dir is not None and cwd is not None:
        roots.append(Path(cwd) / ".agents" / "skills")

    seen_roots: set[Path] = set()
    skills_by_name: dict[str, tuple[str, str, Path]] = {}
    for root in roots:
        resolved = root.resolve()
        if resolved in seen_roots or not resolved.is_dir():
            continue
        seen_roots.add(resolved)
        for entry in sorted(resolved.iterdir()):
            skill_md = entry / "SKILL.md"
            if entry.is_dir() and skill_md.is_file():
                parsed = _parse_skill_frontmatter(skill_md)
                if parsed:
                    name, desc = parsed
                    skills_by_name[name] = (name, desc, skill_md)
    return list(skills_by_name.values())


def find_skills(
    query: str = "",
    skills_dir: Path | None = None,
    limit: int = 0,
    *,
    cwd: str | Path | None = None,
) -> list[dict[str, str]]:
    """Search installed skills and return every matching {name, description, path} entry.

    ``limit=0`` (default) returns all matches so a caller never silently misses a skill; a
    positive limit caps the result explicitly.
    """
    terms = [t.lower() for t in query.split() if t.strip()]
    matches: list[dict[str, str]] = []
    for name, desc, path in discover_skills(skills_dir=skills_dir, cwd=cwd):
        if terms:
            haystack = f"{name} {desc}".lower()
            if not all(t in haystack for t in terms):
                continue
        matches.append({"name": name, "description": desc, "path": str(path)})
        if limit > 0 and len(matches) >= limit:
            break
    return matches
