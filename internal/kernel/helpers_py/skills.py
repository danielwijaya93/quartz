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


_SKILL_INJECTION_RE = re.compile(
    r'\n\n<skill name="[^"]+" path="[^"]+">\n.*?\n</skill>\Z',
    re.DOTALL,
)


def skill_slash_commands(
    *,
    cwd: str | Path | None = None,
    skills_dir: Path | None = None,
) -> dict[str, str]:
    """Return ``{"/<name>": "[skill] <description>"}`` for every discovered skill, sorted by name."""
    result: dict[str, str] = {}
    for name, desc, _ in sorted(discover_skills(skills_dir=skills_dir, cwd=cwd), key=lambda item: item[0].lower()):
        if not name or any(ch.isspace() for ch in name):
            continue
        clean_desc = " ".join(desc.split())
        result[f"/{name}"] = f"[skill] {clean_desc}" if clean_desc else "[skill]"
    return result


def resolve_skill_command(
    text: str,
    *,
    cwd: str | Path | None = None,
    skills_dir: Path | None = None,
) -> tuple[str, str, Path, str] | None:
    """Resolve a leading ``/<skill-name> [args]`` invocation to ``(name, desc, path, args)``."""
    trimmed = text.strip()
    if not trimmed.startswith("/"):
        return None
    parts = trimmed.split(maxsplit=1)
    skill_token = parts[0][1:].lower()
    if not skill_token:
        return None
    args = parts[1].strip() if len(parts) > 1 else ""
    for name, desc, path in discover_skills(skills_dir=skills_dir, cwd=cwd):
        if name.lower() == skill_token:
            return (name, desc, path, args)
    return None


def expand_skill_prompt(
    text: str,
    *,
    cwd: str | Path | None = None,
    skills_dir: Path | None = None,
) -> tuple[str, str | None]:
    """If *text* starts with ``/<skill-name>``, inline its ``SKILL.md`` so the model skips discovery turns.

    Returns ``(expanded_text, matched_skill_name)``. When *text* does not match a skill
    (or the ``SKILL.md`` cannot be read), returns ``(text, None)`` unchanged.
    """
    resolved = resolve_skill_command(text, cwd=cwd, skills_dir=skills_dir)
    if resolved is None:
        return (text, None)
    name, _desc, path, _args = resolved
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError:
        return (text, None)
    if not content:
        return (text, None)
    header = text.strip()
    expanded = f'{header}\n\n<skill name="{name}" path="{path}">\n{content}\n</skill>'
    return (expanded, name)


def strip_skill_injection(text: str) -> str:
    """Remove an appended ``<skill ...>...</skill>`` block for clean transcript replay."""
    return _SKILL_INJECTION_RE.sub("", text)
